"""LiteLLM Gateway 实际部署的调用活动（只读）。

cc-switch 的 OpenCode 会话只保留请求别名（例如 plan/kimi-k3.1-pro），
fallback 到 NVIDIA 后两边仍然都是同一个别名，无法判断真正被调用的上游。
LiteLLM 自己的 SpendLogs 则分别记录 model、model_id、model_group 和 api_base，
这里只读 PostgreSQL 中最近一次真实请求，按 api_base 归属到 TokenMonitor 来源。

读取方式：本机 Docker 中运行 `psql`，使用容器自带的 POSTGRES_USER/POSTGRES_DB。
不读取凭据、不写数据库，也不把查询错误透传到卡片；Gateway 不可用时返回空结果，
各适配器继续使用原有的 cc-switch / 会话日志兜底。
"""
import json
import os
import re
import shutil
import subprocess
import sys
from urllib.parse import urlparse

from . import TtlCache, now_ms

DEFAULT_CONTAINER = "litellm-postgres"
CACHE_TTL_MS = 30_000
QUERY_TIMEOUT_S = 12

# “微型调用”阈值（2026-12-01 用户指令：微型调用不计入“上次调用”）。
# 连通性测试/模型扫描类请求成簇连发且极小：实测 21–39 tokens（31 输入 + 8 补全）、
# 多模型同分钟各 ~107 tokens；而真实 agent 调用的 prompt 远大于此（/api/plan 端点
# 30 天内主体 ≥500 tokens，282 条）。spend 不能作判据——volc AFP 等上游未配价格，
# 真实调用的 spend 也是 0。NULL 视为未知，不误伤。过滤必须放在 WHERE 里：分区取
# “最新的非微型调用”，而不是让微型行顶掉同分区的真实记录后整个分区消失。
MICRO_CALL_MAX_TOKENS = 200

# 每个实际部署只取最近一条；请求别名相同也算不同部署。
# 排除 LiteLLM 内部健康检查与微型连通性探测，避免探活被误当成 agent 调用。
_QUERY = f"""
WITH ranked AS (
    SELECT "startTime", model, model_id, api_base, call_type,
           ROW_NUMBER() OVER (
               PARTITION BY model_group, model_id, model, api_base
               ORDER BY "startTime" DESC
           ) AS rn
    FROM "LiteLLM_SpendLogs"
    WHERE "startTime" >= NOW() - INTERVAL '30 days'
      AND NULLIF(api_base, '') IS NOT NULL
      AND COALESCE(call_type, '') NOT ILIKE '%health%'
      AND LOWER(COALESCE(metadata->>'internal_health_check', 'false')) <> 'true'
      AND ("total_tokens" IS NULL OR "total_tokens" >= {MICRO_CALL_MAX_TOKENS})
)
SELECT json_build_object(
    'at', FLOOR(EXTRACT(EPOCH FROM "startTime") * 1000)::bigint,
    'model', model,
    'model_id', model_id,
    'api_base', api_base,
    'call_type', call_type
)
FROM ranked
WHERE rn = 1
"""

# deployment → 账号/租户标签（model_info 自定义字段）。
# 同一上游地址可能被多个独立账号共用（2026-12-17 起 SCNet 仅保留 B），
# 只按 host 归因会把两个账号的「上次调用」混在一起；deployment 的 model_info
# 由网关 models.yaml 显式标注，是唯一可读的账号边界（api_key 在 DB 里加密、
# /model/info 里被剥离，不能用来反查）。
_TAG_QUERY = """
SELECT json_build_object(
    'model_id', model_id,
    'tag', COALESCE(model_info->>'{field}', '')
)
FROM "LiteLLM_ProxyModelTable"
WHERE COALESCE(model_info->>'{field}', '') <> ''
"""

_CACHE = TtlCache(clock=lambda: now_ms())
_TAG_CACHE = TtlCache(clock=lambda: now_ms())


