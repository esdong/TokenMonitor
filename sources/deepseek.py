"""DeepSeek API 账户余额适配器。

接口（官方文档确认）：
    GET https://api.deepseek.com/user/balance
    Authorization: Bearer <platform.deepseek.com 的 API Key>
响应：
    {"is_available": bool,
     "balance_infos": [{"currency": "CNY", "total_balance": "12.34",
                        "granted_balance": "0.00", "topped_up_balance": "12.34"}]}
DeepSeek 无公开用量接口；每日消耗由 server 基于余额快照差值估算。
"""
import urllib.error

from . import (BaseAdapter, Result, attach_activity, client_activity_for_host,
               credential_secret, fmt_error, gateway_key_activity, http_json,
               is_primary_key_env, make_balance, now_ms, num, subscription_key_activity)

# DeepSeek 官方 API 的上游主机：各 agent（opencode/pi/Kimi Code/Codex/ZCode）都可能直连它。
DEEPSEEK_HOSTS = ("api.deepseek.com", "*.deepseek.com")


def activity_for(instance=None):
    """最近一次通过任意 agent 调用 DeepSeek 官方 API 的时间（extras, labels）。

    DeepSeek 只提供余额接口、没有用量接口，所以调用时间只能来自各客户端：
    按它们自己的 provider 配置确认"这个键指向 api.deepseek.com"，再读各自的会话
    日志（opencode/pi/Kimi Code/Codex/cc-switch 等）。实例带 API Key 时按 Key 值
    精确反查各客户端配置（不会把第二把 Key 的调用混进来），没有 Key 的默认实例
    才退回 host 级归因。网关路径按实例 key_env 的部署标签过滤（缺标签 fail-closed）。
    """
    found = []
    secret = credential_secret(instance)
    if secret:
        found.extend(subscription_key_activity(
            secret, host_patterns=DEEPSEEK_HOSTS))
    elif is_primary_key_env(instance):
        found.extend(client_activity_for_host(DEEPSEEK_HOSTS))
    # 网关路径：opencode/pi 也可能把 DeepSeek 请求交给 LiteLLM，再转发到 api.deepseek.com。
    # 网关按 api_base + 实例 key_env 归因，微型连通性探测已在 SQL 层排除。
    gateway = gateway_key_activity("deepseek", instance)
    if gateway:
        found.append((gateway, "LiteLLM Gateway SpendLogs（按 api_base 归因）"))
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


class DeepseekAdapter(BaseAdapter):
    type_id = "deepseek"

    def fetch(self, instance):
        result = self._fetch(instance)
        # 账号状态（401/403 落 unsubscribed）也要带调用时间：Key 失效不代表没被调用
        result.extras.update(activity_for(instance))
        return result

    def _fetch(self, instance):
        creds = instance.get("credentials", {})
        api_key = (creds.get("api_key") or "").strip()
        if not api_key:
            # 缺凭据是「未配置」（用户可修），不是接口故障：不能计入失败退避反复报红
            return Result(ok=False, status="unconfigured", error="未配置 API Key")
        start = now_ms()
        try:
            data, raw = http_json(
                "GET", "https://api.deepseek.com/user/balance",
                headers={"Authorization": f"Bearer {api_key}"})
        except Exception as exc:  # noqa: BLE001
            # 401/403 = Key 失效/无权限，是账号状态而不是接口故障：
            # 落成终端态 unsubscribed，不再无限重试，卡片也不再一直报红
            signed_out = isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403)
            message = fmt_error(exc)
            return Result(ok=False, status="unsubscribed" if signed_out else "error",
                          error=message, fetched_at=start,
                          latency_ms=now_ms() - start, raw_text=None,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": message})
        latency = now_ms() - start

        infos = data.get("balance_infos") if isinstance(data, dict) else None
        if not isinstance(infos, list) or not infos:
            return Result(error="响应中未找到 balance_infos", raw=data, raw_text=raw,
                          fetched_at=start, latency_ms=latency)
        balances = []
        for info in infos:
            cur = info.get("currency") or ""
            detail = []
            granted = num(info.get("granted_balance"))
            topped = num(info.get("topped_up_balance"))
            if granted is not None:
                detail.append({"label": "赠送", "amount": granted})
            if topped is not None:
                detail.append({"label": "充值", "amount": topped})
            balances.append(make_balance(
                f"余额({cur})" if cur else "余额",
                info.get("total_balance"), cur, detail))
        available = bool(data.get("is_available", True))
        extras = {"available": available}
        if not available:
            extras["warning"] = "余额不可用（可能欠费或禁用）"
        return Result(ok=True, windows=[], balances=balances, extras=extras,
                      raw=data, raw_text=raw, fetched_at=start, latency_ms=latency)
