"""NVIDIA NIM 模型目录、鉴权可达性 + 轻量推理性能探测（首包时延/出词速率）。"""
import json as _json
import pathlib
import time
import urllib.error

from . import (BaseAdapter, Result, attach_activity, ccswitch_last_activity,
               client_activity_for_host, credential_secret, gateway_key_activity,
               http_json, http_response, is_primary_key_env, now_ms,
               subscription_key_activity)

URL = "https://integrate.api.nvidia.com/v1/models"
CHAT_URL = "https://integrate.api.nvidia.com/v1/chat/completions"
# NVIDIA NIM 上游主机：各客户端（opencode/pi/Kimi Code/Codex/ZCode）配置里的 baseURL
NVIDIA_HOSTS = ("integrate.api.nvidia.com", "*.api.nvidia.com")
DEFAULT_MODELS = "z-ai/glm-5.3-flash,moonshotai/kimi-k3.1-pro,minimaxai/minimax-m3.1-flash,nvidia/nemotron-3-ultra-550b-a55b"
DEFAULT_DB_PATH = str(pathlib.Path.home() / ".cc-switch" / "cc-switch.db")
PERF_MAX_TOKENS = 16          # 探测生成的 token 数（消耗极小，仅用于测速）
PERF_TIMEOUT_S = 90           # 首包等待上限：90 秒无首包视为本次未返回
PERF_ATTEMPTS = 2             # 未返回时补测一次；仍失败就等下一轮测速
PERF_TIMEOUT_MODEL_OVERRIDES = {"moonshotai/kimi-k3.1-pro": 180}  # 慢模型单次放宽（kimi-k3.1-pro 90s×2 仍无首包）


def agent_last_activity(instance, models):
    """cc-switch 请求日志里这些模型最近一次调用时间（epoch ms）。

    agent 直连 NVIDIA 的请求会被 cc-switch 记进 proxy_request_logs（模型名为厂商前缀 id）；
    本机测速不经过 cc-switch，所以不会把「点测速」误当成 agent 调用。

    注意：模型名不是硬证据（`z-ai/glm-5.3-flash` 也可能经别的代理转发），
    因此这里是兜底；主路径是 activity_for() 按各客户端配置反查 provider_id。
    """
    opts = instance.get("options", {}) or {}
    path = str(opts.get("db_path") or DEFAULT_DB_PATH)
    return ccswitch_last_activity(path, models=models)


def activity_for(instance, models):
    """最近一次 NVIDIA 实际调用：Gateway → 客户端配置反查 → 模型名兜底。

    网关按实例 key_env 的部署标签过滤（缺标签 fail-closed）；带 API Key 的实例
    按 Key 值精确反查各客户端配置，避免另一把 Key 的调用混入；无 Key 维度的
    本机 cc-switch 模型名兜底与 host 级归因只归默认 Key 实例。
    """
    opts = (instance or {}).get("options", {}) or {}
    primary = is_primary_key_env(instance)
    candidates = []
    container = str(opts.get("litellm_pg_container") or "").strip() or None
    gateway = gateway_key_activity("nvidia", instance, models=models, container=container)
    if gateway:
        candidates.append((gateway, "LiteLLM Gateway SpendLogs（按实际 api_base 归因；"
                                    "含 fallback，排除健康检查与本机测速）"))
    # 客户端（opencode/pi/Kimi Code/Codex/ZCode）直连 NVIDIA 时，各自的 provider 配置
    # 指向 integrate.api.nvidia.com；按配置反查 provider_id 比按模型名匹配更硬
    # （`glm-5.3-flash` 同名模型也存在于火山，模型名不足以证明是 NVIDIA）。
    api_key = credential_secret(instance)
    if api_key:
        for at, label in subscription_key_activity(api_key, host_patterns=NVIDIA_HOSTS):
            candidates.append((at, label))
    elif primary:
        for at, label in client_activity_for_host(NVIDIA_HOSTS, ccswitch_db=opts.get("db_path")):
            candidates.append((at, label))
    if primary and not api_key:
        direct = agent_last_activity(instance, models)
        if direct:
            candidates.append((direct, "cc-switch 请求日志（agent 调用；不含本机测速）"))
    if not candidates:
        return None, None
    return max(candidates, key=lambda item: item[0])


def _attach_result_activity(result, instance):
    """成功/未配置/失败分支都带上「上次调用」；活动查询异常不影响主结果。"""
    try:
        activity, source = activity_for(instance, model_list(instance))
    except Exception:  # noqa: BLE001 活动归因不可用不影响目录/额度结果
        activity, source = None, None
    attach_activity(result.extras, activity, source)
    return result


def model_list(instance):
    value = (instance.get("options", {}) or {}).get("models") or ""
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    return [item.strip() for item in str(value).replace("\n", ",").split(",") if item.strip()]