def source_of(api_base):
    """把 LiteLLM 实际上游地址映射到 TokenMonitor 来源；无法确定时不猜。"""
    try:
        parsed = urlparse(str(api_base or ""))
    except ValueError:
        return None
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if host == "integrate.api.nvidia.com":
        return "nvidia"
    if host in ("api.kimi.com", "api.kimi.ai") and "/coding/" in path:
        return "kimi"
    if (host == "ark.cn-beijing.volces.com" or
            (host.startswith("ark.") and host.endswith(".volces.com"))):
        return "volc" if "/api/plan" in path else "volc_api"
    if host == "api.deepseek.com":
        return "deepseek"
    # SCNet（超算互联网）模型 API：两张卡共用 scnet 归因（消耗取控制台官方值，
    # SpendLogs 只用于「上次调用」）。
    if host == "api.scnet.cn":
        return "scnet"
    # MiniMax：同一个 host 承载两套不同账户的计费——M Plan 套餐部署走 Anthropic
    # 协议路径（api.minimaxi.com/anthropic、api.minimax.cn/anthropic，订阅 Key
    # sk-cp-），归 minimax_code；按量账户（普通 API Key）归 minimax_provider。
    # 两者是独立账户与账单，必须按路径区分，不能只看 host（规则 143/154）。
    # 走 OpenRouter 的 minimax 上游归 openrouter，不算 MiniMax 直连。
    if host == "api.minimax.cn":
        return "minimax_code"
    if host in ("api.minimaxi.com", "api.minimax.io"):
        return "minimax_code" if path.startswith("/anthropic") else "minimax_provider"
    if host in ("www.minimaxi.com", "www.minimax.io"):
        return "minimax_provider"
    # 智谱 GLM Coding Plan 有两个推理端点：OpenAI 兼容的 /api/coding/paas/v4 与
    # Claude Code 用的 /api/anthropic（LiteLLM 的 plan-glm-*-zhipu 部署实测走后者）。
    # 只认这两个路径，通用按量端点 /api/paas/v4 不归套餐卡（2026-12-22 修复：
    # 之前只判断 "/coding/"，/api/anthropic 的调用全部归因失败，卡片长期停在旧时间）。
    if host in ("open.bigmodel.cn", "api.z.ai") and (
            "/coding/" in path or path == "/api/anthropic" or path.startswith("/api/anthropic/")):
        return "bigmodel_plan"
    # OpenCode Go 付费订阅：LiteLLM 的 Go 部署把 api_base 指向
    # https://opencode.ai/inference/go/openai/v1。免费池不走这个网关地址
    # （它按 opencode 客户端会话日志归因），所以必须限定路径，不能只认 host。
    if host == "opencode.ai" and "/inference/go/" in path:
        return "opencode_go"
    # OpenKodo 订阅（OpenAI 兼容 API）：LiteLLM 的 plan 域部署直连该上游。
    if host == "api.openkodo.ai":
        return "openkodo"
    # 阿里云套餐推理上游：Token Plan 是 token-plan.*.maas.aliyuncs.com，
    # 千问 AI 平台版是 token-plan.*.maas.qianwenaiapi.com；Coding Plan 是
    # coding.dashscope.aliyuncs.com。通用 dashscope.aliyuncs.com 是按量计费体系
    # （sk- Key），不能归到套餐来源。
    if (host.startswith("token-plan.")
            and (host.endswith(".maas.aliyuncs.com")
                 or host.endswith(".maas.qianwenaiapi.com"))):
        return "aliyun"
    if host == "coding.dashscope.aliyuncs.com":
        return "aliyun"
    return None


def _matches_model(actual, models):
    actual = str(actual or "").strip()
    wanted = {str(model).strip() for model in (models or ()) if str(model).strip()}
    if not wanted:
        return True
    # LiteLLM 的 model 可能带 openai/、anthropic/ 等调用前缀；
    # 只允许"完整 ID"或"前缀 + 配置 ID"的精确后缀匹配，不做同名别名猜测。
    return actual in wanted or any(actual.endswith("/" + model) for model in wanted)


