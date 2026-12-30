"""轮询调度 + 状态构建。

约定：
- 所有实例串行轮询（不并发打来源），相邻实例间隔 POLL_GAP_MS；
- 每个实例的重置相位由稳定 hash 计算，多实例不会同一秒撞车；
- 失败退避封顶 10 分钟并带抖动，网络抖动不会让某个来源停摆数小时；
- 内存态（states/due/...）统一由一把 RLock 保护，DB 读写交给 Store 自己的锁；
- 状态构建在锁外完成，只短暂拷贝引用，避免轮询写入被 /api/status 拖住。
"""
import datetime as dt
import hashlib
import json
import re
import os
import sys
import threading
import time

from sources import Result, now_ms, percent_pool
from sources.opencode_local import build_observed_window, is_confirmed_exhaustion, quota_day_for
from tm import config as cfgmod
from tm import order_schedule
from tm.alerts import AlertEngine
from tm.quota import load_quota
from tm.registry import ADAPTERS, CALL_TRACK_TYPES, PROBE_TYPES
from tm.report import BALANCE_TYPES, balance_spend, refresh_reports
from tm.store import DATA_DIR, slim_payload

PERF_CACHE_TTL_MS = 24 * 3600_000
# "上次调用"只认真实用量的变化；窗口重置/手动探测是监控事件，不是 agent 调用。
CALL_ACTIVITY_KINDS = ("usage", "spend")
# 同一 type 默认是一张卡，但只有 SCNet 两类卡片按设计把多个实例合并显示；
# 其它来源每个实例都是独立账号/订阅（尤其未来接入第二把 API Key 时），
# 必须各占一张卡，否则百分比会被错误相加（OpenCode Go 100%+0%→50%）。
MERGED_CARD_TYPES = frozenset({"scnet", "scnet_token_plan"})


WEB_INDEX = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web", "index.html")


def web_version():
    """index.html 里 app.js 的版本号；前端发现与自身不一致会自动刷新，避免看到过期排版。"""
    try:
        with open(WEB_INDEX, encoding="utf-8") as fh:
            match = re.search(r"(?:app|boot)\.js\?v=([0-9a-f]+)", fh.read())
        return match.group(1) if match else None
    except OSError:
        return None


def _fmt_num(value):
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if abs(number) >= 1e6:
        text = f"{number / 1e6:,.2f}".rstrip("0").rstrip(".")
        return text + "M"
    if abs(number - round(number)) < 0.005 and abs(number) < 1e5:
        return str(int(round(number)))
    return f"{number:,.2f}".rstrip("0").rstrip(".")


def _money_text(amount, currency):
    if currency and currency != "CNY":
        return f"{_fmt_num(amount)} {currency}"
    return f"¥{_fmt_num(amount)}"


def _account_state_text(status, unsubscribed="未开通"):
    """账号状态文案只在状态明确时给出；未知/采集故障一律「—」。

    不能把"没有窗口"直接当成"未开通"：接口结构漂移、网络故障也会没有窗口，
    那样会把可重试故障永久标成账号状态（与 OpenCode Go 的修复同一原则）。
    """
    status = str(status or "")
    if status == "unsubscribed":
        return unsubscribed
    if status == "unconfigured":
        return "未配置"
    return "—"


def _max_alertable_percent(state):
    """多窗口来源的汇总核心值：取最紧的窗口（与 health_of 的判定同源）。

    卡片圆环只展示第一个（最短周期）窗口；聚合卡是"核心指标汇总"，
    用最紧窗口才能反映真正卡住额度的那个（例如火山月窗 100%、5 小时窗 0%）。
    低置信度估算窗口（alertable=False）不参与。
    """
    percents = []
    for window in percent_pool(state.get("windows")):
        if window.get("alertable") is False:
            continue
        value = window.get("percent")
        if value is None:
            continue
        try:
            percents.append(float(value))
        except (TypeError, ValueError):
            continue
    return max(percents) if percents else None


def _core_percent(state):
    """聚合核心值用的百分比：优先最紧的可告警窗口，否则回退第一个窗口。

    opencode 的"观测峰值"窗口是估算值（alertable=False），但它就是该卡唯一
    的进度指标，不能因为不可告警就退化成「—」。
    """
    percent = _max_alertable_percent(state)
    if percent is not None:
        return percent
    windows = state.get("windows") or []
    if windows and windows[0].get("percent") is not None:
        try:
            return float(windows[0]["percent"])
        except (TypeError, ValueError):
            return None
    return None


def _window_identity(window):
    """窗口在前后两次快照之间的稳定标识。

    同一个 key 可能对应多个并行套餐（SCNet Token Plan 每个套餐一个窗口，共用
    scnet_tp_credits）。只按 key 建字典会让"最后一个套餐"成为所有窗口的对比
    基线，把套餐之间的固定差额当成每次轮询新增的消耗（2026-12-14 实测：两个
    已耗尽的包每 2 分钟产生一条 +10000 Credits 的假事件，把卡片永久顶到第一）。
    packageId 是适配器给出的套餐边界；没有它的单窗口来源行为不变。
    """
    key = str(window.get("key") or window.get("label") or "")
    package_id = str(window.get("packageId") or "")
    return f"{key}|{package_id}" if package_id else key


def display_view(inst, state, extras):
    """卡片展示决策：聚合卡核心值/是否有探测按钮/是否显示上次调用。

    前端只渲染这里给出的结果，不再按 inst.type 维护第二份类型表。
    """
    itype = inst["type"]
    balances = state.get("balances") or []
    core = "—"
    if itype == "volc_api":
        quota = extras.get("quota")
        if quota and quota.get("amount") is not None:
            core = _money_text(quota["amount"], quota.get("currency"))
        elif balances:
            core = f"{_fmt_num(balances[0].get('amount'))} {balances[0].get('currency') or ''}".strip()
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "deepseek":
        if balances:
            core = _money_text(balances[0].get("amount"), balances[0].get("currency"))
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "bigmodel_plan":
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "zcode_plan":
        issue = extras.get("currentIssue") or extras.get("latestIssue")
        if issue and issue.get("usageRatio") is not None:
            core = f"已用 {round(float(issue['usageRatio']) * 100)}%"
        else:
            core = _account_state_text(state.get("status"))
    elif itype in ("kimi", "volc"):
        # 多窗口来源：聚合卡取最紧的窗口，与 health_of 的 crit/warn 判定同源。
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(
                state.get("status"), "未订阅" if itype == "kimi" else "未开通")
    elif itype == "aliyun_coding":
        windows = state.get("windows") or []
        percent = windows[0].get("percent") if windows else None
        remain = windows[0].get("remainingPercent") if windows else None
        if percent is not None:
            used_pct = float(percent)
            rounded = round(used_pct)
            # 已用极小时取整会失真（实测 0.96% 被显示成"已用 1%"，网页端口径是"剩余 99.2%"）；
            # 低于 1% 时统一改用剩余百分比，与平台网页端一致。
            if used_pct < 1 and remain is not None and 0 < float(remain) < 100:
                core = f"剩 {round(float(remain), 1)}%"
            else:
                core = f"已用 {rounded}%"
        elif windows and windows[0].get("remaining") is not None:
            core = f"剩 {_fmt_num(windows[0]['remaining'])}"
        elif extras.get("subscriptionUnknown"):
            core = "待同步"      # 手里有套餐 Key，额度等待千问平台同步
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "nvidia":
        reach = extras.get("reachability") or []
        if reach:
            core = f"可达 {sum(1 for item in reach if item.get('reachable'))}/{len(reach)}"
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "opencode":
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "opencode_go":
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(state.get("status"), "未订阅")
    elif itype == "openkodo_plan":
        # 多窗口订阅：聚合核心值取最紧窗口（与 health_of 同源）
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(state.get("status"), "未订阅")
    elif itype == "minimax_code":
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "minimax_provider":
        balances = state.get("balances") or []
        if balances:
            core = _money_text(balances[0].get("amount"), balances[0].get("currency"))
        else:
            core = _account_state_text(state.get("status"))
    elif itype == "scnet":
        # SCNet 免费额度按天领取，分母滚动增长，百分比没有可比性；核心值只给
        # 当前剩余 token 总量（A/B 两个账号在前端按 type 合并后再汇总）。
        total = 0.0
        seen = False
        for win in state.get("windows") or []:
            unit = str(win.get("unit") or "tokens")
            if unit != "tokens":
                continue
            remaining = win.get("remaining")
            if remaining is None:
                continue
            try:
                total += float(remaining)
            except (TypeError, ValueError):
                continue
            seen = True
        if seen:
            core = f"剩 {_fmt_num(total)} tokens"
        else:
            today = (state.get("extras") or {}).get("todayTokens")
            if today is not None:
                core = f"今日 {_fmt_num(today)}"
            else:
                core = _account_state_text(state.get("status"))
    elif itype == "scnet_token_plan":
        # Token Plan 是套餐 Credits，仍有明确分母，保留百分比口径。
        percent = _core_percent(state)
        if percent is not None:
            core = f"已用 {round(percent)}%"
        else:
            today = (state.get("extras") or {}).get("todayTokens")
            if today is not None:
                core = f"今日 {_fmt_num(today)}"
            else:
                core = _account_state_text(state.get("status"))
    has_probe = itype in PROBE_TYPES
    return {
        "coreValue": core,
        "hasProbe": has_probe,
        "probeLabel": "测速" if itype == "nvidia" else "手动探测",
        "trackActivity": itype in CALL_TRACK_TYPES,
    }


