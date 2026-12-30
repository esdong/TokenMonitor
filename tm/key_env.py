"""API Key 环境变量约定（多 Key 兼容的单一入口）。

同一 provider 未来可能接入第二把独立的 API Key（约定环境变量名在默认名后加
``_2``）。卡片的 ``options.key_env`` 声明它绑定的是网关里的哪把 Key；本模块
集中维护各来源的默认 Key 环境变量名，供适配器归因、配置面板与 quota_feed
共同使用，避免各模块各写一份映射后逐渐漂移。
"""

KEY_ENV_FIELD = "key_env"
KEY_ENV_OPTION_NAMES = ("key_env", "api_key_env")

# 默认网关 Key 环境变量名（第一把 Key）。本地来源（ZCode 免费额度）没有
# 上游 API Key，留空表示不参与网关 Key 归因。OpenCode 免费池也按两把网关
# Go Key 归属到两个账号（OPENCODE_GO_API_KEY / _2），默认取第一把。
DEFAULT_KEY_ENVS = {
    "kimi": "KIMI_CODE_API_KEY",
    "volc": "VOLC_PLAN_API_KEY",
    "volc_api": "VOLC_PAYG_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "bigmodel_plan": "ZHIPU_CODING_PLAN_API_KEY",
    "aliyun_coding": "QWEN_TOKEN_PLAN_KEY",
    "opencode": "OPENCODE_GO_API_KEY",
    "opencode_go": "OPENCODE_GO_API_KEY",
    "openkodo_plan": "OPENKODO_API_KEY",
    "nvidia": "NVIDIA_NIM_API_KEY",
    "minimax_code": "MINIMAX_CODE_API_KEY",
    "minimax_provider": "MINIMAX_PROVIDER_API_KEY",
    "zcode_plan": "",
    # SCNet 仍按账号（b）映射；保留条目只用于统一查询，不改变合卡逻辑。
    "scnet_token_plan": "SCNET_TOKEN_PLAN_API_KEY_2",
    "scnet": "SCNET_API_KEY_2",
}

# LiteLLM source 名与 TokenMonitor type 不一致时的别名。
SOURCE_TYPE_ALIASES = {
    "aliyun": "aliyun_coding",
    "openkodo": "openkodo_plan",
    "opencode-go": "opencode_go",
    "qwen-token-plan": "aliyun_coding",
}


def default_key_env(type_or_source):
    """来源类型（或网关 source 名）的默认 Key 环境变量名；没有则返回空串。"""
    key = str(type_or_source or "").strip()
    key = SOURCE_TYPE_ALIASES.get(key, key)
    return DEFAULT_KEY_ENVS.get(key, "")


def _explicit_key_env(options):
    for name in KEY_ENV_OPTION_NAMES:
        value = str((options or {}).get(name) or "").strip()
        if value:
            return value
    return ""


def instance_key_env(instance, source=None):
    """实例绑定的 Key 环境变量名（显式 key_env/api_key_env > 来源默认）。"""
    options = (instance or {}).get("options") or {}
    explicit = _explicit_key_env(options)
    if explicit:
        return explicit
    itype = str((instance or {}).get("type") or "").strip()
    if itype:
        return default_key_env(itype)
    return default_key_env(source) if source else ""


def is_primary_key_env(instance, source=None):
    """是否默认（第一把）Key 的实例。

    没有 Key 维度的本机数据（客户端会话库、本机登录态、平台抓取缓存）只属于
    默认 Key 账号；第二把 Key 的实例不能借用，否则会把别人的调用/额度算到
    这张卡上。没有默认环境的本地来源（default 为空）视为默认实例。
    """
    env = instance_key_env(instance, source=source)
    default = default_key_env((instance or {}).get("type") or source or "")
    return not env or not default or env == default


def credential_secret(instance):
    """从实例凭据中取出可用于客户端配置反查的 API/订阅 Key。"""
    creds = (instance or {}).get("credentials") or {}
    for field in ("api_key", "plan_key", "subscription_key"):
        value = str(creds.get(field) or "").strip()
        if value:
            return value
    return ""