def _run_sql(sql, container):
    """在 Postgres 容器里跑一条只读 SQL，返回解析后的 JSON 行（失败返回空）。"""
    docker = shutil.which("docker")
    if not docker:
        return []
    command = [
        docker, "exec", container, "sh", "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "$1"', "sh", sql,
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=QUERY_TIMEOUT_S, check=False,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if completed.returncode != 0:
        # 查询失败曾经被静默吞掉：一个字段名漏投影就让所有来源的“上次调用”
        # 变成 None，卡片只能靠额度差兜底（2026-12-14 实测）。保留静默降级，
        # 但把首行错误打到 stderr，便于从服务日志发现 SQL 结构问题。
        detail = (completed.stderr or "").strip().splitlines()
        print(f"[litellm] query failed: {detail[0] if detail else 'unknown error'}",
              file=sys.stderr)
        return []
    rows = []
    for line in (completed.stdout or "").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _query(container):
    rows = []
    for row in _run_sql(_QUERY, container):
        try:
            stamp = int(row.get("at") or 0)
        except (TypeError, ValueError):
            continue
        if stamp <= 0:
            continue
        rows.append({
            "at": stamp,
            "model": str(row.get("model") or ""),
            "model_id": str(row.get("model_id") or ""),
            "api_base": str(row.get("api_base") or ""),
            "call_type": str(row.get("call_type") or ""),
        })
    return rows


def _rows(container=None):
    container = str(container or os.environ.get("TOKENMONITOR_LITELLM_PG_CONTAINER")
                    or DEFAULT_CONTAINER)
    return _CACHE.get_or_set(container, CACHE_TTL_MS, lambda: _query(container))


def _container(container=None):
    return str(container or os.environ.get("TOKENMONITOR_LITELLM_PG_CONTAINER")
               or DEFAULT_CONTAINER)


def deployment_ids_by_tag(field, container=None):
    """{标签值: [deployment id...]}：读 LiteLLM_ProxyModelTable.model_info 的
    自定义字段（例如 scnet_account=b），用于把共用同一上游 host 的多个账号
    的 deployment 分开。字段名只允许字母/数字/下划线（不走用户输入）。"""
    name = str(field or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", name or ""):
        return {}
    container = _container(container)
    rows = _TAG_CACHE.get_or_set(
        f"{container}:{name}", CACHE_TTL_MS,
        lambda: _run_sql(_TAG_QUERY.format(field=name), container))
    out = {}
    for row in rows:
        tag = str(row.get("tag") or "").strip()
        dep_id = str(row.get("model_id") or "").strip()
        if tag and dep_id:
            out.setdefault(tag, []).append(dep_id)
    return out


def last_activity(source, models=(), container=None, model_ids=()):
    """返回该来源最近一次真实 Gateway 调用的 epoch ms（无记录返回 None）。

    model_ids：只统计这些 deployment id（model_id）；空 = 不按部署过滤。
    多个账号共用同一 api_base 时（如 SCNet 历史 A/B），必须用 deployment 边界区分。
    """
    wanted_ids = {str(m).strip() for m in (model_ids or ()) if str(m).strip()}
    latest = 0
    for row in _rows(container):
        if "health" in row.get("call_type", "").lower():
            continue
        if source_of(row.get("api_base")) != source:
            continue
        if wanted_ids and str(row.get("model_id") or "") not in wanted_ids:
            continue
        if source == "nvidia" and not _matches_model(row.get("model"), models):
            continue
        latest = max(latest, row["at"])
    return latest or None


def keyed_activity(source, key_env, models=(), container=None):
    """按网关 ``model_info.key_env`` 标签过滤后的最近调用（缺标签 fail-closed）。"""
    env = str(key_env or "").strip()
    if not env:
        return None
    tags = deployment_ids_by_tag("key_env", container=container)
    ids = [str(item).strip() for item in (tags.get(env) or ())
           if str(item).strip()]
    if not ids:
        return None
    return last_activity(source, models=models, container=container, model_ids=ids)
