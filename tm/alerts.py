"""预警引擎：稳定的告警身份、统一锁、持久化去重、异步推送。

调度线程只做判定与入队；Bark/Webhook 的实际网络请求在独立线程里串行执行，
一个 8 秒超时的推送不会再拖住整轮轮询。
"""
import json
import os
import queue
import sys
import threading
import urllib.parse

from sources import http_raw, now_ms, percent_pool
from tm.quota import load_quota

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_PATH = os.path.join(BASE_DIR, "data", "alert_state.json")
MAX_EVENTS = 50
NOTIFIED_TTL_MS = 24 * 3600_000


def alert_id(iid, key, level):
    return f"{iid}:{key}:{level}"


class AlertEngine:
    def __init__(self, cfg, store=None, state_path=STATE_PATH):
        self.cfg = cfg
        self.store = store
        self.state_path = state_path
        self.lock = threading.RLock()
        self.levels = {}          # (iid, key) -> level
        self.active = []          # 触发中的告警（按实例+key 唯一）
        self.events = []          # 最近变化事件
        self.notified = {}        # "iid:key:level" -> ts
        self._queue = queue.Queue(maxsize=64)
        self._stop = threading.Event()
        self._load()
        self._worker = threading.Thread(target=self._send_loop, name="alert-push", daemon=True)
        self._worker.start()

    # ---- 持久化 ---------------------------------------------------------
    def _load(self):
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        self.levels = {tuple(item.split("|", 1)): str(level)
                       for item, level in (data.get("levels") or {}).items() if "|" in item}
        self.active = [a for a in (data.get("active") or []) if isinstance(a, dict)]
        now = now_ms()
        self.notified = {k: int(v) for k, v in (data.get("notified") or {}).items()
                         if isinstance(v, (int, float)) and now - v < NOTIFIED_TTL_MS}

    def _save(self):
        data = {
            "levels": {f"{iid}|{key}": level for (iid, key), level in self.levels.items()},
            "active": self.active[-20:],
            "notified": {k: v for k, v in list(self.notified.items())[-200:]},
            "updated": now_ms(),
        }
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    # ---- 判定 -----------------------------------------------------------
    def evaluate(self, inst, payload):
        cfg = self.cfg.get("alerts", {})
        windows = payload.get("windows") or []
        balances = payload.get("balances") or []
        iid, name = inst["id"], inst["name"]
        extras = payload.get("extras") or {}
        # 告警整体关闭 / 数据已过期：既不判定也不裁剪。
        # 否则即便告警被关掉，payload 少一个 key 也会照样产出"已恢复"事件。
        if (not cfg.get("enabled", True) or payload.get("status") == "stale"
                or extras.get("snapshotStale")):
            return
        warn = float(cfg.get("warn_pct", 80))
        crit = float(cfg.get("crit_pct", 95))
        # 余额告警线：0 = 关闭余额告警（设置面板 min=0，前端提交时也会把空值归 0）。
        # 不能写成 `or 1e18`——那会把 0 当成"未设置"，让所有余额一律判 crit。
        try:
            bal_below = float(cfg.get("balance_below", 10))
        except (TypeError, ValueError):
            bal_below = 10.0
        bal_enabled = bal_below > 0
        present = {f"window:{w.get('key')}" for w in windows if w.get("key")}
        if bal_enabled:
            present |= {f"balance:{b.get('label')}" for b in balances if b.get("label")}
        if windows or balances:
            self._prune(iid, name, present)
        fired = []
        # 已耗尽的套餐包不参与百分比告警（口径与卡片/健康度一致，见 percent_pool）
        for win in percent_pool(windows):
            pct = win.get("percent")
            if pct is None or win.get("alertable") is False:
                continue
            level = "crit" if pct >= crit else ("warn" if pct >= warn else None)
            fired += self._edge(iid, name, f"window:{win['key']}", level,
                                f"{name} · {win['label']} 已用 {pct:.1f}%", win.get("resetAt"))
        quota = load_quota() if inst.get("type") == "volc_api" else None
        for bal in (balances if bal_enabled else []):
            amt = bal.get("amount")
            if amt is None:
                continue
            label = bal.get("label") or "余额"
            combined = bool(quota and quota.get("amount") is not None)
            if combined:
                # 火山按量账户先扣 quota 再扣现金，告警按两者合计判定
                amt = amt + float(quota["amount"])
            level = "crit" if amt < bal_below * 0.5 else ("warn" if amt < bal_below else None)
            message = f"{name} · {label} 仅剩 {amt:.2f} {bal.get('currency') or ''}"
            if combined:
                message = (f"{name} · {label} 可用合计 {amt:.2f} {bal.get('currency') or ''}"
                           f"（含 quota {float(quota['amount']):.2f}）")
            fired += self._edge(iid, name, f"balance:{label}", level, message)
        if fired:
            self._enqueue(fired)

    def _prune(self, iid, name, present_keys):
        with self.lock:
            kept, dropped = [], []
            for alert in self.active:
                if alert.get("instanceId") != iid or alert.get("key") in present_keys:
                    kept.append(alert)
                else:
                    dropped.append(alert)
            if not dropped:
                return
            self.active = kept
            for alert in dropped:
                self.levels.pop((iid, alert.get("key")), None)
                self.notified.pop(alert.get("id"), None)
                self.events.append({"instanceId": iid, "instanceName": name,
                                    "key": alert.get("key"), "level": alert.get("level"),
                                    "message": f"{name} · {alert.get('key')} 已恢复",
                                    "ts": now_ms(), "event": "clear", "id": alert.get("id")})
            self.events = self.events[-MAX_EVENTS:]
            self._save()

    def _edge(self, iid, name, key, level, message, reset_at=None):
        fired = []
        changed = False
        state_key = (iid, key)
        with self.lock:
            cur = self.levels.get(state_key)
            if level:
                if cur != level:
                    changed = True
                    self.levels[state_key] = level
                    alert = {"id": alert_id(iid, key, level), "instanceId": iid,
                             "instanceName": name, "key": key, "level": level,
                             "message": message, "ts": now_ms(), "resetAt": reset_at}
                    self.active = [a for a in self.active
                                   if not (a["instanceId"] == iid and a.get("key") == key)]
                    self.active.append(alert)
                    self.events.append({**alert, "event": "fire"})
                    self.events = self.events[-MAX_EVENTS:]
                    fired.append(alert)
            elif cur:
                changed = True
                self.levels.pop(state_key, None)
                removed = [a for a in self.active
                           if a["instanceId"] == iid and a.get("key") == key]
                self.active = [a for a in self.active
                               if not (a["instanceId"] == iid and a.get("key") == key)]
                self.events.append({"instanceId": iid, "instanceName": name, "key": key,
                                    "message": f"{name} · {key} 已恢复", "ts": now_ms(),
                                    "event": "clear"})
                self.events = self.events[-MAX_EVENTS:]
                for a in removed:
                    self.notified.pop(a.get("id"), None)
            # 只有状态真的变了才落盘：告警每轮都会对所有窗口/余额各判一次，
            # 无条件写盘会把 data/alert_state.json 写成一堆无意义的 IO。
            if changed:
                self._save()
        return fired

    def forget(self, iid):
        """实例被删除/停用：清掉它的告警，避免僵尸条目。"""
        with self.lock:
            before = len(self.active) + len(self.levels)
            self.active = [a for a in self.active if a.get("instanceId") != iid]
            for key in [k for k in self.levels if k[0] == iid]:
                self.levels.pop(key, None)
            # 连同去重表一起清：实例删掉又用同一 id 重建时，旧的去重记录
            # 会把新告警静默压掉 24 小时。
            for key in [k for k in self.notified if k.startswith(f"{iid}:")]:
                self.notified.pop(key, None)
            if len(self.active) + len(self.levels) != before:
                self._save()

    # ---- 推送 -----------------------------------------------------------
    def _enqueue(self, alerts):
        cfg = self.cfg.get("alerts", {})
        if not (cfg.get("bark_url") or cfg.get("webhook_url")):
            return
        with self.lock:
            pending = []
            now = now_ms()
            for alert in alerts:
                if now - self.notified.get(alert["id"], 0) < NOTIFIED_TTL_MS:
                    continue
                self.notified[alert["id"]] = now
                pending.append(alert)
            if pending:
                self._save()
        for alert in pending:
            try:
                self._queue.put_nowait(alert)
            except queue.Full:
                pass

    def _send_loop(self):
        while not self._stop.is_set():
            try:
                alert = self._queue.get(timeout=1.0)
            except queue.Empty:
                continue
            try:
                self._send(alert)
            except Exception as exc:  # noqa: BLE001 - 推送失败不影响监控
                print(f"[alert-push] {exc}", file=sys.stderr)

    def _send(self, alert):
        cfg = self.cfg.get("alerts", {})
        title = "额度预警" if alert["level"] == "warn" else "额度接近上限"
        body = alert["message"]
        bark = (cfg.get("bark_url") or "").strip().rstrip("/")
        if bark:
            url = f"{bark}/{urllib.parse.quote(title)}/{urllib.parse.quote(body)}"
            http_raw("GET", url, timeout=6)
        hook = (cfg.get("webhook_url") or "").strip()
        if hook:
            http_raw("POST", hook, timeout=6, body={
                "event": "quota_alert", "level": alert["level"],
                "instance": alert["instanceName"], "message": body, "ts": alert["ts"]})

    # ---- 读取 -----------------------------------------------------------
    def active_alert_list(self):
        with self.lock:
            return [dict(a) for a in self.active]

    def event_tail(self, limit=20):
        with self.lock:
            return list(reversed(self.events[-limit:]))

    def stop(self):
        self._stop.set()
