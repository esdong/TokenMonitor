"""智谱 GLM Coding Plan（订阅额度）。

ZCode 免费额度在独立的 `zcode_plan` 来源（sources/zcode_snapshot.py），
两张卡片各展示各的数据域：本适配器只消费 Coding Plan 配额接口。
"""
import urllib.error

from . import (BaseAdapter, Result, attach_activity, ccswitch_last_activity,
               client_activity_for_host, credential_secret, first_present, fmt_error,
               gateway_key_activity, http_json, is_primary_key_env, make_window, now_ms,
               num, subscription_key_activity)

PLAN_HOSTS = {"china": "https://open.bigmodel.cn", "international": "https://api.z.ai"}
# 直连归因边界：只认 GLM Coding Plan 的两个推理端点（OpenAI 兼容 /api/coding/...
# 与 Claude Code 的 /api/anthropic...）；通用按量端点 /api/paas/v4 不属于本卡。
PLAN_ACTIVITY_HOSTS = ("open.bigmodel.cn", "api.z.ai")
PLAN_ACTIVITY_PATHS = ("/api/coding/*", "/api/anthropic*")
# LiteLLM models.yaml 里智谱 Coding Plan 部署的 model_info.source 标签
GATEWAY_SOURCE_TAG = "zhipu-coding-plan"


def _percent(entry):
    value = num(entry.get("percentage"))
    if value is not None:
        return value
    total = num(first_present(entry, ["usage", "limit", "quota"]))
    used = num(first_present(entry, ["currentValue", "used"]))
    if total and used is not None:
        return used / total * 100.0
    remaining = num(entry.get("remaining"))
    if total and remaining is not None:
        return max(0.0, (total - remaining) / total * 100.0)
    return None


def _no_coding_plan(message):
    text = str(message or "").lower()
    return "coding plan" in text and ("不存在" in text or "not" in text or "no " in text)


# ZCode 客户端把 GLM Coding Plan 的调用记在 cc-switch 代理日志里，
# provider_id 是用户配置的 `account:bigmodel-start-plan`（与模型 ID 不同，
# glm-5.3 还同时属于火山 Agent Plan / WorkBuddy，不能按模型名归因）。
#
# 关于"状态未开通、却仍有最近调用"（2026-12-04 用户说明）：ZCode 工具内部会不定期
# 发放**免费额度赠送**，这类活动独立于 GLM Coding Plan 订阅——所以官方配额接口
# 回"当前账号未开通"与代理日志里仍有 `account:bigmodel-start-plan` 调用并不矛盾。
# 本卡保留"未开通 + 上次调用 X 前"的组合是事实陈述，不要把它当成数据错误去改状态。
ZCODE_PROXY_IDS = ("account:bigmodel-start-plan",)


def gateway_activity(instance=None):
    """LiteLLM Gateway 上智谱 Coding Plan 部署的最近一次真实调用（epoch ms）。

    2026-12-22 用户反馈卡片近期活跃却不向前排序：pi / omp 经 `litellm` provider 的
    `plan/glm-5.3` 实际路由到部署 `plan-glm-53-zhipu`（api_base 为
    https://open.bigmodel.cn/api/anthropic/v1/messages），旧 source_of 只认
    `/coding/`，网关这一路完全没被算到，卡片停在 12-13 的旧时间。

    多 Key 兼容：按实例 options.key_env 对应的 deployment model_info.key_env
    过滤；标签缺失时 fail-closed（不回退全量查询，避免把另一把 Key 的调用算进来）。
    """
    return gateway_key_activity("bigmodel_plan", instance)


