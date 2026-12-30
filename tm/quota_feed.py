r"""配额导出器：把探测到的额度窗口导出成 LiteLLM 网关可消费的只读快照。

背景
----
LiteLLM 网关（例如本机相邻目录 `../litellm-deploy`）有一层"配额自动封禁"：
某个上游订阅池额度耗尽时，把该 deployment 从路由池里摘掉（`blocked=true`），
避免请求反复撞上游 429。网关侧原来的数据来源是人工填写的 `quota_state.json`，
`used`/`limit` 全为 null，等于从未真正生效。

本模块把 TokenMonitor **已经探测到**的额度窗口导出成标准结构，
让网关的 `quota_manager.py --feed` 能直接消费，无需人工抄数。

设计约束（重要）
----------------
1. **只读**：本模块只读 `monitor.states`（内存态），不写数据库、不碰凭据、
   不发起任何网络请求。TokenMonitor 依然是"观察者"，不直接改网关。
2. **源级语义**：TokenMonitor 一张卡 = 一个上游账户；网关的一个 model_name 组里
   可能有多个 deployment 共享同一账户。导出时按 *source* 归并，由网关侧负责
   把 source 映射到具体 deployment。
3. **单位不强行统一**：各上游单位不同（AFP / % / credits / token）。
   导出时同时给出 `used`、`limit`、`percent`、`remaining`，
   由消费方按 `percent`/`remaining` 这类无量纲口径判定，避免跨单位误比。
4. **失败即缺席**：探测失败的实例不导出该 source（而不是导出 used=0），
   因为"没采到"和"采到了 0"是两回事，消费方必须能区分。

导出文件：`data/quota_feed.json`（原子写入）。
"""
import json
import os
import threading

from sources import now_ms
from tm.config import normalize_account
from tm.key_env import default_key_env

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
FEED_PATH = os.path.join(DATA_DIR, "quota_feed.json")

# 导出哪些实例类型 → 网关侧的 source 标识。
# 键是 TokenMonitor 的 instance type，值是网关 model_info.source 的取值。
# 只导出网关 plan 域真正在用的上游；api 域（volc_api / deepseek）不参与自动封禁。
TYPE_TO_SOURCE = {
    "volc": "volc-plan",
    "kimi": "kimi",
    "opencode_go": "opencode-go",
    "openkodo_plan": "openkodo",
    "aliyun_coding": "qwen-token-plan",
    "minimax_code": "minimax-code",
    "scnet_token_plan": "scnet",
    "scnet": "scnet",
    "nvidia": "nvidia-nim",
    "bigmodel_plan": "zhipu-coding-plan",
}

# 同一 source 下可能有多把不同的订阅 Key。键 = (source, 网关侧 api_key 环境变量名)，
# 值 = 该订阅对应的 TokenMonitor instance type；不在表内则不导出。
# 网关侧按自己 litellm_params.api_key 里的环境变量名精确查表，查不到就不参与
# 自动封禁（宁可不封，也不拿别的订阅的额度误封）。
#
# scnet 是典型例子：网关 source 都叫 "scnet"，但实际用两把 Key：
# SCNET_API_KEY_2（账号 B GLM Flash / SCNet-Max 免费包）、
# SCNET_API_KEY_MAX（账号 A SCNet-Max 免费额度）。两者是不同订阅、
# 不同额度，不能共用一份配额数据。
SOURCE_KEY_TO_TYPE = {
    ("volc-plan", "VOLC_PLAN_API_KEY"): "volc",
    ("volc-plan", "VOLC_PLAN_API_KEY_2"): "volc",
    ("kimi", "KIMI_CODE_API_KEY"): "kimi",
    ("kimi", "KIMI_CODE_API_KEY_2"): "kimi",
    ("opencode-go", "OPENCODE_GO_API_KEY"): "opencode_go",
    ("opencode-go", "OPENCODE_GO_API_KEY_2"): "opencode_go",
    ("openkodo", "OPENKODO_API_KEY"): "openkodo_plan",
    ("openkodo", "OPENKODO_API_KEY_2"): "openkodo_plan",
    ("qwen-token-plan", "QWEN_TOKEN_PLAN_KEY"): "aliyun_coding",
    ("qwen-token-plan", "QWEN_TOKEN_PLAN_KEY_2"): "aliyun_coding",
    ("minimax-code", "MINIMAX_CODE_API_KEY"): "minimax_code",
    ("minimax-code", "MINIMAX_CODE_API_KEY_2"): "minimax_code",
    # SCNet 账号 B Token Plan（DeepSeek 用）→ Token Plan 套餐 Credits
    ("scnet", "SCNET_TOKEN_PLAN_API_KEY_2"): "scnet_token_plan",
    # SCNET_API_KEY_2（账号 B GLM Flash / SCNet-Max 用）→ 免费额度包
    ("scnet", "SCNET_API_KEY_2"): "scnet",
    # SCNET_API_KEY_MAX（账号 A SCNet-Max 用）→ 独立免费额度包
    ("scnet", "SCNET_API_KEY_MAX"): "scnet",
    ("nvidia-nim", "NVIDIA_NIM_API_KEY"): "nvidia",
    ("nvidia-nim", "NVIDIA_NIM_API_KEY_2"): "nvidia",
    # 智谱官方 GLM Coding Plan（网关部署 plan-glm-*-zhipu）
    ("zhipu-coding-plan", "ZHIPU_CODING_PLAN_API_KEY"): "bigmodel_plan",
    ("zhipu-coding-plan", "ZHIPU_CODING_PLAN_API_KEY_2"): "bigmodel_plan",
}

