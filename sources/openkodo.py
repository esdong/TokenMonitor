"""OpenKodo Plan 订阅用量（5 小时 / 7 天 / 月度份额）。

数据源：OpenKodo 官方为配额插件提供的只读接口
    GET https://api.openkodo.ai/api/plugin/usage
    Authorization: Bearer ok_live_...
文档见 https://openkodo.ai/docs/api 「Subscription usage (for quota plugins)」：
- window_5h_used_pct / window_7d_used_pct / plan_used_pct 均为 0–100 的官方百分比；
- resets_5h_at / resets_7d_at 是 5 小时 / 7 天窗口的重置时间（ISO 8601）；
- period_end 是本计费周期结束/续费日（ISO 8601）：年付时是年度到期续费日，
  不是月度额度重置时间。插件接口没有单独给月度重置，但控制台用量页的月窗口
  resets_at 是「每月同日同时刻」（UTC）的下一个月度周年，所以这里优先用显式的
  月度重置字段，缺省时按 period_end 的 UTC 月度周年推导下一次重置；
  period_end 本身仍保留在 extras.periodEnd（年度到期续费日）；
- 该接口只读、不消耗额度，响应与主站控制台 Usage 页同源。
- 64 次/分钟限流且服务端缓存 10 秒，本卡刷新档位（2/5/10 分钟）远低于限流。

凭据：优先读实例 credentials.api_key；为空时回退环境变量（默认
OPENKODO_API_KEY，可用 options.key_env / 旧 options.api_key_env 改名；
第二张卡 OpenKodo Go 2 配 OPENKODO_API_KEY_2，两把独立账户互不影响）。
密钥只随请求头发送，不写入适配器输出、日志或错误文案。

「上次调用」：OpenKodo 当前由 LiteLLM 网关的 plan 域部署转发
（api_base = https://api.openkodo.ai/v1），按 Gateway SpendLogs 的 api_base
归因；同时兼容客户端直连（按各客户端配置里的 host 反查）。
"""
import calendar
import datetime as dt
import os
import re
import urllib.error

from . import (BaseAdapter, Result, attach_activity, client_activity_for_host,
               credential_secret, epoch_ms, fmt_error, gateway_key_activity, http_json,
               is_primary_key_env, make_percent_window, now_ms, num,
               subscription_key_activity)

URL = "https://api.openkodo.ai/api/plugin/usage"
OPENKODO_HOSTS = ("api.openkodo.ai",)
DEFAULT_ENV = "OPENKODO_API_KEY"
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# (字段名, 窗口 key, 窗口文案, 重置时间字段)；monthly 的重置时间另行解析
# （显式月度重置字段优先，否则按 period_end 的 UTC 月度周年推导）。
WINDOW_FIELDS = (
    ("plan_used_pct", "monthly", "每月", None),
    ("window_7d_used_pct", "weekly", "7天", "resets_7d_at"),
    ("window_5h_used_pct", "five_hour", "5小时", "resets_5h_at"),
)
# 插件接口目前未返回月度重置字段；若上游将来提供，这些名字会被优先采用。
MONTHLY_RESET_FIELDS = ("resets_month_at", "resets_monthly_at", "resets_month")


def next_monthly_reset(period_end_ms, now=None):
    """从 period_end（UTC 续费日）推导「下一个」月度同日同时刻（UTC）的毫秒时间。

    控制台用量页的月窗口 resets_at（实测 2027-01-27T13:31:32Z）正是
    period_end（2027-12-27T13:31:32Z）的月度周年；因此取当前时刻之后最近的
    同月日同时刻。日期在当月不存在时夹到月末（如 1/31 → 2/28）。已给定
    now 时不回退，找不到（异常输入）返回 None。
    """
    if not period_end_ms:
        return None
    anchor = dt.datetime.fromtimestamp(period_end_ms / 1000, tz=dt.timezone.utc)
    if now is None:
        now = now_ms()
    ref = dt.datetime.fromtimestamp(now / 1000, tz=dt.timezone.utc)
    year, month = ref.year, ref.month
    for _ in range(240):
        last_day = calendar.monthrange(year, month)[1]
        candidate = anchor.replace(year=year, month=month,
                                   day=min(anchor.day, last_day))
        candidate_ms = int(candidate.timestamp() * 1000)
        if candidate_ms > now:
            return candidate_ms
        month += 1
        if month > 12:
            year += 1
            month = 1
    return None