def direct_activity(instance=None):
    """客户端直连 Coding Plan 端点的最近调用（cc-switch/opencode/pi/Kimi/Codex 等）。

    有 API Key 的实例按 Key 值精确反查各客户端配置；只有没有 Key 的默认实例才
    退回 host+path 级归因，且需要是默认 Key 环境（第二把 Key 不借用无 Key 日志）。
    """
    secret = credential_secret(instance)
    if secret:
        return subscription_key_activity(
            secret, host_patterns=PLAN_ACTIVITY_HOSTS,
            path_patterns=PLAN_ACTIVITY_PATHS)
    if not is_primary_key_env(instance):
        return []
    return client_activity_for_host(
        PLAN_ACTIVITY_HOSTS, path_patterns=PLAN_ACTIVITY_PATHS)


class BigModelPlanAdapter(BaseAdapter):
    type_id = "bigmodel_plan"

    @staticmethod
    def _activity_extras(instance=None):
        """「上次调用」：ZCode 代理日志 + LiteLLM 网关部署 + 客户端直连取最新。

        官方配额接口只回答"有没有额度"，不回答"最近有没有被调用"。
        ZCode 代理 provider_id 属于旧默认账号，只归默认 Key 实例。
        """
        candidates = []
        if is_primary_key_env(instance):
            proxied = ccswitch_last_activity(provider_ids=ZCODE_PROXY_IDS)
            if proxied:
                candidates.append((proxied, "cc-switch 请求日志（ZCode 的 GLM Coding Plan 调用）"))
        try:
            gateway = gateway_activity(instance)
            if gateway:
                candidates.append((gateway, "LiteLLM Gateway SpendLogs（智谱 Coding Plan 实际部署）"))
        except Exception:  # noqa: BLE001 网关不可用不影响配额查询
            pass
        try:
            for at, label in direct_activity(instance):
                candidates.append((at, f"{label}（智谱 Coding Plan 端点直连归因）"))
        except Exception:  # noqa: BLE001 客户端日志不可读不影响配额查询
            pass
        if not candidates:
            return {}
        activity, source = max(candidates, key=lambda item: item[0])
        return attach_activity({}, activity, source)

    def fetch(self, instance):
        result = self._fetch(instance)
        result.extras.update(self._activity_extras(instance))
        return result

    def _fetch(self, instance):
        api_key = ((instance.get("credentials", {}) or {}).get("api_key") or "").strip()
        if not api_key:
            return Result(ok=False, status="unconfigured",
                          error="未填写 bigmodel API Key，无法查询 Coding Plan",
                          extras={"apiNotice": "未配置 bigmodel API Key；在设置页填写后自动查询 Coding Plan 额度"},
                          quality={"level": "unavailable"})
        return self._fetch_coding_plan(instance, api_key)

    def _fetch_coding_plan(self, instance, api_key):
        opts = instance.get("options", {}) or {}
        region = opts.get("region") or "china"
        url = PLAN_HOSTS.get(region, PLAN_HOSTS["china"]) + "/api/monitor/usage/quota/limit"
        start = now_ms()
        try:
            data, raw = http_json("GET", url, headers={
                "Authorization": f"Bearer {api_key}", "Accept": "application/json"})
        except Exception as exc:  # noqa: BLE001
            # 401/403 = Key 失效，是账号状态而不是接口故障（对齐 opencode_go 的写法）
            signed_out = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)
            message = fmt_error(exc)
            return Result(ok=False, status="unsubscribed" if signed_out else "error",
                          error=message, fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": message})
        latency = now_ms() - start
        message = data.get("msg") if isinstance(data, dict) else str(data)
        payload = data.get("data") if isinstance(data, dict) else None
        failed = isinstance(data, dict) and (
            data.get("success") is False
            or (data.get("code") not in (200, None, 0) and not payload))
        if failed:
            if _no_coding_plan(message):
                return Result(ok=False, status="unsubscribed", raw=data, raw_text=raw,
                              error="当前账号未开通 GLM Coding Plan（套餐额度请订阅后查询）",
                              fetched_at=start, latency_ms=latency,
                              quality={"level": "official_api_exact", "confidence": "high",
                                       "basis": "BigModel 明确返回无 Coding Plan"})
            return Result(error=f"套餐查询失败: {message}", raw=data, raw_text=raw,
                          fetched_at=start, latency_ms=latency)
        if not isinstance(payload, dict):
            payload = {}
        raw_limits = payload.get("limits")
        if not isinstance(raw_limits, list):
            # 接口结构漂移（官方改了字段名）：这是故障，不是"账号没订阅"。
            # 落成 error 才会继续重试并报红；落成 unsubscribed 会永久掩盖真实问题。
            return Result(ok=False, status="error", raw=data, raw_text=raw,
                          error=f"套餐接口返回结构与预期不符（缺少 limits 字段）：{message}",
                          fetched_at=start, latency_ms=latency,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "BigModel 套餐接口返回结构变化"})
        limits = raw_limits
        token_windows, time_windows, credit_windows = [], [], []
        for entry in limits:
            if not isinstance(entry, dict):
                continue
            entry_type = entry.get("type") or "TOKENS_LIMIT"
            if entry_type == "TOKENS_LIMIT":
                token_windows.append(entry)
            elif entry_type == "TIME_LIMIT":
                time_windows.append(entry)
            elif entry_type == "CREDIT_LIMIT":
                credit_windows.append(entry)

        windows = []
        token_windows.sort(key=lambda entry: entry.get("nextResetTime") or 0)
        for index, entry in enumerate(token_windows):
            unit_labels = {3: "5小时", 6: "7天"}
            label = unit_labels.get(entry.get("unit"), ["5小时", "7天", "每月", "额外窗口"][min(index, 3)])
            windows.append(make_window(
                f"coding_tokens_{index}", f"订阅 {label}",
                used=first_present(entry, ["currentValue", "used"]),
                limit=first_present(entry, ["usage", "limit", "quota"]), unit="credits",
                percent=_percent(entry), remaining=num(entry.get("remaining")),
                reset_at=entry.get("nextResetTime") or entry.get("next_reset_time"),
            ))
        for index, entry in enumerate(time_windows):
            windows.append(make_window(
                f"coding_time_{index}", "MCP 调用（每月）" if len(time_windows) == 1 else f"MCP 调用 #{index + 1}",
                used=first_present(entry, ["currentValue", "used"]),
                limit=first_present(entry, ["usage", "limit", "quota"]), unit="次",
                percent=_percent(entry), remaining=num(entry.get("remaining")),
                reset_at=entry.get("nextResetTime") or entry.get("next_reset_time"),
            ))
        for index, entry in enumerate(credit_windows):
            # CREDIT_LIMIT 的 unit 与 token 窗口同义：3=5小时、6=7天。
            # 卡片条形图要像 Kimi 一样用周期名做左侧标识，不能两个窗口都写
            # 同一句「Coding Plan 积分」（否则固定 4em 标签列必然截断）。
            credit_labels = {3: "5小时", 6: "7天"}
            label = credit_labels.get(
                entry.get("unit"), ["5小时", "7天", "每月", "额外窗口"][min(index, 3)])
            windows.append(make_window(
                f"coding_credit_{index}", label,
                used=first_present(entry, ["currentValue", "used"]),
                limit=first_present(entry, ["usage", "limit", "quota"]), unit="积分",
                percent=_percent(entry), remaining=num(entry.get("remaining")),
                reset_at=entry.get("nextResetTime") or entry.get("next_reset_time"),
            ))
        extras = {}
        for key in ("planName", "plan", "plan_type", "packageName", "level"):
            if payload.get(key):
                extras["plan"] = payload[key]
                break
        if windows:
            extras["quotaSemantics"] = ("积分为订阅额度（忙时按 1× 计，非高峰按 50% 抵扣），"
                                        "已用比例来自官方配额接口")
        ok = bool(windows)
        return Result(ok=ok, error=None if ok else "账号当前没有 Coding Plan 额度窗口",
                      status="ok" if ok else "unsubscribed", windows=windows, extras=extras,
                      raw=data, raw_text=raw, fetched_at=start, latency_ms=latency,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": "BigModel Coding Plan 配额接口"})