# 同一 instance type 的默认网关 Key（第一把 Key）。第二把 Key 通过实例
# options.key_env（如 *_2）显式声明，key_env_for 会原样返回；这里只取第一把，
# 避免同 type 的 _2 条目覆盖默认值。
_TYPE_KEY_ENV = {
    mapped_type: key_env
    for (_source, key_env), mapped_type in SOURCE_KEY_TO_TYPE.items()
    if mapped_type not in ("scnet", "scnet_token_plan")
    and not key_env.endswith("_2")
}

# SCNet accounts: b → *_2 keys, a → SCNET_API_KEY_MAX (SCNet-Max free quota).
SCNET_ACCOUNT_KEY_ENV = {
    ("scnet_token_plan", "b"): "SCNET_TOKEN_PLAN_API_KEY_2",
    ("scnet", "b"): "SCNET_API_KEY_2",
    ("scnet", "a"): "SCNET_API_KEY_MAX",
}
_SCNET_TYPES = ("scnet", "scnet_token_plan")


def key_env_for(instance):
    """实例 → 网关侧 api_key 环境变量名；无法确定时返回 None（不导出）。

    多订阅来源必须按实例绑定 Key，不能按 type 反查：scnet 的 Token Plan 与
    免费额度包是两把独立 Key，账号 A 已不在映射表内（不导出）。
    非 SCNet 的第二把 Key 通过 options.key_env（兼容 OpenKodo 的 api_key_env）
    显式声明，按实例原样导出，网关再按部署的 model_info.key_env 精确匹配。
    """
    itype = str((instance or {}).get("type") or "")
    options = (instance or {}).get("options") or {}
    explicit = str(options.get("key_env") or "").strip() or str(
        options.get("api_key_env") or "").strip()
    if explicit:
        return explicit
    if itype in _SCNET_TYPES:
        account = normalize_account(options.get("account"))
        return SCNET_ACCOUNT_KEY_ENV.get((itype, account))
    return _TYPE_KEY_ENV.get(itype) or default_key_env(itype) or None

# 只认这些额度窗口参与封禁判定（"最紧的窗口"）。
# weekly/monthly 是订阅周期窗口，five_hour 是短周期窗口；
# 任何一个耗尽都会让该源不可用，所以全部导出，由消费方取最紧的一个。
WINDOW_WHITELIST = {
    "volc": ("five_hour", "weekly", "monthly"),
    "kimi": ("five_hour", "weekly", "monthly_total"),
    "opencode_go": ("five_hour", "weekly", "monthly"),
    "openkodo_plan": ("five_hour", "weekly", "monthly"),
    "aliyun_coding": ("qianwen_month",),
    "minimax_code": ("general_interval",),
    "scnet_token_plan": ("scnet_tp_credits",),
    "scnet": ("scnet_free_quota",),
    "nvidia": (),
    "bigmodel_plan": ("coding_credit_0", "coding_credit_1", "coding_tokens_0", "coding_tokens_1", "coding_time_0", "coding_time_1"),
}

_WRITE_LOCK = threading.Lock()