def _fmt_dt(ms):
    if not ms:
        return ""
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def env_name_from_instance(instance):
    """实例配置的环境变量名（options.key_env 兼容旧 api_key_env；非法名返回空串）。"""
    options = (instance or {}).get("options") or {}
    env_name = (str(options.get("key_env") or "").strip()
                or str(options.get("api_key_env") or "").strip() or DEFAULT_ENV)
    return env_name if _ENV_NAME_RE.match(env_name) else ""


def api_key_from_instance(instance):
    """从实例凭据或环境变量取 API Key（只读，不打印）。返回空串表示未配置。

    环境变量名兼容 options.key_env（多 Key 约定）与旧 options.api_key_env。
    """
    creds = (instance or {}).get("credentials") or {}
    key = str(creds.get("api_key") or "").strip()
    if key:
        return key
    env_name = env_name_from_instance(instance)
    if not env_name:
        return ""
    return str(os.environ.get(env_name) or "").strip()


def activity_for(instance=None, api_key=None):
    """最近一次真实调用的时间与归因来源。

    当前 OpenKodo 请求经 LiteLLM 网关转发，按 api_base + 实例 key_env 部署标签
    归因最硬；有 API Key 时按 Key 值精确反查客户端配置，避免另一把 Key 的调用
    混入；只有无 Key 的默认实例才退回 host 级客户端日志。网关标签缺失时
    fail-closed（不返回全量活动）。
    """
    found = []
    try:
        gateway = gateway_key_activity("openkodo", instance)
        if gateway:
            found.append((gateway, "LiteLLM Gateway SpendLogs（OpenKodo 实际部署）"))
    except Exception:  # noqa: BLE001 网关不可用不影响额度查询
        pass
    try:
        key = (str(api_key or "").strip() or credential_secret(instance)
               or (api_key_from_instance(instance) if instance is not None else ""))
        if key:
            found.extend(subscription_key_activity(
                key, host_patterns=OPENKODO_HOSTS))
        elif is_primary_key_env(instance):
            found.extend(client_activity_for_host(OPENKODO_HOSTS))
    except Exception:  # noqa: BLE001 客户端日志不可读不影响额度查询
        pass
    if not found:
        return {}
    activity, _newest = max(found, key=lambda item: item[0])
    labels = []
    for _at, label in sorted(found, key=lambda item: -item[0]):
        if label not in labels:
            labels.append(label)
    extras = {}
    attach_activity(extras, activity, " / ".join(labels))
    return extras


def _error_result(exc):
    """HTTP 错误分类：401/402/403 是账号状态（Key 失效/无有效订阅），其余是故障。"""
    detail = ""
    code = None
    if isinstance(exc, urllib.error.HTTPError):
        code = exc.code
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001 异常流只能读一次，读不到就降级
            pass
        if code == 401:
            return ("OpenKodo API Key 无效或已失效；请在 Console → API keys 重新创建",
                    "unsubscribed")
        if code == 402:
            return ("OpenKodo 当前账号没有有效套餐订阅或钱包余额"
                    "（402 subscription_required）；购买或续订后会自动恢复", "unsubscribed")
        if code == 403:
            return ("OpenKodo 拒绝访问（HTTP 403）；请确认 Key 所属账号的订阅状态",
                    "unsubscribed")
    return (fmt_error(exc, limit=300, detail=detail), "error")


