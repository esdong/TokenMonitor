"""OpenCode Go 订阅（5小时/每周/每月官方用量窗口）。"""
import urllib.error

from . import (BaseAdapter, Result, attach_activity, epoch_ms, first_present, fmt_error,
               http_json, litellm_activity, make_percent_window, now_ms, num,
               opencode_session_activity)

URL = "https://opencode.ai/inference/go/v1/usage"
WINDOWS_DEF = (("rolling", "five_hour", "5小时"), ("weekly", "weekly", "7天"),
               ("monthly", "monthly", "每月"))
# opencode 客户端 v2 会话库里的 Go 订阅供应商 ID（与免费池 providerID='opencode'
# 严格区分：免费池走 0 元模型，不能被算作 Go 订阅调用）。
OPENCODE_GO_PROVIDER_ID = "opencode-go"
KEY_ENV_FIELD = "key_env"
DEFAULT_KEY_ENV = "OPENCODE_GO_API_KEY"


def _instance_key_env(instance=None):
    """该卡片对应的网关 Key 环境变量名（显式 key_env > 类型默认）。"""
    options = (instance or {}).get("options") or {}
    explicit = str(options.get("key_env") or "").strip()
    return explicit or DEFAULT_KEY_ENV


def gateway_activity(instance=None):
    """该卡片自己的 LiteLLM Go 部署最近一次调用。

    同一 source=opencode-go 下可能有多把独立订阅 Key（OPENCODE_GO_API_KEY /
    OPENCODE_GO_API_KEY_2），同 host 同路径的 api_base 无法区分账号；网关用
    deployment 的 model_info.key_env 标注归属。只统计该卡片 key_env 对应的部署，
    否则 Go 2 的调用会把额度已满、已封禁的 Go 1 顶成「最近调用」（规则 165）。
    读不到部署标签时宁可不归因，也不把另一把 Key 的调用算到这张卡上。
    """
    key_env = _instance_key_env(instance)
    tags = litellm_activity.deployment_ids_by_tag(KEY_ENV_FIELD)
    ids = tags.get(key_env) or ()
    if not ids:
        return None, None
    at = litellm_activity.last_activity("opencode_go", model_ids=ids)
    if not at:
        return None, None
    return at, f"LiteLLM Gateway SpendLogs（api_base=opencode.ai/inference/go，{key_env} 部署）"


def activity_for(instance=None):
    """最近一次真正消耗这张 Go 卡片额度的调用（网关 + opencode 客户端双路径）。

    Go 订阅没有"调用记录"接口，只能看客户端/网关：
    - 经 LiteLLM 转发的 Go 调用：按该卡片 key_env 的部署过滤 SpendLogs；
    - opencode 客户端直连 Go：会话库 assistant 消息的 providerID=`opencode-go`
      （免费池 providerID=`opencode` + `*-free` 模型，绝不混入）。会话日志
      没有 Key 维度，只能归给默认 Key 的卡片，第二把 Key 不猜。
    两路取最新，来源说明标明命中的是哪一路。
    """
    candidates = []
    gateway, gateway_source = gateway_activity(instance)
    if gateway:
        candidates.append((gateway, gateway_source))
    if _instance_key_env(instance) == DEFAULT_KEY_ENV:
        try:
            session = opencode_session_activity(provider_ids=(OPENCODE_GO_PROVIDER_ID,))
        except Exception:  # noqa: BLE001 会话库不可用不影响额度查询
            session = None
        if session:
            candidates.append((session,
                               "opencode 会话日志（providerID=opencode-go，付费 Go 订阅）"))
    if not candidates:
        return {}
    at, source = max(candidates, key=lambda item: item[0])
    return attach_activity({}, at, source)



def _account_error(exc):
    """在通用错误整形前，补充 Go 订阅账号状态的可操作提示。"""
    if isinstance(exc, urllib.error.HTTPError):
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # noqa: BLE001
            pass
        if exc.code == 401:
            return "Go API Key 无效；请在 Console → Account → Personal API keys 重新创建"
        if exc.code == 403 and "subscription required" in detail.lower():
            return ("该 API Key 所在账号没有 OpenCode Go 订阅（EntitlementError）；"
                    "若已订阅，请确认 Key 属于订阅账号/组织")
        if exc.code == 403:
            return "OpenCode Go 拒绝访问（HTTP 403）；请确认 Key 所属账号的订阅状态"
        return fmt_error(exc, limit=300, detail=detail)
    return fmt_error(exc, limit=300)


def _extract(data, name):
    usage = data.get("usage") if isinstance(data, dict) else None
    node = usage.get(name) if isinstance(usage, dict) else None
    if not isinstance(node, dict):
        return None, None
    percent = num(first_present(node, ["percent", "usagePercent"]))
    reset_at = epoch_ms(first_present(node, ["resetsAt", "resetAt", "resetTime"]))
    return percent, reset_at


class OpencodeGoAdapter(BaseAdapter):
    type_id = "opencode_go"

    def fetch(self, instance):
        result = self._fetch(instance)
        # 未订阅/Key 失效也是账号状态，不代表最近没调用：额度查不到时
        # 「上次调用」仍要显示，否则卡片会误报"没有用过"。
        result.extras.update(activity_for(instance))
        return result

    def _fetch(self, instance):
        start = now_ms()
        api_key = ((instance.get("credentials", {}) or {}).get("api_key") or "").strip()
        if not api_key:
            return Result(ok=False, error="未配置 Go API Key", status="unconfigured",
                          windows=[], raw=None, raw_text="",
                          extras={"apiNotice": "未配置 Go API Key；购买订阅后此处自动显示 5小时/每周/每月 用量"},
                          fetched_at=start, latency_ms=0,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "未配置 Go API Key"})
        try:
            data, raw = http_json("GET", URL, headers={
                "Authorization": f"Bearer {api_key}", "Accept": "application/json",
                "User-Agent": "TokenMonitor/1.0"})
        except Exception as exc:  # noqa: BLE001
            # 401/403 是账号状态（没订阅/Key 失效），不是接口故障：不当作"获取失败"反复重试报红
            message = _account_error(exc)
            signed_out = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)
            return Result(ok=False, error=message,
                          status="unsubscribed" if signed_out else "error", windows=[], raw=None,
                          raw_text=str(exc)[:300],
                          extras={"apiNotice": message},
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "OpenCode Go 订阅接口不可用"})
        windows, rate_limited = [], False
        for name, key, label in WINDOWS_DEF:
            percent, reset_at = _extract(data, name)
            if percent is None:
                continue
            rate_limited = rate_limited or (
                isinstance(data.get("usage", {}), dict)
                and isinstance(data["usage"].get(name), dict)
                and data["usage"][name].get("status") == "rate-limited")
            # clamp=False：Go 接口的百分比可能超过 100，保持原样不夹取
            windows.append(make_percent_window(key, label, percent, reset_at=reset_at,
                                               clamp=False))
        ok = bool(windows)
        return Result(ok=ok, error=None if ok else "Go 订阅接口未返回用量窗口",
                      status="partial" if rate_limited else ("ok" if ok else "error"),
                      windows=windows, extras={"plan": "OpenCode Go"},
                      raw=data, raw_text=raw, fetched_at=start, latency_ms=now_ms() - start,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": "OpenCode 官方 /inference/go/v1/usage"})