class Monitor:
    POLL_GAP_MS = 200              # 相邻实例轮询的最小间隔
    REPORT_INTERVAL_MS = 30 * 60_000
    MAX_BACKOFF_S = 600            # 失败退避上限：10 分钟
    # 卡片刷新档位（2026-12-06 用户指令）：
    #   10 分钟内有真实调用的卡片 → 2 分钟；桌面端前 7 张主卡 → 5 分钟；
    #   被收进"其它来源"聚合卡的及其余来源 → 10 分钟。
    # 原先按实例 interval × 空闲倍率，改成按卡片（同 type 合并）的固定档位，
    # 这样"近期活跃加速"对所有卡片生效（千问额度也走同一套）。
    ACTIVE_REFRESH_S = 120
    MAIN_REFRESH_S = 300
    IDLE_REFRESH_S = 600
    ACTIVE_WINDOW_MS = 10 * 60_000  # 与前端 LIVE_WINDOW_MS 一致
    DESKTOP_MAIN_CARDS = 7          # 桌面端 7 张主卡 + 1 张聚合卡
    HEARTBEAT_CACHE_MS = 60_000
    SNAPSHOT_WINDOW_MS = 3 * 3600_000

    def __init__(self, config, store, alerts=None):
        self.cfg = config
        self.store = store
        self.lock = threading.RLock()
        self.states = {}          # instance_id -> 最新 Result.to_dict()
        self.last_activity = {}   # instance_id -> epoch ms
        self.due = {}             # instance_id -> 下次轮询 epoch ms
        self.fail_count = {}
        self.alerts = alerts or AlertEngine(config, store)
        self.stop_flag = threading.Event()
        self._last_report = 0
        self._started_at = now_ms()
        self._snapshot_cache = {}  # instance_id -> [(ts, payload_dict)]
        self._fiveh_anchor = {}    # iid -> 最近已知的火山 5 小时窗口重置时刻
        self.refresh_retry = {}    # iid -> {"fails", "mode", "ts", "err"}
        self._hb_cache = {}        # iid -> (ts, summary)
        self._spend_cache = {}     # iid -> (ts, entries)
        self._last_perf = {}       # iid -> 上次自动测速时间
        self._hourly_cache = {}    # iid -> (ts, 小时级消耗统计)
        self._status_cache = {"at": 0, "data": None}  # /api/status 结果缓存（STATUS_CACHE_MS 秒）
        self._status_build_lock = threading.Lock()   # 只串行"状态构建"，不涉及来源轮询
        # 缓存代次：build_status() 构建期间若发生失效（旧数据已作废），构建结果不能写回
        self._status_gen = 0
        self.STATUS_CACHE_MS = 20_000
        self._report_running = False
        self._perf_running = False

    def _card_key(self, inst):
        """实例所属卡片的键：仅 SCNet 按 type 合并，其余每个实例各自成卡。"""
        itype = inst.get("type")
        return itype if itype in MERGED_CARD_TYPES else inst.get("id")

    def _card_members(self, card_key):
        """同一张卡里的启用实例（独立订阅类型只有自己一个）。"""
        return [inst for inst in self.cfg["instances"]
                if inst.get("enabled", True) and self._card_key(inst) == card_key]

    def _desktop_main_cards(self, activity=None):
        """复制桌面端 groupInstances + orderedInstances 的排序，取前 7 张主卡。

        卡片默认按 type 聚合、独立订阅类型按实例拆卡；组活跃时间取成员最大值。
        排序设置是 manual 时按 manual_order，否则按最近调用倒序、从未调用的按
        配置顺序垫底。只用于决定 5 分钟 / 10 分钟档位，不参与 UI 渲染。
        """
        activity = self.last_activity if activity is None else activity
        order = list(self.cfg.get("manual_order") or [])
        rank = {iid: index for index, iid in enumerate(order)}
        groups = {}
        for index, inst in enumerate(self.cfg["instances"]):
            if not inst.get("enabled", True) or not cfgmod.is_configured(inst):
                continue
            key = self._card_key(inst)
            info = groups.setdefault(key, {"last": 0, "rank": 999, "index": index})
            info["last"] = max(info["last"], activity.get(inst["id"], 0) or 0)
            info["rank"] = min(info["rank"], rank.get(inst["id"], 999))
            info["index"] = min(info["index"], index)
        entries = list(groups.items())
        if self.cfg.get("ordering", "activity") == "manual":
            entries.sort(key=lambda pair: (pair[1]["rank"], pair[1]["index"]))
        else:
            entries.sort(key=lambda pair: (0 if pair[1]["last"] else 1,
                                           -pair[1]["last"],
                                           pair[1]["rank"], pair[1]["index"]))
        # 前端只在来源超过 8 张时才把第 8 张起收进"其它来源"聚合卡；
        # 恰好 8 张时 8 张都完整可见，都应该算主卡（5 分钟档）。
        limit = (self.DESKTOP_MAIN_CARDS if len(entries) > self.DESKTOP_MAIN_CARDS + 1
                 else len(entries))
        return {key for key, _ in entries[:limit]}

    def refresh_interval(self, iid, *, activity=None, main_cards=None):
        """实例所属卡片的刷新间隔（秒）：活跃 120 / 主卡 300 / 聚合与其余 600。"""
        activity = self.last_activity if activity is None else activity
        inst = next((item for item in self.cfg["instances"] if item["id"] == iid), None)
        if inst is None:
            return self.IDLE_REFRESH_S
        card_key = self._card_key(inst)
        now = now_ms()
        if any(activity.get(member["id"]) and
               now - activity[member["id"]] < self.ACTIVE_WINDOW_MS
               for member in self._card_members(card_key)):
            return self.ACTIVE_REFRESH_S
        if main_cards is None:
            main_cards = self._desktop_main_cards(activity)
        return self.MAIN_REFRESH_S if card_key in main_cards else self.IDLE_REFRESH_S

    # ---- 调度 ------------------------------------------------------------
    @staticmethod
    def _poll_phase(iid):
        """稳定相位：跨进程/重启不变，避免重启后所有实例同一秒请求。"""
        digest = hashlib.blake2b(str(iid).encode("utf-8"), digest_size=8).digest()
        return int.from_bytes(digest, "big") % 60_000

    def _next_due(self, iid, interval_seconds):
        interval_ms = max(int(interval_seconds) * 1000, 30_000)
        phase = self._poll_phase(iid) % interval_ms
        anchor = self._started_at + phase
        now = now_ms()
        elapsed = max(0, now - anchor)
        next_at = anchor + (elapsed // interval_ms + 1) * interval_ms
        while next_at <= now + self.POLL_GAP_MS:
            next_at += interval_ms
        return next_at

    def start(self):
        now = now_ms()
        for index, inst in enumerate(self.cfg["instances"]):
            self.due[inst["id"]] = now + 500 + index * 300   # 启动也不并发
            self._restore_last_activity(inst["id"])
        threading.Thread(target=self._loop, name="scheduler", daemon=True).start()

    def stop(self):
        self.stop_flag.set()
        try:
            self.alerts.stop()
        except Exception:  # noqa: BLE001
            pass

    def request_refresh(self, inst_id=None):
        self._invalidate_status()
        targets = None
        if inst_id not in (None, "all"):
            targets = {item for item in str(inst_id).split(",") if item}
        with self.lock:
            for inst in self.cfg["instances"]:
                if targets is None or inst["id"] in targets:
                    self.due[inst["id"]] = now_ms()

    def sync_instances(self, instances):
        """配置保存后：清理已删除/已停用实例的运行态，给新实例排一次更新。"""
        alive = {inst["id"] for inst in instances}
        self._invalidate_status()
        removed = []
        with self.lock:
            for iid in list(self.states):
                if iid not in alive:
                    for mapping in (self.states, self.due, self.last_activity,
                                    self.fail_count, self.refresh_retry,
                                    self._snapshot_cache, self._hb_cache,
                                    self._spend_cache, self._fiveh_anchor,
                                    self._last_perf):
                        mapping.pop(iid, None)
                    removed.append(iid)
            now = now_ms()
            for inst in instances:
                self.due.setdefault(inst["id"], now + 1000)
        # 清告警要落盘（alerts._save），不能持锁做 I/O；
        # 已停用（enabled=false）的实例同样要清：它不再被轮询，告警永远等不到
        # "恢复"，面板上会一直挂着幽灵告警。
        for iid in removed:
            self.alerts.forget(iid)
        for inst in instances:
            if not inst.get("enabled", True):
                self.alerts.forget(inst["id"])

    def _loop(self):
        while not self.stop_flag.is_set():
            try:
                self._poll_due()
                self._maybe_run_reports()
                self.store.cleanup()
            except Exception as exc:  # noqa: BLE001 - 调度线程永不退出
                print(f"[scheduler] {exc}", file=sys.stderr)
            self.stop_flag.wait(1.0)

    def _poll_due(self):
        now = now_ms()
        due_items = []
        for inst in list(self.cfg["instances"]):
            if not inst.get("enabled", True):
                continue
            if now < self.due.get(inst["id"], 0):
                continue
            due_items.append(inst)
        # 本轮的主卡集合按轮询开始时的活跃度算一次；"活跃"档位仍逐实例实时判断，
        # 这样某张卡刚被调用时，它自己的下一次轮询会立即缩短到 2 分钟。
        # 只在确实有到期实例时计算，避免每秒都做配置/文件检查。
        main_cards = self._desktop_main_cards() if due_items else set()
        for index, inst in enumerate(due_items):
            iid = inst["id"]
            if not cfgmod.is_configured(inst):
                with self.lock:
                    self.states[iid] = Result(
                        ok=False, status="unconfigured",
                        error=cfgmod.config_issue(inst) or "未配置密钥，请在设置中填写").to_dict()
                    self.due[iid] = now_ms() + 60_000
                # 状态变了必须让 /api/status 缓存失效，否则卡片继续显示旧数据（最长 20s）
                self._invalidate_status()
                continue
            self.poll_instance(inst)
            fails = min(self.fail_count.get(iid, 0), 5)
            interval = self.refresh_interval(iid, main_cards=main_cards)
            interval = min(interval * (2 ** fails if fails else 1), self.MAX_BACKOFF_S)
            jitter = (self._poll_phase(iid) % 2001 - 1000) / 1000.0   # ±10%
            interval = max(30, interval * (1 + jitter * 0.1))
            with self.lock:
                nxt = self._next_due(iid, interval)
                # poll_instance 失败沿用旧数据时已安排 30s 重试，不要推后
                if not (self.due.get(iid, 0) > now_ms() and self.due[iid] < nxt):
                    self.due[iid] = nxt
            if index < len(due_items) - 1:
                time.sleep(self.POLL_GAP_MS / 1000)   # 串行，绝不同时打多个来源
        if due_items:
            with self.lock:
                start = not self._perf_running
                if start:
                    self._perf_running = True
            if start:
                # 测速是真实推理（最长 2×90s/模型），必须离开调度线程，否则整轮轮询停摆
                threading.Thread(target=self._run_perf_batch, args=(due_items,),
                                 name="perf-probe", daemon=True).start()

    def _run_perf_batch(self, due_items):
        try:
            for inst in due_items:
                self._maybe_probe_perf(inst)
        finally:
            with self.lock:
                self._perf_running = False

    def _maybe_probe_perf(self, inst):
        """NVIDIA 每小时测速（默认 manual 不跑）：最后一次已知数据超过 1 小时才补。"""
        if inst.get("type") != "nvidia":
            return
        if (inst.get("options", {}) or {}).get("perf_probe") != "hourly":
            return
        if not cfgmod.is_configured(inst):
            return
        iid = inst["id"]
        if now_ms() - self._last_perf.get(iid, 0) < 3600_000:
            return
        self._last_perf[iid] = now_ms()
        adapter = ADAPTERS.get("nvidia")
        try:
            result = adapter.probe(inst)
        except Exception as exc:  # noqa: BLE001 - 测速失败不影响数据
            print(f"[perf:{iid}] {exc}", file=sys.stderr)
            return
        perf = ((result.extras or {}).get("reachability") or [])
        current = self.states.get(iid)
        if not current or not perf:
            return
        with self.lock:
            extras = dict(current.get("extras") or {})
            merged = []
            old = {r.get("model"): r for r in extras.get("reachability") or []}
            for item in perf:
                base = dict(old.get(item.get("model"), {}))
                if item.get("perf"):
                    base["perf"] = item["perf"]
                merged.append(base or item)
            extras["reachability"] = merged
            current["extras"] = extras
        self._invalidate_status()

    def invalidate_status(self):
        """公开入口：设置/告警阈值等变更后让 /api/status 缓存立即作废。"""
        self._invalidate_status()

    def _invalidate_status(self):
        """作废 /api/status 缓存。

        代次必须自增：build_status() 在锁外构建数据，构建期间若有轮询写入触发
        失效，旧构建结果若照写回就会把这次失效吞掉，接口会多返回一段旧数据。
        """
        with self.lock:
            self._status_gen += 1
            self._status_cache = {"at": 0, "data": None}

    # ---- 轮询 ------------------------------------------------------------
    def _merge_probe_payload(self, iid, payload):
        """手动探测只回答"还能不能用"：合并可达性/耗尽，不覆盖已有窗口与模型用量。"""
        with self.lock:
            prev = self.states.get(iid)
        if not prev or not prev.get("ok"):
            return payload
        merged = {**prev}
        for key in ("ok", "status", "fetchedAt", "latencyMs", "quality", "error"):
            if key in payload:
                merged[key] = payload[key]
        extras = dict(prev.get("extras") or {})
        extras.update(payload.get("extras") or {})
        merged["extras"] = extras
        return merged

    def _perf_cache_path(self, iid):
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(iid))
        return os.path.join(DATA_DIR, "perf", f"{safe}.json")

    def _perf_cache_load(self, iid):
        """测速结果需要跨进程留存：内存态每次重启都清空，但测速一轮要 1~2 分钟。"""
        path = self._perf_cache_path(iid)
        try:
            with open(path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return {}, None
        probed_at = int(data.get("probedAt") or 0)
        if now_ms() - probed_at > PERF_CACHE_TTL_MS:
            return {}, None
        return data.get("items") or {}, probed_at

    def _perf_cache_save(self, iid, payload):
        extras = payload.get("extras") or {}
        items = {}
        for item in extras.get("reachability") or []:
            if item.get("perf") or item.get("perfError"):
                items[item.get("model") or ""] = {"perf": item.get("perf"),
                                                 "perfError": item.get("perfError"),
                                                 "perfAttempts": item.get("perfAttempts")}
        if not items:
            return
        probed_at = extras.get("perfProbedAt") or now_ms()
        path = self._perf_cache_path(iid)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"probedAt": probed_at, "items": items}, fh, ensure_ascii=False)
            os.replace(tmp, path)
        except OSError:
            pass

    def _carry_perf(self, iid, payload):
        """目录刷新会丢掉上一次测速结果：按模型把 perf 从旧状态/磁盘缓存接回来。"""
        with self.lock:
            prev = self.states.get(iid)
        extras = payload.get("extras") or {}
        cached, cached_at = self._perf_cache_load(iid)
        old = {item.get("model"): item
               for item in ((prev or {}).get("extras") or {}).get("reachability") or []}
        carried = 0
        for item in extras.get("reachability") or []:
            model = item.get("model")
            base = old.get(model)
            if not (base and (base.get("perf") or base.get("perfError"))):
                base = cached.get(model)
            if base and (base.get("perf") or base.get("perfError")):
                if base.get("perf"):
                    item["perf"] = base["perf"]
                if base.get("perfError"):
                    item["perfError"] = base["perfError"]
                if base.get("perfAttempts"):
                    item["perfAttempts"] = base["perfAttempts"]
                item["probeScope"] = "catalog_auth_plus_perf_probe"
                carried += 1
        if carried:
            probed_at = ((prev or {}).get("extras") or {}).get("perfProbedAt") or cached_at
            extras["perfProbedAt"] = probed_at
        return payload

    def poll_instance(self, inst, probe=False):
        adapter = ADAPTERS.get(inst["type"])
        iid = inst["id"]
        if adapter is None:
            result = Result(error=f"未知来源类型 {inst['type']}")
        elif not cfgmod.is_configured(inst):
            result = Result(ok=False, status="unconfigured",
                            error=cfgmod.config_issue(inst) or "未配置密钥")
            with self.lock:
                self.states[iid] = result.to_dict()
            self._invalidate_status()
            return result
        else:
            try:
                if probe:
                    if not hasattr(adapter, "probe"):
                        raise ValueError("该来源不支持真实推理探测")
                    result = adapter.probe(inst)
                else:
                    result = adapter.fetch(inst)
            except Exception as exc:  # noqa: BLE001
                result = Result(error=f"适配器异常: {exc}")

        payload = result.to_dict()
        if not probe and inst["type"] == "nvidia":
            payload = self._carry_perf(iid, payload)
        if probe:
            payload = self._merge_probe_payload(iid, payload)
            if inst["type"] == "nvidia":
                self._perf_cache_save(iid, payload)
        self._persist_rotated_web_token(iid, payload)
        self._patch_volc_five_hour_reset(iid, payload)

        # 账号级状态（未订阅/未配置）不是采集故障：刷新状态与时间，但不计入失败退避。
        if str(result.status) in ("unsubscribed", "unconfigured"):
            # 账号状态不否定"最近被调用"：显式调用记录（extras.lastActivityAt）
            # 仍要计入，否则 ZCode 等客户端已在用、卡片却永远显示旧时间。
            self._note_payload_activity(iid, payload)
            with self.lock:
                self.states[iid] = payload
                self.refresh_retry.pop(iid, None)
                self.fail_count[iid] = 0
            self._invalidate_status()
            return result

        ok = bool(result.ok)
        with self.lock:
            prev_ok_state = self.states.get(iid) if not ok else None
            if ok or not (prev_ok_state and prev_ok_state.get("ok")):
                self.states[iid] = payload
            if ok:
                self.refresh_retry.pop(iid, None)
            else:
                info = self.refresh_retry.setdefault(iid, {"fails": 0})
                info["fails"] += 1
                info["mode"] = "failed" if info["fails"] >= 2 else "retrying"
                info["ts"] = now_ms()
                info["err"] = str(result.error or "未知错误")[:200]
                if prev_ok_state and prev_ok_state.get("ok"):
                    self.due[iid] = now_ms() + 30_000
                elif info["fails"] >= 3:
                    self.states[iid] = payload

        if not ok:
            self.fail_count[iid] = self.fail_count.get(iid, 0) + 1
        if not probe:
            self.store.exec(
                "INSERT INTO heartbeats(instance_id, ts, ok, latency_ms, error) VALUES(?,?,?,?,?)",
                (iid, now_ms(), 1 if ok else 0, int(result.latency_ms), result.error))
        if ok:
            ts = now_ms()
            self.fail_count[iid] = 0
            self._detect_activity(inst, payload)
            self.store.exec(
                "INSERT INTO snapshots(instance_id, ts, payload) VALUES(?,?,?)",
                (iid, ts, json.dumps(slim_payload(payload), ensure_ascii=False)))
            self._rollup_balance_daily(iid, payload)
            self._note_payload_activity(iid, payload)
            self._record_exhaustion(iid, payload)
            with self.lock:
                cache = [item for item in self._snapshot_cache.get(iid, [])
                         if item[0] >= ts - self.SNAPSHOT_WINDOW_MS]
                cache.append((ts, slim_payload(payload)))
                self._snapshot_cache[iid] = cache
            if probe:
                # 手动探测会写活动流，但它不是 agent 调用：不能刷新“上次调用”、
                # LIVE 状态或按活跃度排序，也不能阻止空闲降频。
                self.store.exec(
                    "INSERT INTO activity(ts, instance_id, kind, detail) VALUES(?,?,?,?)",
                    (ts, iid, "probe", "手动真实推理探测"))
            self.alerts.evaluate(inst, payload)
        self._invalidate_status()
        return result

    def _rollup_balance_daily(self, iid, payload):
        balances = payload.get("balances") or []
        if not balances:
            return
        date_str = dt.date.today().isoformat()
        ts = now_ms()
        for balance in balances:
            amount = balance.get("amount")
            if amount is None:
                continue
            label = balance.get("label") or "余额"
            self.store.exec(
                """INSERT INTO balance_daily
                       (instance_id, date, label, first_amount, last_amount, first_ts, last_ts)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(instance_id, date, label) DO UPDATE SET
                       last_amount=excluded.last_amount, last_ts=excluded.last_ts""",
                (iid, date_str, label, amount, amount, ts, ts))
        with self.lock:
            self._spend_cache.pop(iid, None)

    def _patch_volc_five_hour_reset(self, iid, payload):
        wins = payload.get("windows") or []
        if not wins or wins[0].get("key") != "five_hour":
            return
        if wins[0].get("resetAt"):
            self._fiveh_anchor[iid] = int(wins[0]["resetAt"])
            return
        anchor = self._fiveh_anchor.get(iid)
        if not anchor:
            return
        five_h = 5 * 3600_000
        now = now_ms()
        nxt = anchor + ((now - anchor + five_h - 1) // five_h) * five_h
        if nxt <= now:
            nxt += five_h
        wins[0]["resetAt"] = int(nxt)
        wins[0]["resetEstimated"] = True

    def _detect_activity(self, inst, payload):
        prev = self._prev_snapshot(inst["id"])
        events = []
        if prev:
            prev_win = {}
            ambiguous = set()
            for old_window in prev.get("windows", []):
                ident = _window_identity(old_window)
                if ident in prev_win:
                    ambiguous.add(ident)
                prev_win[ident] = old_window
            seen = set()
            for win in payload.get("windows", []):
                ident = _window_identity(win)
                if ident in ambiguous or ident in seen:
                    continue
                seen.add(ident)
                old = prev_win.get(ident)
                if not old:
                    continue
                new_used, old_used = win.get("used"), old.get("used")
                if new_used is None or old_used is None:
                    continue
                delta = new_used - old_used
                if delta > 1e-9:
                    events.append({"kind": "usage",
                                   "detail": f"{win['label']} +{self._fmt_num(delta)} {win.get('unit', '')}".strip()})
                elif delta < -1e-9:
                    events.append({"kind": "reset",
                                   "detail": f"{win['label']} 窗口已重置（重置前 {self._fmt_num(old_used)}）"})
            prev_bal = {b.get("label"): b for b in prev.get("balances", [])}
            for balance in payload.get("balances", []):
                old = prev_bal.get(balance.get("label"))
                if not old:
                    continue
                new_amt, old_amt = balance.get("amount"), old.get("amount")
                if new_amt is None or old_amt is None:
                    continue
                if old_amt - new_amt > 1e-6:
                    events.append({"kind": "spend",
                                   "detail": f"{balance['label']} -{old_amt - new_amt:.2f} {balance.get('currency') or ''}".strip()})
            prev_usage = {u.get("model"): u for u in prev.get("usages", [])}
            token_fields = ("inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens")
            for usage in payload.get("usages", []):
                old = prev_usage.get(usage.get("model"))
                if not old:
                    continue
                new_tokens = sum(usage.get(field) or 0 for field in token_fields)
                old_tokens = sum(old.get(field) or 0 for field in token_fields)
                delta = new_tokens - old_tokens
                if delta > 0:
                    requests = (usage.get("requests") or 0) - (old.get("requests") or 0)
                    detail = f"{usage.get('model')} +{self._fmt_num(delta)} tokens"
                    if requests > 0:
                        detail += f" / +{requests} 请求"
                    events.append({"kind": "usage", "detail": detail})
        if events:
            ts = now_ms()
            # 规则 117（2026-12-01 用户指令：微型调用不计入“上次调用”）：额度数字的
            # 变化（usage/spend 事件）只给“没有显式调用记录”的来源当活跃度兜底。
            # 有 extras.lastActivityAt（网关/会话日志归因）的来源，微型调用造成的
            # 微小额度抖动不得把“上次调用”顶新——事件行仍写入 activity 表供诊断
            # 时间线查看，但不参与 last_activity。
            explicit = isinstance(
                (payload.get("extras") or {}).get("lastActivityAt"), (int, float))
            if (any(event["kind"] in CALL_ACTIVITY_KINDS for event in events)
                    and not explicit):
                with self.lock:
                    self.last_activity[inst["id"]] = ts
            for event in events:
                self.store.exec(
                    "INSERT INTO activity(ts, instance_id, kind, detail) VALUES(?,?,?,?)",
                    (ts, inst["id"], event["kind"], event["detail"]))

    @staticmethod
    def _fmt_num(value):
        if value is None:
            return "?"
        if abs(value - round(value)) < 0.01 and abs(value) < 100000:
            return str(int(round(value)))
        return f"{value:.2f}"

    def _record_exhaustion(self, iid, payload):
        record = (payload.get("extras") or {}).get("exhaustion")
        if not isinstance(record, dict):
            return
        ts = int(record.get("at") or now_ms())
        try:
            rows = self.store.query("SELECT ts, source FROM exhaustions WHERE instance_id=?", (iid,))
        except Exception:  # noqa: BLE001
            return
        incoming_confirmed = is_confirmed_exhaustion(record)
        existing_confirmed = bool(rows and is_confirmed_exhaustion(rows[0]))
        if existing_confirmed and not incoming_confirmed:
            return  # 疑似 429 永远不能覆盖最近一次真实确认
        if rows and existing_confirmed == incoming_confirmed and (rows[0]["ts"] or 0) >= ts:
            return
        self.store.exec(
            """INSERT INTO exhaustions(instance_id, ts, day, day_tokens, peak_tokens, peak_day, source)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(instance_id) DO UPDATE SET ts=excluded.ts, day=excluded.day,
                 day_tokens=excluded.day_tokens, peak_tokens=excluded.peak_tokens,
                 peak_day=excluded.peak_day, source=excluded.source""",
            (iid, ts, record.get("day"), record.get("dayTokens"), record.get("peakTokens"),
             record.get("peakDay"), record.get("source")))

    def _exhaustion_map(self):
        try:
            rows = self.store.query(
                "SELECT instance_id, ts, day, day_tokens, peak_tokens, peak_day, source FROM exhaustions")
        except Exception:  # noqa: BLE001
            return {}
        return {r["instance_id"]: {"at": r["ts"], "day": r["day"], "dayTokens": r["day_tokens"],
                                   "peakTokens": r["peak_tokens"], "peakDay": r["peak_day"],
                                   "confirmed": is_confirmed_exhaustion(r), "source": r["source"]}
                for r in rows}

    def _persist_rotated_web_token(self, iid, payload):
        web_monthly = ((payload.get("extras") or {}).get("webMonthly") or {})
        rotated = web_monthly.pop("rotatedRefreshToken", None)
        if not rotated:
            return
        inst = next((i for i in self.cfg["instances"] if i["id"] == iid), None)
        if not inst:
            return
        creds = inst.setdefault("credentials", {})
        if creds.get("web_token") == rotated:
            return
        creds["web_token"] = rotated
        try:
            cfgmod.save_config(self.cfg)
        except OSError as exc:
            print(f"[config] 网页授权回写失败: {exc}", file=sys.stderr)

    def _note_payload_activity(self, iid, payload):
        """把适配器给出的显式调用时间写入 last_activity。

        显式记录（`extras.lastActivityAt` / `usages[].lastObservedAt` /
        `windows[].lastActivityAt`）是"这个来源真实最近一次调用"的权威答案，所以
        允许**双向更新**（可前进也可回退）：冒烟测试过滤、口径修正等情况下，新值
        可能比内存里的旧值更早，只允许前进就会把过期值永久钉住
        （2026-12-04 实测：规则改完后 volc-api 仍停在自检的 21:42）。

        没有显式记录时才不动——那种情况由 `_detect_activity` 的额度差兜底。
        """
        timestamps = [payload.get("extras", {}).get("lastActivityAt")]
        timestamps.extend(usage.get("lastObservedAt") for usage in payload.get("usages", []))
        timestamps.extend(window.get("lastActivityAt") for window in payload.get("windows", []))
        present = [value for value in timestamps if isinstance(value, (int, float))]
        if not present:
            return
        latest = max(present)
        if self.last_activity.get(iid) != latest:
            with self.lock:
                self.last_activity[iid] = int(latest)

    def _restore_last_activity(self, iid):
        # 手动探测、窗口重置不是 agent 调用，不能算作活跃或“上次调用”。
        placeholders = ",".join("?" for _ in CALL_ACTIVITY_KINDS)
        rows = self.store.query(
            f"SELECT MAX(ts) ts FROM activity WHERE instance_id=? AND kind IN ({placeholders})",
            (iid, *CALL_ACTIVITY_KINDS))
        latest = rows[0]["ts"] if rows and rows[0]["ts"] else None
        rows = self.store.query(
            "SELECT payload FROM snapshots WHERE instance_id=? ORDER BY ts DESC LIMIT 1", (iid,))
        explicit = False
        if rows:
            try:
                payload = json.loads(rows[0]["payload"])
            except json.JSONDecodeError:
                payload = None
            if payload:
                self._note_payload_activity(iid, payload)
                # 快照已带显式调用记录时，历史 usage/spend 行不再覆盖它——其中可能
                # 只是微型调用造成的额度抖动（2026-12-01 用户指令，规则 117）。
                explicit = isinstance(
                    (payload.get("extras") or {}).get("lastActivityAt"), (int, float))
        if latest and latest > self.last_activity.get(iid, 0) and not explicit:
            self.last_activity[iid] = latest

    def _prev_snapshot(self, iid):
        """优先用内存缓存（调度刚写入的那条之前一条），缓存不命中才查库。"""
        with self.lock:
            cache = self._snapshot_cache.get(iid) or []
        if len(cache) >= 2:
            return cache[-1][1]
        rows = self.store.query(
            "SELECT payload FROM snapshots WHERE instance_id=? ORDER BY ts DESC LIMIT 2", (iid,))
        if len(rows) >= 2:
            try:
                return json.loads(rows[1]["payload"])
            except json.JSONDecodeError:
                return None
        return None

    # ---- 报表 ------------------------------------------------------------
    def _maybe_run_reports(self):
        now = now_ms()
        with self.lock:
            if now - self._last_report < self.REPORT_INTERVAL_MS or self._report_running:
                return
            self._last_report = now
            self._report_running = True

        def run():
            try:
                refresh_reports(self.store, self.cfg)
            except Exception as exc:  # noqa: BLE001 - 报表失败不影响轮询
                print(f"[reports] {exc}", file=sys.stderr)
            finally:
                with self.lock:
                    self._report_running = False

        # 报表要打外部用量接口（首轮可能很慢），放后台线程，别阻塞轮询
        threading.Thread(target=run, name="reports", daemon=True).start()

    # ---- 状态构建 ----------------------------------------------------------
    def _cached_status(self, now):
        """缓存命中则按缓存时刻修正倒计时后返回；未命中返回 None。"""
        cached = self._status_cache
        if not (cached["data"] and now - cached["at"] < self.STATUS_CACHE_MS):
            return None
        data = dict(cached["data"])
        data["now"] = now
        age_s = int((now - cached["at"]) / 1000)
        if age_s:
            data["instances"] = [
                {**entry, "nextDueIn": max(0, (entry.get("nextDueIn") or 0) - age_s)}
                for entry in cached["data"]["instances"]]
        return data

    def build_status(self):
        now = now_ms()
        data = self._cached_status(now)
        if data is not None:
            return data
        # 状态构建要遍历全部实例并跑若干次查询，耗时随实例数增长；多个客户端同时打
        # /api/status 会各构建一遍（重复查询 + 后写覆盖先写）。用一把独立的构建锁
        # 串行化"构建"这一步——只串行状态构建，不涉及来源轮询，铁律 1 不受影响。
        with self._status_build_lock:
            data = self._cached_status(now_ms())
            if data is not None:
                return data
            return self._build_status()

    def _build_status(self):
        now = now_ms()
        with self.lock:
            states = dict(self.states)
            last_activity = dict(self.last_activity)
            due = dict(self.due)
            retry = {key: dict(value) for key, value in self.refresh_retry.items()}
            gen = self._status_gen   # 记下构建开始时的代次
        exhaustion_map = self._exhaustion_map()
        quota = load_quota()
        alerts_cfg = self.cfg.get("alerts") or {}
        main_cards = self._desktop_main_cards(last_activity)
        instances = []
        for inst in self.cfg["instances"]:
            iid = inst["id"]
            issue = cfgmod.config_issue(inst)
            entry = {
                "id": iid, "type": inst["type"], "name": inst["name"],
                "group": inst.get("group", "plan"),
                "enabled": inst.get("enabled", True),
                # 实际生效的刷新间隔（120/300/600 秒），不是配置里的历史字段
                "interval": self.refresh_interval(iid, activity=last_activity,
                                                  main_cards=main_cards),
                "configured": issue is None,
                "configIssue": issue,
                "lastActivityAt": last_activity.get(iid),
                "nextDueIn": max(0, int((due.get(iid, 0) - now) / 1000)),
            }
            state = states.get(iid)
            # 心跳汇总只取一次：原先 _state_view 与这里各调一次（第二次命中 60s 缓存，
            # 但仍是两次调用 + 同一份口径两处消费）
            heartbeat = self._heartbeat_summary(iid)
            if state:
                entry["state"] = self._state_view(iid, inst, state, quota, exhaustion_map,
                                                  retry, heartbeat)
            else:
                entry["state"] = None
            entry["heartbeats"] = heartbeat
            entry["health"] = health_of(entry, alerts_cfg.get("warn_pct", 80),
                                        alerts_cfg.get("crit_pct", 95))
            instances.append(entry)
        data = {
            "now": now,
            "version": web_version(),
            "settings": {
                "theme": self.cfg.get("theme", "dark"),
                "ordering": self.cfg.get("ordering", "activity"),
                "manualOrder": self.cfg.get("manual_order", []),
                "einkReloadMinutes": self.cfg.get("eink_reload_minutes", 10),
            },
            "instances": instances,
            # 调度到期提醒放在最前：它要求用户做决定（续期/删策略），
            # 不应被额度告警的滚动顺序淹没。
            "alerts": (order_schedule.expired_alerts(self.cfg)
                       + self.alerts.active_alert_list()),
            "alertEvents": self.alerts.event_tail(20),
        }
        with self.lock:
            # 构建期间发生过失效（代次变化）说明这份数据已经过期，写回会把失效吞掉
            if gen == self._status_gen:
                self._status_cache = {"at": now_ms(), "data": data}
        return data

    def _state_view(self, iid, inst, state, quota, exhaustion_map, retry, heartbeat=None):
        """把内存态转成 API 视图：去掉 raw/rawText，补燃速、日消耗、心跳、quota。"""
        burn = self._burn_map(iid)
        windows = []
        for window in state.get("windows", []) or []:
            merged = dict(window)
            merged.update(burn.get(window.get("key"), {}))
            windows.append(merged)
        balances = []
        spend = self._daily_spend_map(iid)
        for balance in state.get("balances", []) or []:
            merged = dict(balance)
            amount = spend.get(balance.get("label") or "余额")
            if amount:
                merged["dailySpend"] = amount
            balances.append(merged)
        extras = dict(state.get("extras") or {})
        if heartbeat is None:
            heartbeat = self._heartbeat_summary(iid)
        # 账号状态（未订阅/未配置）不是采集：心跳表里可能残留切换前的失败行，
        # 拿它算 24h 成功率会把「未开通」误显示成「24h 0%」。
        if str(state.get("status")) not in ("unsubscribed", "unconfigured"):
            if heartbeat.get("success24h") is not None or heartbeat.get("avgLatencyMs") is not None:
                extras["heartbeat"] = {"success24h": heartbeat["success24h"],
                                       "avgLatencyMs": heartbeat["avgLatencyMs"]}
        if inst["type"] == "volc_api" and quota:
            extras["quota"] = quota
        burn = self._burn_estimate(iid, inst, state, quota if inst["type"] == "volc_api" else None)
        if burn:
            extras["burnEstimate"] = burn
        if inst["type"] == "deepseek":
            entries = self._spend_entries(iid, 7)
            if entries:
                extras["spendDaily"] = entries
        recorded = exhaustion_map.get(iid)
        if recorded:
            current = extras.get("exhaustion") or {}
            recorded_confirmed = is_confirmed_exhaustion(recorded)
            current_confirmed = is_confirmed_exhaustion(current)
            if (recorded_confirmed and not current_confirmed) or (
                    recorded_confirmed == current_confirmed
                    and (current.get("at") or 0) <= recorded["at"]):
                extras["exhaustion"] = recorded
        if inst["type"] == "opencode":
            daily_totals = extras.get("dailyTotals") or {}
            today = quota_day_for(dt.datetime.now())
            current_tokens = extras.get("currentDayTokens")
            if current_tokens is None:
                current_tokens = next((w.get("used") for w in windows
                                       if w.get("key") == "observed_peak"), 0)
            if extras.get("currentDay") != today:
                # 08:34 后才进入新额度日；旧快照 token 不能冒充新额度日用量。
                current_tokens = daily_totals.get(today)
                event = extras.get("exhaustion") or {}
                if current_tokens is None:
                    current_tokens = (event.get("dayTokens")
                                      if event.get("day") == today and is_confirmed_exhaustion(event)
                                      else 0)
            rebuilt = build_observed_window(
                current_tokens, daily_totals, extras.get("historyDays") or 7,
                exhaustion=extras.get("exhaustion"), today=today)
            extras["currentDay"] = today
            extras["currentDayTokens"] = current_tokens
            rebuilt.update({"peakDailyTokens": extras.get("peakDailyTokens"),
                            "peakDay": extras.get("peakDay")})
            merged_windows = []
            found = False
            for window in windows:
                if window.get("key") != "observed_peak":
                    merged_windows.append(window)
                    continue
                item = dict(rebuilt)
                for key in ("burnRatePerHour", "etaExhaustAt"):
                    if window.get(key) is not None:
                        item[key] = window[key]
                merged_windows.append(item)
                found = True
            if not found:
                merged_windows.insert(0, rebuilt)
            windows = merged_windows
            for key in ("previousDayTokens", "referenceSource", "referenceDay", "currentDayExhausted",
                        "quotaDayResetLocal", "quotaDayResetEstimated"):
                extras[key] = rebuilt.get(key)
        display_state = {**state, "windows": windows}
        extras["display"] = display_view(inst, display_state, extras)
        view = {key: state.get(key) for key in
                ("ok", "error", "status", "quality", "fetchedAt", "latencyMs",
                 "usages", "bills")}
        view["windows"] = windows
        view["balances"] = balances
        view["extras"] = extras
        info = retry.get(iid)
        if info:
            view["refresh"] = {"mode": info["mode"], "ts": info["ts"]}
        return view

    def window_series(self, iid, hours=3.0):
        return self._window_series(iid, hours)

    def _window_series(self, iid, hours=3.0):
        now = now_ms()
        cutoff = now - int(hours * 3600_000)
        with self.lock:
            cache = self._snapshot_cache.get(iid) or []
        # 只有内存缓存"覆盖整段窗口且最新"时才用它；否则回库（重启后缓存只有几分钟，不能算燃速）
        if cache and cache[0][0] <= cutoff + 60_000 and cache[-1][0] >= now - 600_000:
            return [(ts, payload) for ts, payload in cache if ts >= cutoff]
        rows = self.store.query(
            "SELECT ts, payload FROM snapshots WHERE instance_id=? AND ts>=? ORDER BY ts",
            (iid, cutoff))
        series = []
        for row in rows:
            try:
                series.append((row["ts"], json.loads(row["payload"])))
            except json.JSONDecodeError:
                continue
        with self.lock:
            # 只把窗口内的行写回内存缓存：/api/history?hours=168 会一次拉 7 天，
            # 直接覆盖会把 3 小时的燃速缓存膨胀成两千行。
            self._snapshot_cache[iid] = [row for row in series
                                         if row[0] >= now - self.SNAPSHOT_WINDOW_MS]
        return series

    def _burn_map(self, iid):
        """一次遍历序列，按窗口 key 计算燃速/预计用尽；避免每个窗口各扫一遍。"""
        series = self._window_series(iid)
        points = {}
        for ts, payload in series:
            for window in payload.get("windows", []) or []:
                key = window.get("key")
                # 有的来源只给百分比（kimi/opencode_go），有的只给绝对值（volc AFP）：
                # 统一取"已用量"，百分比窗口的燃速单位就是 百分点/小时
                value = window.get("used")
                if value is None:
                    value = window.get("percent")
                if value is None:
                    continue
                points.setdefault(key, []).append(
                    (ts, float(value), window.get("remaining")))
        out = {}
        now = now_ms()
        for key, pts in points.items():
            if len(pts) < 3:
                continue
            start = 0
            for index in range(1, len(pts)):
                if pts[index][1] < pts[index - 1][1] - 1e-6:
                    start = index
            pts = pts[start:]
            if len(pts) < 3:
                continue
            hours = (pts[-1][0] - pts[0][0]) / 3600_000
            if hours < 0.15:
                continue
            rate = (pts[-1][1] - pts[0][1]) / hours
            if rate <= 1e-9:
                continue
            out[key] = {"burnRatePerHour": round(rate, 4)}
            remaining = pts[-1][2]
            if remaining is None:
                latest = next((w for ts, payload in reversed(series)
                               for w in payload.get("windows", []) if w.get("key") == key), None)
                if latest and latest.get("unit") == "%":
                    remaining = 100.0 - (latest.get("percent") or 0.0)
            if remaining and remaining > 0:
                eta_ms = now + remaining / rate * 3600_000
                out[key]["etaExhaustAt"] = int(eta_ms)
        return out

    def _daily_spend_map(self, iid):
        """今日消耗（各余额标签一次查出），避免每个余额一次查询。"""
        rows = self.store.query(
            "SELECT label, first_amount FROM balance_daily WHERE instance_id=? AND date=?",
            (iid, dt.date.today().isoformat()))
        current = {}
        with self.lock:
            state = self.states.get(iid) or {}
        for balance in state.get("balances", []) or []:
            if balance.get("amount") is not None:
                current[balance.get("label") or "余额"] = balance["amount"]
        out = {}
        for row in rows:
            first = row["first_amount"]
            now_amt = current.get(row["label"])
            if first is not None and now_amt is not None and first - now_amt > 0:
                out[row["label"]] = round(first - now_amt, 2)
        return out

    def _spend_entries(self, iid, days):
        with self.lock:
            cached = self._spend_cache.get(iid)
        now = now_ms()
        if cached and now - cached[0] < self.HEARTBEAT_CACHE_MS:
            return cached[1]
        entries = balance_spend(self.store, iid, days)
        with self.lock:
            self._spend_cache[iid] = (now, entries)
        return entries

    def _balance_hourly(self, iid, hours=48):
        """按小时看余额下降：返回最近 N 小时内的消耗与"活跃小时"均值。

        余额类 API 的快照每轮询一次（约 5 分钟），逐小时取最后一条余额即可还原
        每小时消耗；空闲小时消耗为 0，不参与"活跃时速率"的平均，避免被摊薄。
        """
        with self.lock:
            cached = self._hourly_cache.get(iid)
        now = now_ms()
        if cached and now - cached[0] < 60_000:
            return cached[1]
        since = now - hours * 3600_000
        rows = self.store.query(
            "SELECT ts, payload FROM snapshots WHERE instance_id=? AND ts>=? ORDER BY ts",
            (iid, since))
        hourly = {}
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            total = sum(float(b["amount"]) for b in (payload.get("balances") or [])
                        if isinstance(b.get("amount"), (int, float)))
            bucket = int(row["ts"]) // 3600_000
            hourly[bucket] = total     # 同一小时后者覆盖前者
        buckets = sorted(hourly.items())
        deltas = []
        for index in range(1, len(buckets)):
            drop = buckets[index - 1][1] - buckets[index][1]
            if drop > 0:
                deltas.append(round(drop, 2))
        last24_ms = now - 24 * 3600_000
        last24 = 0.0
        for index in range(1, len(buckets)):
            if buckets[index][0] * 3600_000 >= last24_ms and buckets[index - 1][1] - buckets[index][1] > 0:
                last24 += buckets[index - 1][1] - buckets[index][1]
        result = {
            "spent": round(sum(deltas), 2),
            "activeHours": len(deltas),
            "perActiveHour": round(sum(deltas) / len(deltas), 2) if deltas else 0.0,
            "last24h": round(last24, 2),
            "windowHours": hours,
        }
        with self.lock:
            self._hourly_cache[iid] = (now, result)
        return result

    def _burn_estimate(self, iid, inst, state, quota):
        """余额消耗速度（日均）与可撑天数估算。

        数据源优先级：近 7 日余额快照差值（余额类 API）→ 当月官方账单日均（火山按量）。
        quota 与现金 1:1，火山 API 的剩余按两者合计。
        """
        itype = inst["type"]
        if itype not in BALANCE_TYPES:
            return None
        balances = [b for b in (state.get("balances") or [])
                    if isinstance(b.get("amount"), (int, float))]
        total = sum(float(b["amount"]) for b in balances)
        currency = (balances[0].get("currency") if balances else "CNY") or "CNY"
        if itype == "volc_api" and quota and isinstance(quota.get("amount"), (int, float)):
            total += float(quota["amount"])
            currency = quota.get("currency") or currency
        hourly = self._balance_hourly(iid)
        spends = [e for e in self._spend_entries(iid, 7) if e.get("kind") == "spend"]
        avg = None
        basis = ""
        if spends:
            avg = sum(float(e.get("usage") or 0) for e in spends) / len(spends)
            basis = f"近 7 日余额变化（{len(spends)} 天有消耗）"
        elif itype == "volc_api":
            bills = state.get("bills") or []
            bill = next((b for b in bills if b.get("estimated")), None) or (bills[0] if bills else None)
            if bill and float(bill.get("amount") or 0) > 0:
                avg = float(bill["amount"]) / max(1, dt.date.today().day)
                basis = "本月按量计费账单日均"
        if avg is None:
            if itype == "deepseek":
                return {"perDay": 0, "daysLeft": None, "remaining": round(total, 2),
                        "currency": currency, "basis": "近 7 日余额无变化", "samples": 0}
            return None
        if avg <= 0.005:
            # 余额没变化：明确告诉用户"近期无消耗"，比不显示更可解释
            return {"perDay": 0, "daysLeft": None, "remaining": round(total, 2),
                    "currency": currency, "basis": "近 7 日余额无变化", "samples": 0,
                    "perActiveHour": hourly.get("perActiveHour") or None,
                    "activeHours": hourly.get("activeHours"),
                    "last24h": hourly.get("last24h"), "windowHours": hourly.get("windowHours"),
                    "last24hSource": hourly.get("last24hSource")}
        if itype == "volc_api":
            ex = state.get("extras") or {}
            window = ex.get("billSpend24h") or {}
            amount = window.get("amount")
            # 首选：官方按量计费账单的滚动 24h 实付金额（5 分钟明细段，见 sources/volc.py）
            if isinstance(amount, (int, float)):
                hourly["last24h"] = round(float(amount), 2)
                hourly["last24hSource"] = "official_bill"
                if window.get("hours"):
                    hourly["perActiveHour"] = round(float(amount) / float(window["hours"]), 2)
                    hourly["activeHours"] = int(window["hours"])
                hourly["basis"] = window.get("basis") or "官方按量计费账单明细（近 24 小时）"
            else:
                hourly["last24hSource"] = "estimate"
            sess = ex.get("sessionActiveHours") or {}
            monthly_tokens = ex.get("monthlyUsageTokens")
            month_bill = next((b for b in (state.get("bills") or [])
                               if b.get("estimated")), None)
            # 兜底：账单窗口拿不到时，用"本月按量账单 / 本月 tokens"折算单价，
            # 再把近 24h 会话 tokens 折成金额（口径是估算，界面会标注"估算"）。
            if (hourly.get("last24hSource") != "official_bill"
                    and monthly_tokens and month_bill and float(month_bill.get("amount") or 0) > 0):
                unit = float(month_bill["amount"]) / float(monthly_tokens)
                hourly["unitCostPerMillion"] = round(unit * 1_000_000, 2)
                if sess.get("tokens24"):
                    hourly["last24h"] = round(float(sess["tokens24"]) * unit, 2)
                if sess.get("hours24"):
                    hourly["perActiveHour"] = round(
                        (float(sess.get("tokens24") or 0) * unit) / float(sess["hours24"]), 2)
                    hourly["activeHours"] = int(sess["hours24"])
                hourly["basis"] = "估算：本月按量账单 ÷ 本月 tokens × 近 24h 会话用量"
        if itype == "volc_api" and hourly.get("last24hSource") == "official_bill":
            # 日均用"官方滚动 24h 实付"而不是本月账单除以天数：后者会被月初的低用量严重摊薄
            avg = float(hourly.get("last24h") or 0)
        days_left = int(total / avg) if avg > 0 else None
        return {"perDay": round(avg, 2), "daysLeft": days_left,
                "remaining": round(total, 2), "currency": currency,
                "basis": hourly.get("basis") or basis, "samples": len(spends) or 1,
                "perActiveHour": hourly.get("perActiveHour") or None,
                "activeHours": hourly.get("activeHours"),
                "last24h": hourly.get("last24h"),
                "last24hSource": hourly.get("last24hSource"),
                "windowHours": hourly.get("windowHours")}

    def _heartbeat_summary(self, iid):
        """24 小时成功率与平均延迟——卡片健康行只消费这两个数。

        早期版本还附带 recent（最近 3 条心跳）。前端早已改为只读聚合值，
        那份明细既没人消费，又要每实例多打一条 SQL、还把无用数据塞进每个
        客户端的 /api/status 响应，故删除。
        """
        with self.lock:
            cached = self._hb_cache.get(iid)
        now = now_ms()
        if cached and now - cached[0] < self.HEARTBEAT_CACHE_MS:
            return cached[1]
        stats = self.store.query(
            """SELECT AVG(latency_ms) avg_lat,
                      SUM(CASE WHEN ok=1 THEN 1 ELSE 0 END)*100.0/COUNT(*) success
               FROM heartbeats WHERE instance_id=? AND ts>=?""",
            (iid, now - 86_400_000))
        summary = {
            "success24h": round(stats[0]["success"], 1)
            if stats and stats[0]["success"] is not None else None,
            "avgLatencyMs": int(stats[0]["avg_lat"])
            if stats and stats[0]["avg_lat"] is not None else None,
        }
        with self.lock:
            self._hb_cache[iid] = (now, summary)
        return summary


def health_of(entry, warn_pct=80, crit_pct=95):
    """单一健康度判定：卡片状态点、顶部摘要、告警统计都消费同一个结果。

    阈值来自配置（alerts.warn_pct / crit_pct），与告警引擎同源，避免界面上三套判定。
    """
    if not entry.get("configured"):
        return {"level": "idle", "label": "待配置"}
    state = entry.get("state")
    if not state:
        return {"level": "idle", "label": "等待首次更新"}
    if not state.get("ok"):
        status = state.get("status")
        if status == "unconfigured":
            return {"level": "idle", "label": "未配置"}
        if status == "unsubscribed":
            return {"level": "idle", "label": "无订阅"}
        return {"level": "err", "label": "获取失败"}
    if str(state.get("status")) in ("stale", "partial", "rate_limited"):
        return {"level": "warn", "label": "部分可用"}
    if (state.get("extras") or {}).get("snapshotStale"):
        return {"level": "warn", "label": "快照陈旧"}
    max_pct = 0.0
    for window in percent_pool(state.get("windows")):
        if window.get("alertable") is False:
            continue
        max_pct = max(max_pct, float(window.get("percent") or 0))
    if max_pct >= float(crit_pct):
        return {"level": "crit", "label": "接近上限"}
    if max_pct >= float(warn_pct):
        return {"level": "warn", "label": "额度紧张"}
    return {"level": "ok", "label": "正常"}