class OpenkodoPlanAdapter(BaseAdapter):
    type_id = "openkodo_plan"

    def fetch(self, instance):
        result = self._fetch(instance)
        # 账号状态（Key 失效/无订阅/未配置）也要带「上次调用」：查不到额度不代表没被调用。
        result.extras.update(activity_for(instance))
        return result

    def _fetch(self, instance):
        start = now_ms()
        api_key = api_key_from_instance(instance)
        if not api_key:
            env_name = env_name_from_instance(instance) or DEFAULT_ENV
            notice = ("未配置 OpenKodo API Key；在设置页填写，或在服务进程环境设置 "
                      f"{env_name}（Console → API keys 创建）")
            return Result(ok=False, error="未配置 OpenKodo API Key", status="unconfigured",
                          windows=[], raw=None, raw_text="",
                          extras={"apiNotice": notice},
                          fetched_at=start, latency_ms=0,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "未配置 OpenKodo API Key"})
        try:
            data, raw = http_json("GET", URL, headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": "TokenMonitor/1.0",
            })
        except Exception as exc:  # noqa: BLE001 适配器统一转成状态/错误文案
            message, status = _error_result(exc)
            return Result(ok=False, error=message, status=status, windows=[], raw=None,
                          raw_text=str(exc)[:300],
                          extras={"apiNotice": message},
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": message})
        latency = now_ms() - start
        if not isinstance(data, dict):
            return Result(ok=False, status="error", error="OpenKodo 用量接口返回非 JSON 对象",
                          raw_text=raw, fetched_at=start, latency_ms=latency,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "OpenKodo /api/plugin/usage 非对象响应"})
        windows = []
        period_end_ms = epoch_ms(data.get("period_end"))
        for field, key, label, reset_field in WINDOW_FIELDS:
            percent = num(data.get(field))
            if percent is None:
                continue
            reset_source = None
            if key == "monthly":
                reset_at = None
                for candidate in MONTHLY_RESET_FIELDS:
                    explicit = epoch_ms(data.get(candidate))
                    if explicit:
                        reset_at, reset_source = explicit, "official"
                        break
                if reset_at is None and period_end_ms:
                    reset_at = next_monthly_reset(period_end_ms, now=now_ms())
                    if reset_at is not None:
                        reset_source = "derived_from_period_end"
            else:
                reset_at = epoch_ms(data.get(reset_field))
            window = make_percent_window(key, label, percent, reset_at=reset_at)
            window["quotaSemantics"] = (
                "OpenKodo 官方订阅份额百分比（5小时/7天窗口按月额度比例折算，"
                "月度窗口为当月额度用量；来自 /api/plugin/usage）")
            if key == "monthly" and reset_at is not None:
                # 每月窗口是"当月额度"（周期重置后从 0 重新累计），不是累计到
                # 年度到期；重置时间优先用显式字段，否则按 period_end 的下一个月度
                # 周年推导（与官网用量页一致）。年度到期续费日另行保留在 extras。
                window["resetLabel"] = "重置"
                if reset_source == "official":
                    window["resetSource"] = "official"
                    basis = "来自官方月度重置字段"
                elif reset_source == "derived_from_period_end":
                    window["resetSource"] = reset_source
                    basis = ("插件接口未单列月度重置，按官方 period_end 的每月同日"
                             "同时刻推算，与官网用量页一致")
                else:
                    basis = "官方未返回计费周期，暂无法推算下一次月度重置"
                annual = (f"；年度套餐到期续费日 {_fmt_dt(period_end_ms)} 另行保留"
                          if period_end_ms else "")
                window["resetTitle"] = (
                    f"月度额度重置日（重置当月额度用量，不是累计到年度到期；{basis}"
                    f"{annual}）")
            windows.append(window)
        windows.sort(key=lambda w: (w.get("resetAt") is None, w.get("resetAt") or 0))
        if not windows:
            return Result(
                ok=False, status="error",
                error="OpenKodo 用量接口返回结构与预期不符（缺少 window_5h_used_pct / "
                      "window_7d_used_pct / plan_used_pct）",
                raw=data, raw_text=raw, fetched_at=start, latency_ms=latency,
                quality={"level": "unavailable", "confidence": "none",
                         "basis": "OpenKodo /api/plugin/usage 返回结构变化"})
        plan = str(data.get("plan") or "").strip()
        plan_code = str(data.get("plan_code") or "").strip()
        extras = {
            "quotaSemantics": ("订阅配额百分比来自 OpenKodo 官方 /api/plugin/usage；"
                               "5 小时/7 天是月度额度的固定份额窗口；"
                               "「每月」是当月额度用量（周期重置后从头累计），"
                               "重置时间为下一个月度同日同时刻；"
                               "period_end 是计费周期结束/年度续费日，"
                               "年度到期信息保留在 periodEnd"),
            "apiVersion": data.get("api_version"),
        }
        if period_end_ms:
            extras["periodEnd"] = period_end_ms
            extras["periodEndIso"] = str(data.get("period_end") or "")
        monthly = next((w for w in windows if w.get("key") == "monthly"), None)
        if monthly and monthly.get("resetAt"):
            extras["monthlyReset"] = {
                "resetAt": monthly["resetAt"],
                "source": monthly.get("resetSource") or "unknown",
                "resetLabel": "重置",
                "semantics": "当月额度周期重置（下一个月度同日同时刻）",
            }
        if plan:
            extras["plan"] = plan
        if plan_code:
            extras["planSpec"] = plan_code
        # 模型 5 小时请求窗口只作诊断信息，不占卡片窗口（卡片只展示官方三个百分比）
        if isinstance(data.get("model_window"), dict):
            extras["modelWindow"] = data["model_window"]
        return Result(ok=True, windows=windows, extras=extras,
                      raw=data, raw_text=raw, fetched_at=start, latency_ms=latency,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": "OpenKodo 官方 /api/plugin/usage"})