def _num(value):
    """转成 float 或 None；NaN/Inf 一律当 None（它们不是有效的额度语义）。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if out != out or out in (float("inf"), float("-inf")):
        return None
    return out


def build_feed(monitor, config=None):
    """从监控内存态构建配额快照（纯函数，不写文件）。"""
    config = config if config is not None else getattr(monitor, "cfg", {}) or {}
    instances = config.get("instances") or []
    insts_by_id = {inst.get("id"): inst for inst in instances}
    names_by_id = {inst.get("id"): inst.get("name") for inst in instances}

    with monitor.lock:
        states = dict(monitor.states)

    sources = []
    for iid, state in states.items():
        inst = insts_by_id.get(iid) or {}
        itype = inst.get("type")
        source = TYPE_TO_SOURCE.get(itype)
        if not source or not state:
            continue
        if not state.get("ok"):
            # 探测失败：不导出。"没采到"与"采到 0"必须可区分。
            continue
        key_env = key_env_for(inst)
        if not key_env:
            # 找不到该实例对应的网关 Key：宁可不导出，也不拿别的订阅额度误封。
            continue
        allowed = WINDOW_WHITELIST.get(itype, ())
        windows = []
        for win in state.get("windows") or []:
            key = win.get("key")
            if key not in allowed:
                continue
            used = _num(win.get("used"))
            limit = _num(win.get("limit"))
            percent = _num(win.get("percent"))
            remaining = _num(win.get("remaining"))
            if used is None and percent is None and remaining is None:
                continue
            windows.append({
                "key": key,
                "label": win.get("label"),
                "used": used,
                "limit": limit,
                "unit": win.get("unit"),
                "percent": percent,
                "remaining": remaining,
                "resetAt": win.get("resetAt"),
                # 套餐标识：同一 (source, keyEnv) 下可能有**多个并行套餐**
                # （如 SCNet 同时开着基础版 + DeepSeek 首单），也可能是
                # 同一份额度的多个周期窗（火山 5h/周/月）。
                # 消费方据此区分"独立套餐"与"同额度周期窗"：
                #   - packageId 不同 → 彼此独立的额度池，任一有余额则源可用；
                #   - packageId 相同/缺失 → 同一额度的不同周期窗，任一耗尽则源不可用。
                # 缺省 None（未标注）时消费方必须按"同额度周期窗"处理。
                "packageId": win.get("packageId"),
                # 上游模型边界：SCNet 免费额度包按模型独立（GLM-5.3-Flash /
                # SCNet-Max），网关按 deployment 的 litellm_params.model 过滤。
                "model": win.get("model"),
                # overage="paid"：免费额度耗尽后上游不报错、直接转按量计费。
                # 网关会在剩余额度低于留底阈值时提前封禁。
                "overage": win.get("overage"),
                # 到期失效（不是周期重置）：网关不得按 resetAt 自动解封。
                "expiryOnly": bool(win.get("expiryOnly")),
            })
        if not windows:
            continue
        sources.append({
            "source": source,
            "keyEnv": key_env,
            "account": (normalize_account((inst.get("options") or {}).get("account"))
                        if itype in _SCNET_TYPES else None),
            "instanceId": iid,
            "instanceName": names_by_id.get(iid) or iid,
            "type": itype,
            "fetchedAt": state.get("fetchedAt"),
            "windows": windows,
        })

    # 同一 (source, keyEnv) 可能配了多个实例，按"额度最紧"保留一份。
    by_key = {}
    for item in sources:
        ident = (item["source"], item["keyEnv"])
        best = max((_num(w.get("percent")) or 0.0) for w in item["windows"])
        prev = by_key.get(ident)
        if prev is None:
            by_key[ident] = (best, item)
        elif best > prev[0]:
            by_key[ident] = (best, item)

    return {
        "generatedAt": now_ms(),
        "generator": "TokenMonitor.quota_feed",
        "sources": [
            item for _best, item in sorted(by_key.values(), key=lambda p: (p[1]["source"], p[1]["keyEnv"]))
        ],
    }


def write_feed(monitor, config=None, path=None):
    """构建并原子写入配额快照文件。返回写入的 payload。"""
    payload = build_feed(monitor, config)
    target = path or FEED_PATH
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with _WRITE_LOCK:
        tmp = target + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return payload


def load_feed(path=None):
    """读取已写出的配额快照；不存在或损坏时返回 None。"""
    target = path or FEED_PATH
    try:
        with open(target, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None