def _probe_once(api_key, model, timeout):
    body = {"model": model, "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": PERF_MAX_TOKENS, "temperature": 0, "stream": True}
    headers = {"Authorization": f"Bearer {api_key}", "Accept": "text/event-stream"}
    t0 = time.monotonic()
    first = None
    done = None
    chunks = 0
    try:
        with http_response("POST", CHAT_URL, headers=headers, body=body, timeout=timeout) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    done = time.monotonic()
                    break
                try:
                    chunk = _json.loads(payload)
                except ValueError:
                    continue
                if first is None and chunk.get("choices"):
                    first = time.monotonic()
                chunks += 1
    except Exception:  # noqa: BLE001 —— 探测失败不是错误，降级为无性能数据
        return None
    if done is None:
        done = time.monotonic()
    if first is None:
        return None
    tps = (chunks - 1) / max(done - first, 1e-3) if chunks > 1 else None
    return {"ttftMs": int((first - t0) * 1000), "tokensPerSec": int(tps) if tps else None}


def probe_perf(api_key, model, timeout=None, attempts=PERF_ATTEMPTS):
    """流式生成少量 token：测首包时延（TTFT）与出词速率。

    首包在当前超时内没回来就补测一次；两次都没回来返回 None，
    由调用方标记为"未返回"，等下一轮测速再一并更新。
    """
    timeout = timeout or PERF_TIMEOUT_MODEL_OVERRIDES.get(model, PERF_TIMEOUT_S)
    for attempt in range(1, attempts + 1):
        perf = _probe_once(api_key, model, timeout)
        if perf:
            perf["attempts"] = attempt
            return perf
    return None


class NvidiaAdapter(BaseAdapter):
    """默认只做目录/鉴权可达性；推理测速仅在 probe()（手动或按小时）时执行。"""

    type_id = "nvidia"

    def _catalog(self, instance):
        api_key = ((instance.get("credentials", {}) or {}).get("api_key") or "").strip()
        if not api_key:
            return None, Result(error="未配置 NVIDIA NIM API Key", status="unconfigured")
        models = model_list(instance)
        if not models:
            return None, Result(error="请在实例选项中填写要检查的模型 ID", status="unconfigured")
        return (api_key, models), None

    def fetch(self, instance):
        return _attach_result_activity(self._fetch(instance), instance)

    def _fetch(self, instance):
        prepared, failure = self._catalog(instance)
        if failure:
            return failure
        api_key, models = prepared
        start = now_ms()
        try:
            data, raw = http_json("GET", URL, headers={"Authorization": f"Bearer {api_key}"})
        except urllib.error.HTTPError as exc:
            status = "rate_limited" if exc.code == 429 else (
                "auth_error" if exc.code in (401, 403) else "error")
            reachability = [{"model": model, "upstreamModel": model, "reachable": False,
                             "httpStatus": exc.code, "status": "http_%d" % exc.code,
                             "probeScope": "catalog_and_auth_not_inference"} for model in models]
            return Result(error=f"NVIDIA 目录查询返回 HTTP {exc.code}", status=status,
                          extras={"reachability": reachability}, fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "reachability_only", "confidence": "none",
                                   "basis": "GET /v1/models；不是用量或推理探测"})
        except Exception as exc:  # noqa: BLE001 - 目录查询任何异常都要转成可读文案
            return Result(error=f"NVIDIA 目录查询失败: {exc}", fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "reachability_only", "confidence": "none",
                                   "basis": "GET /v1/models；不是用量或推理探测"})
        ids = {item.get("id") for item in (data.get("data") or []) if isinstance(item, dict)}
        reachability = [{
            "model": model, "upstreamModel": model,
            "reachable": model in ids, "httpStatus": 200,
            "status": "ok" if model in ids else "not_listed",
            "probeScope": "catalog_and_auth_not_inference",
        } for model in models]
        missing = [item["model"] for item in reachability if not item["reachable"]]
        extras = {"reachability": reachability,
                  "quotaSemantics": "仅目录/鉴权可达性；推理测速需手动触发或按小时开启"}
        if missing:
            extras["warnings"] = ["目录未列出: " + ", ".join(missing)]
        return Result(ok=True, status="partial" if missing else "ok",
                      extras=extras, raw=data, raw_text=raw,
                      fetched_at=start, latency_ms=now_ms() - start,
                      quality={"level": "reachability_only", "confidence": "high",
                               "basis": "GET /v1/models（可达性/鉴权，不含推理）"})

    def probe(self, instance):
        result = self.fetch(instance)
        prepared, failure = self._catalog(instance)
        if failure:
            return result
        api_key, models = prepared
        reachability = (result.extras or {}).get("reachability") or []
        if not reachability:
            return result
        probed = 0
        for item in reachability:
            if not item.get("reachable"):
                continue
            perf = probe_perf(api_key, item["model"])
            if perf:
                item["perf"] = perf
                item["perfError"] = None
                item["perfAttempts"] = perf.pop("attempts", 1)
                item["probeScope"] = "catalog_auth_plus_perf_probe"
                probed += 1
            else:
                item["perf"] = None
                item["perfError"] = "no_response"
                item["perfAttempts"] = PERF_ATTEMPTS
                item["probeScope"] = "catalog_auth_plus_perf_probe"
        if result.extras.get("warnings"):
            result.extras["warnings"] = result.extras["warnings"]
        result.extras["perfProbedAt"] = now_ms()
        result.quality = {"level": "reachability_plus_perf", "confidence": "high",
                          "basis": f"GET /v1/models + 流式测速 {probed}/{len(models)} 个模型"
                                   f"（每次生成 {PERF_MAX_TOKENS} tokens，非用量数据）"}
        result.raw_text = None
        return result
