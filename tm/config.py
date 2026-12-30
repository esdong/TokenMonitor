"""配置定义、读写与一次性迁移（config.json 的唯一入口）。"""
import copy
import json
import os

from tm.key_env import default_key_env

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
MASK = "__MASKED__"
CONFIG_VERSION = 10

# SCNet accounts: B is the legacy Token Plan/free-quota account; A is the
# SCNet-Max free-quota account (SCNET_API_KEY_MAX, v3.2.30).
SCNET_DEFAULT_ACCOUNT = "b"
SCNET_ACCOUNT_CHOICES = ["b", "a"]


def normalize_account(value):
    """账号标识归一化：空值 = 保留账号 b；大小写/空白不敏感。"""
    text = str(value or "").strip().lower()
    return text or SCNET_DEFAULT_ACCOUNT


def _scnet_account_options(extra=None):
    """SCNet 两张卡共用的账号相关选项（b=Token Plan/免费包，a=SCNet-Max）。"""
    options = list(extra or [])
    options.extend([
        {"name": "account", "label": "SCNet 账号（b=Token Plan/免费包，a=SCNet-Max 免费额度）",
         "choices": list(SCNET_ACCOUNT_CHOICES), "default": SCNET_DEFAULT_ACCOUNT},
        {"name": "key_env", "label": "网关 Key 环境变量（留空=按账号自动：b→SCNET_*_2，a→SCNET_API_KEY_MAX）",
         "default": "", "type": "text"},
    ])
    return options

# 来源目录：凭据字段 / 选项 / 帮助信息（前端设置面板据此渲染）
# require_any=True 表示「fields 里任意一项」即可用；fields 为空时改用 configured_check。
SOURCE_DEFS = {
    "kimi": {
        "name": "Kimi Coding Plan",
        "icon": "K",
        "require_any": True,
        "fields": [
            {"name": "api_key", "label": "Coding API Key（至少填一项）", "secret": True, "required": False},
            {"name": "web_token", "label": "网页授权（可选，同步月度额度）", "secret": True, "required": False},
        ],
        "options": [
            {"name": "region", "label": "区域", "choices": ["china", "international"], "default": "china"},
            {"name": "use_cli_usage", "label": "自动调用 Kimi Code CLI 本地服务", "choices": ["auto", "off"], "default": "auto"},
            {"name": "cli_executable", "label": "kimi 可执行路径（可选）", "default": "", "type": "text"},
            {"name": "cli_port", "label": "CLI 本地服务端口（留空自动）", "default": "", "type": "text"},
            {"name": "monthly_reset_day", "label": "月度重置日（1–31，估算用，可留空）", "default": "", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 120,
        "help": [
            {"text": "Coding API Key 用于 5 小时/周窗口；必须是 Kimi Code 的 key，"
                     "不是 moonshot 开放平台 key。",
             "url": "https://www.kimi.com/help/kimi-code/benefits"},
            {"text": "月度额度优先取 Coding API / Kimi Code CLI 登录态的 limit_month_total；"
                     "CLI 凭证默认只在本机读取，不会输出。两者都不可用时，可再填网页授权作为兜底精确源。",
             "url": "https://www.kimi.com/settings/subscription"},
        ],
    },
    "volc": {
        "name": "火山方舟 Agent Plan",
        "icon": "火",
        "fields": [{"name": "access_key", "label": "IAM AccessKey", "secret": False},
                   {"name": "secret_key", "label": "IAM SecretKey", "secret": True}],
        "options": [{"name": "seat_id", "label": "团队座席 ID（个人版留空）", "default": "", "type": "text"}],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "仅展示 Agent Plan AFP 套餐窗口和套餐周期；API 按量余额在独立「火山 API 按量账户」卡片中。"
                     "需要 IAM AK/SK 签名，不是方舟推理 API Key。",
             "url": "https://console.volcengine.com/iam"},
        ],
    },
    "volc_api": {
        "name": "火山 API",
        "icon": "火A",
        "fields": [{"name": "access_key", "label": "IAM AccessKey", "secret": False},
                   {"name": "secret_key", "label": "IAM SecretKey", "secret": True}],
        "options": [],
        "default_group": "api", "default_interval": 300,
        "help": [{"text": "展示按量 API 钱包余额和当日按模型 token 用量；余额不抵扣 Agent Plan 套餐。",
                  "url": "https://console.volcengine.com/iam"}],
    },
    "deepseek": {
        "name": "DeepSeek API",
        "icon": "D",
        "fields": [{"name": "api_key", "label": "API Key", "secret": True}],
        "options": [],
        "default_group": "api", "default_interval": 300,
        "help": [
            {"text": "platform.deepseek.com → API keys 创建。DeepSeek 无公开用量接口，"
                     "每日消耗由余额快照差值估算。",
             "url": "https://platform.deepseek.com/api_keys"},
        ],
    },
    "bigmodel_plan": {
        "name": "智谱 GLM Coding Plan",
        "icon": "Z",
        "fields": [{"name": "api_key", "label": "bigmodel API Key（查询 Coding Plan 用）",
                    "secret": True}],
        "options": [
            {"name": "region", "label": "站点", "choices": ["china", "international"], "default": "china"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "跟踪智谱官方 Coding Plan 的 5小时/周窗口、MCP 调用与积分用量，"
                     "卡片内标注忙/闲时（工作日 14:00–18:00 忙时 1×，其余时段 0.5×）。"
                     "ZCode 免费额度在独立的「ZCode 免费额度」卡片展示。",
             "url": "https://bigmodel.cn/usercenter/proj-mgmt/apikeys"},
        ],
    },
    "zcode_plan": {
        "name": "ZCode 免费额度",
        "icon": "ZC",
        "fields": [],
        "options": [
            {"name": "log_dir", "label": "ZCode 日志目录", "default": "", "type": "text"},
            {"name": "stale_minutes", "label": "快照陈旧阈值（分钟）", "default": "15", "type": "text"},
            {"name": "history_days", "label": "派发记录保留天数（2–30）", "default": "10", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "展示在 ZCode 中免费发放且仅能在 ZCode 使用的 token 额度"
                     "（Start 每日派发/限时活动）：优先读官方 billing/balance（本机 ZCode 登录态），"
                     "失败回退客户端日志快照；需要本机运行并登录 ZCode 桌面客户端。"},
        ],
    },
    "aliyun_coding": {
        "name": "千问 AI 平台 Token Plan",
        "icon": "千",
        "fields": [
            {"name": "plan_key", "label": "套餐 API Key（sk-sp-，用于推理与「上次调用」）",
             "secret": True, "required": False},
            {"name": "access_key", "label": "阿里云 AccessKey ID（可选，仅订阅在阿里云账号名下时用）",
             "secret": False, "required": False},
            {"name": "secret_key", "label": "阿里云 AccessKey Secret（可选，与 ID 配对）",
             "secret": True, "required": False},
        ],
        "options": [
            {"name": "endpoint", "label": "Model Studio 端点（可选，默认北京）", "default": "", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "额度/用量：服务端用浏览器 Cookie 直连千问 AI 平台控制台接口"
                     "（日常不开标签页；登录态缺失/失效时才后台同步一次 Cookie），"
                     "不需要填写任何凭据；保持 Edge 已登录 platform.qianwenai.com 即可。",
             "url": "https://platform.qianwenai.com/home/analytics/token-plan/individual"},
            {"text": "套餐 Key（sk-sp-）只用于推理与「上次调用」（经 LiteLLM 网关按 "
                     "token-plan.*.maas.aliyuncs.com 归因）；官方不支持用它查额度。",
             "url": "https://help.aliyun.com/zh/model-studio/token-plan-user-guide/"},
            {"text": "仅当订阅在阿里云账号名下（百炼控制台购买或已绑定平台账号）时，"
                     "才需要 RAM 控制台的 AccessKey ID/Secret 走官方 GetSubscriptionStats "
                     "查额度；千问平台购买的订阅填了也查不到（两套账号体系）。",
             "url": "https://ram.console.aliyun.com/manage/ak"},
        ],
    },
    "opencode": {
        "name": "OpenCode Go Free (Approx)",
        "icon": "O",
        "fields": [],
        "options": [
            {"name": "db_path", "label": "cc-switch 数据库（历史镜像）", "default": "", "type": "text"},
            {"name": "opencode_db", "label": "opencode 数据库（留空自动检测）", "default": "", "type": "text"},
            {"name": "key_env", "label": "Key 环境变量名（主卡 OPENCODE_GO_API_KEY；第二张卡填 OPENCODE_GO_API_KEY_2）",
             "default": "OPENCODE_GO_API_KEY", "type": "text"},
            {"name": "credential_ids", "label": "OpenCode 凭证 ID（逗号分隔；第二张卡必填，主卡留空=全部）",
             "default": "", "type": "text"},
            {"name": "free_model", "label": "手动探测免费模型", "default": "",
             "choices_from": "observed_models"},
            {"name": "opencode_bin", "label": "opencode 路径（可选）", "default": "", "type": "text"},
            {"name": "history_days", "label": "相对峰值参考天数（2–14）", "default": "7", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "合并读取 opencode 自己的会话库（~/.local/share/opencode/opencode.db，实时优先）"
                     "与 cc-switch 同步镜像（历史兜底），按消息去重；查到的 token 覆盖 "
                     "input+output+reasoning+cache；官方订阅用量请用「OpenCode Go 付费订阅」来源。"
                     "两把 Go Key 各自对应一个账号：主卡（key_env=OPENCODE_GO_API_KEY）包含无凭证 ID 的"
                     "早期历史与无法映射的镜像；第二张卡（key_env=OPENCODE_GO_API_KEY_2）必须填写"
                     "credential_ids 绑定该账号的 OpenCode 凭证（credential 表的 id），未绑定时不展示任何数据。"},
        ],
    },
    "opencode_go": {
        "name": "OpenCode Go",
        "icon": "G",
        "fields": [{"name": "api_key", "label": "Go API Key", "secret": True, "required": False}],
        "options": [
            # 网关侧用哪把 Key 归因这个账户的额度（quota_feed 的 (source, keyEnv)
            # 去重键）。同一订阅只有一张卡；OpenCode Go 1 / Go 2 是两把独立账户
            # 的 Key，分别对应 OPENCODE_GO_API_KEY 与 OPENCODE_GO_API_KEY_2。
            {"name": "key_env", "label": "网关 Key 环境变量名（quota_feed 封禁 / 上次调用归因用）",
             "default": "OPENCODE_GO_API_KEY", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "Key 获取：Console → Account → Personal API keys → Add API key；"
                     "没有订阅时不会报错，卡片会明确提示。",
             "url": "https://opencode.ai/docs/console/harnesses/"},
        ],
    },
    "openkodo_plan": {
        "name": "OpenKodo Go 1",
        "icon": "OK",
        "fields": [
            {"name": "api_key", "label": "OpenKodo API Key（ok_live_...，可留空改用环境变量）",
             "secret": True, "required": False},
        ],
        "options": [
            # 两把独立账户 Key：OpenKodo Go 1 → OPENKODO_API_KEY，
            # OpenKodo Go 2 → OPENKODO_API_KEY_2（第二卡在 api_key_env 填 _2）。
            {"name": "api_key_env", "label": "API Key 环境变量名（api_key 留空时读取）",
             "default": "OPENKODO_API_KEY", "type": "text"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "展示 OpenKodo 订阅的 5 小时 / 7 天 / 月度份额用量（官方 "
                     "/api/plugin/usage，与控制台 Usage 同源）。"
                     "OpenKodo Go 1 / Go 2 是两把独立账户的 Key，分别对应 "
                     "OPENKODO_API_KEY 与 OPENKODO_API_KEY_2，额度与状态互不影响；"
                     "可在设置页填写 Console → API keys 创建的 ok_live_ Key，"
                     "或让服务进程环境变量提供；Key 只保存在本机。",
             "url": "https://openkodo.ai/docs/api"},
            {"text": "「上次调用」按 LiteLLM 网关 SpendLogs 的 OpenKodo 部署 api_base "
                     "（api.openkodo.ai）并按 key_env 区分两把 Key 归因，"
                     "并兼容客户端直连日志。"},
        ],
    },
    "nvidia": {
        "name": "NVIDIA NIM",
        "icon": "N",
        "fields": [{"name": "api_key", "label": "NVIDIA NIM API Key", "secret": True}],
        "options": [
            {"name": "models", "label": "模型 ID（逗号分隔）", "default": "", "type": "text"},
            {"name": "perf_probe", "label": "推理测速（首包/速率）", "choices": ["manual", "hourly"],
             "default": "manual"},
            {"name": "litellm_pg_container", "label": "LiteLLM SpendLogs 容器（可选）",
             "default": "litellm-postgres", "type": "text"},
        ],
        "default_group": "api", "default_interval": 300,
        "help": [{"text": "常规只查官方 /v1/models 的目录与鉴权状态，不生成 token、不产生费用；"
                          "首包/速率需手动点卡片上的「测速」或把 perf_probe 设为 hourly（每小时最多一次）。"}],
    },
    "minimax_code": {
        "name": "MiniMax Code",
        "icon": "MM",
        # 不设 require_any：订阅 Key 与本机登录态二者取一即可，
        # 由 config_issue 里的专项判断负责（require_any 会先于它返回）。
        "fields": [
            {"name": "subscription_key", "label": "订阅 Key（套餐详情页复制，填一次长期有效）",
             "secret": True, "required": False},
        ],
        "options": [
            {"name": "region", "label": "区域", "choices": ["auto", "cn", "en"], "default": "auto"},
        ],
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "填「订阅 Key」即可：它不会过期、不用唤起浏览器，官方接口每轮自动刷新，"
                     "无感更新。Key 在开放平台「套餐详情」页复制。",
             "url": "https://platform.minimax.cn/console/plan"},
            {"text": "没填订阅 Key 时会退回读本机 MiniMax Code 登录态；"
                     "该登录态的 token 会过期、过期后要靠前端浏览器重新登录，只作兜底。",
             "url": "https://platform.minimax.cn/docs/m-plan/usage-rules"},
            {"text": "百分比口径是「已用」；7 天窗口与视频模型在低档位为不限量，不计入进度条。",
             "url": "https://platform.minimax.cn/docs/m-plan/intro"},
        ],
    },
    "minimax_provider": {
        "name": "MiniMax 开放平台",
        "icon": "MA",
        "fields": [{"name": "api_key", "label": "开放平台 API Key（按量计费，非订阅 Key）",
                    "secret": True}],
        "options": [
            {"name": "region", "label": "区域", "choices": ["cn", "en"], "default": "cn"},
            {"name": "currency", "label": "余额币种", "choices": ["auto", "CNY", "USD"],
             "default": "auto"},
        ],
        "default_group": "api", "default_interval": 300,
        "help": [
            {"text": "展示按量账户钱包余额（官方 account/query_balance），"
                     "余额不抵扣 M Plan 套餐额度，两者分开计费；"
                     "国内站 api.minimaxi.com，国际站 api.minimax.io。",
             "url": "https://platform.minimax.cn/user-center/payment/balance"},
        ],
    },
    "scnet_token_plan": {
        "name": "SCNet Token Plan",
        "icon": "超",
        "fields": [],
        "options": _scnet_account_options(),
        "default_group": "plan", "default_interval": 300,
        "help": [
            {"text": "展示 DeepSeek 套餐（Token Plan）的 Credits 用量："
                     "服务端用浏览器 Cookie 直连 SCNet 控制台接口（官方准确值，"
                     "含不走网关的调用；1 Credit = 1000 tokens）。"
                     "账号 A 已移除，仅保留账号 B（Cookie 键 scnet-console-b）；"
                     "登录态失效时自动后台同步一次 Cookie，保持浏览器已登录账号 B 的 www.scnet.cn 即可。"
                     "也可手动导入：python -m tm.scnet_scrape --import-cookie b。",
             "url": "https://www.scnet.cn/ui/console/index.html#/llm/token-plan"},
            {"text": "「上次调用」仅按 LiteLLM 网关 SpendLogs 归因"
                     "（SCNet 自有客户端等非网关调用不在其中）；"
                     "按 deployment 的 model_info.scnet_account 区分账号。"},
        ],
    },
    "scnet": {
        "name": "SCNet API",
        "icon": "超A",
        "fields": [],
        "options": _scnet_account_options([
            {"name": "account_id", "label": "团队账号 ID accountId（免费额度统计接口必填）",
             "default": "", "type": "text"},
        ]),
        "default_group": "api", "default_interval": 300,
        "help": [
            {"text": "展示免费额度/按量资源包的官方准确值（逐包总量/剩余/到期）。"
                     "accountId 见控制台 free-credit 页 statistics 请求体"
                     "（teamAccountId，一串数字，填一次长期有效）；"
                     "每个 SCNet 账号各有自己的 accountId，不能共用。",
             "url": "https://www.scnet.cn/ui/console/index.html#/llm/free-credit"},
            {"text": "「上次调用」仅按 LiteLLM 网关 SpendLogs 归因。"},
        ],
    },
}

# 所有非 SCNet 来源统一补「网关 Key 环境变量名」选项：未来接入第二把 API Key
# 时复制实例并把 key_env 改成对应环境变量（约定默认名 + _2），额度刷新与
# 「上次调用」/quota_feed 都会按实例的 Key 边界隔离。OpenKodo 已有 api_key_env
# 兼作同一语义，不再重复加字段；SCNet 继续按账号合并显示，不改其选项结构。
_KEY_ENV_OPTION = {
    "name": "key_env",
    "label": "网关 Key 环境变量名（第二把 Key 填 *_2；用于网关「上次调用」归因与 quota_feed）",
    "default": "",
    "type": "text",
}
for _source_type, _source_def in SOURCE_DEFS.items():
    if _source_type.startswith("scnet") or _source_type in (
            "opencode", "zcode_plan", "openkodo_plan"):
        continue
    _options = _source_def.setdefault("options", [])
    _default_env = default_key_env(_source_type)
    if not any(option.get("name") == "key_env" for option in _options):
        _options.append({**_KEY_ENV_OPTION, "default": _default_env})
    else:
        # opencode_go 已有 key_env，统一文案与默认值口径
        for option in _options:
            if option.get("name") == "key_env":
                option["label"] = _KEY_ENV_OPTION["label"]
                option["default"] = option.get("default") or _default_env
del _source_type, _source_def, _options, _KEY_ENV_OPTION, _default_env


def _expand(path):
    return os.path.expanduser(os.path.expandvars(str(path or "").strip()))


def _first_option(inst, name, default=""):
    return (inst.get("options", {}) or {}).get(name, default)


def config_issue(inst):
    """返回未配置的具体原因；已配置返回 None。不联网、不读凭据内容。"""
    d = SOURCE_DEFS.get(inst.get("type"))
    if not d:
        return "未知来源类型"
    creds = inst.get("credentials", {}) or {}
    fields = d.get("fields") or []
    required = [f["name"] for f in fields if f.get("required", True)]
    if required and not all(str(creds.get(name, "")).strip() for name in required):
        return "缺少必填凭据"
    if d.get("require_any") and fields and not any(
            str(creds.get(f["name"], "")).strip() for f in fields):
        return "至少需要填写一项凭据"
    if inst.get("type") == "opencode":
        db = _first_option(inst, "db_path", "") or ""
        if not db:
            return "未填写 cc-switch 数据库路径"
        if not os.path.isfile(_expand(db)):
            return "找不到 cc-switch 数据库（请确认路径）"
        from tm.key_env import is_primary_key_env
        if not is_primary_key_env(inst):
            from sources.opencode_local import credential_ids_for_instance
            if not credential_ids_for_instance(inst):
                return "第二把 Key 实例需要绑定 credential_ids（OpenCode 凭证 ID）"
    if inst.get("type") == "zcode_plan":
        log_dir = _first_option(inst, "log_dir", "") or ""
        if not (log_dir and os.path.isdir(_expand(log_dir))):
            return "找不到 ZCode 日志目录（需本机运行并登录 ZCode 客户端）"
    if inst.get("type") == "opencode_go":
        if not str(creds.get("api_key", "")).strip():
            return "未配置 Go API Key（无订阅时可留空）"
    if inst.get("type") == "openkodo_plan":
        from sources.openkodo import api_key_from_instance, env_name_from_instance
        if not api_key_from_instance(inst):
            env_name = env_name_from_instance(inst) or "OPENKODO_API_KEY"
            return f"未配置 OpenKodo API Key（设置页填写，或设置环境变量 {env_name}）"
    if inst.get("type") == "minimax_code":
        if str(creds.get("subscription_key", "")).strip():
            return None
        from tm.key_env import is_primary_key_env
        if not is_primary_key_env(inst):
            return "第二把 Key 实例需要填写订阅 Key（本机登录态只归默认 Key）"
        from sources.minimax import local_auth_path
        if not local_auth_path(_first_option(inst, "region", "") or None):
            return "未检测到本机 MiniMax Code 登录态（也没有订阅 Key）"
    return None


def is_configured(inst):
    return config_issue(inst) is None


def default_instance(iid, itype, name=None, group=None):
    d = SOURCE_DEFS[itype]
    defaults = {"db_path": _default_db_path(), "log_dir": _default_log_dir(),
                "models": _default_models(), "free_model": _default_free_model()}
    return {
        "id": iid, "type": itype,
        "name": name or d["name"],
        "group": group or d["default_group"],
        "enabled": True,
        "interval": d["default_interval"],
        "credentials": {f["name"]: "" for f in d["fields"]},
        "options": {o["name"]: defaults.get(o["name"], o["default"]) for o in d["options"]},
    }


def _default_db_path():
    from sources.opencode_local import DEFAULT_DB_PATH
    return DEFAULT_DB_PATH


def _default_log_dir():
    from sources.zcode_snapshot import DEFAULT_LOG_DIR
    return DEFAULT_LOG_DIR


def _default_models():
    from sources.nvidia import DEFAULT_MODELS
    return DEFAULT_MODELS


def _default_free_model():
    from sources.opencode_local import DEFAULT_FREE_MODEL
    return DEFAULT_FREE_MODEL


def _opencode_second_default():
    """OpenCode 免费池第二把 Key 卡（凭证绑定由用户/本机配置填入）。"""
    inst = default_instance("opencode-main-2", "opencode")
    inst["name"] = "OpenCode Go Free 2 (Approx)"
    inst["options"]["key_env"] = "OPENCODE_GO_API_KEY_2"
    return inst


def _openkodo_second_default():
    """OpenKodo 第二把 Key 卡（OPENKODO_API_KEY_2，独立账户独立计费）。"""
    inst = default_instance("openkodo-plan-2", "openkodo_plan")
    inst["name"] = "OpenKodo Go 2"
    inst["options"]["api_key_env"] = "OPENKODO_API_KEY_2"
    return inst


def _scnet_account_b(itype, iid):
    """SCNet 账号 B 的默认卡片（2026-12-17 起唯一保留的账号）。"""
    inst = default_instance(iid, itype)
    inst["name"] = SOURCE_DEFS[itype]["name"] + "（账号 B）"
    inst["options"]["account"] = SCNET_DEFAULT_ACCOUNT
    return inst


def default_config():
    return {
        "config_version": CONFIG_VERSION,
        "bind": "127.0.0.1",             # 局域网副屏放行时改为 "0.0.0.0"
        "port": 8788,
        "theme": "dark",
        "ordering": "activity",          # activity | manual
        "manual_order": [],
        "eink_reload_minutes": 10,
        # litellm-deploy 调度器写出的策略快照；空 = 自动定位 ../litellm-deploy/order_schedule_state.json
        "order_schedule_state": "",
        "alerts": {
            "enabled": True, "warn_pct": 80, "crit_pct": 95,
            "balance_below": 10, "bark_url": "", "webhook_url": "",
        },
        "instances": [
            default_instance("kimi-main", "kimi"),
            default_instance("volc-main", "volc"),
            default_instance("volc-api", "volc_api"),
            default_instance("deepseek-main", "deepseek"),
            default_instance("zcode-start", "bigmodel_plan"),
            default_instance("zcode-free", "zcode_plan"),
            default_instance("aliyun-main", "aliyun_coding"),
            default_instance("opencode-main", "opencode"),
            _opencode_second_default(),
            default_instance("openkodo-plan", "openkodo_plan"),
            _openkodo_second_default(),
            default_instance("nvidia-main", "nvidia"),
            default_instance("minimax-code", "minimax_code"),
            default_instance("minimax-api", "minimax_provider"),
            _scnet_account_b("scnet_token_plan", "scnet-plan-b"),
            _scnet_account_b("scnet", "scnet-api-b"),
        ],
    }


def load_config():
    if not os.path.exists(CONFIG_PATH):
        cfg = default_config()
        save_config(cfg)
        return cfg
    with open(CONFIG_PATH, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)
    before = json.dumps(cfg, ensure_ascii=False, sort_keys=True)
    cfg = migrate_config(cfg)
    if json.dumps(cfg, ensure_ascii=False, sort_keys=True) != before:
        save_config(cfg)
    return cfg


def migrate_config(cfg):
    """字段补齐每次做；结构迁移（删旧类型、补实例）只在 config_version 落后时做一次。"""
    base = default_config()
    for key, value in base.items():
        cfg.setdefault(key, copy.deepcopy(value))
    cfg.setdefault("alerts", {})
    for key, value in base["alerts"].items():
        cfg["alerts"].setdefault(key, value)
    cfg.setdefault("instances", [])

    if int(cfg.get("config_version") or 1) < CONFIG_VERSION:
        _migrate_once(cfg)
        cfg["config_version"] = CONFIG_VERSION

    # 升级新增字段：逐实例补 default
    for inst in cfg["instances"]:
        d = default_instance(inst.get("id", "inst"), inst.get("type", "kimi"))
        for key, value in d.items():
            inst.setdefault(key, copy.deepcopy(value))
        if inst.get("group") not in ("plan", "api"):
            inst["group"] = d["group"]
        for f in SOURCE_DEFS.get(inst.get("type"), {}).get("fields", []):
            inst.setdefault("credentials", {}).setdefault(f["name"], "")
        for o in SOURCE_DEFS.get(inst.get("type"), {}).get("options", []):
            inst.setdefault("options", {}).setdefault(o["name"], o["default"])
    return cfg


def _migrate_once(cfg):
    """旧版本 → 当前版本的结构迁移，执行一次后写 config_version。"""
    # 记录迁移入口已有的 OpenKodo 主卡（不含第二卡）：v10 只给它补第二卡，
    # v8 本次才新建的唯一主卡不顺手造第二卡。
    openkodo_primary = next(
        (inst for inst in cfg["instances"]
         if inst.get("type") == "openkodo_plan" and inst.get("id") != "openkodo-plan-2"),
        None)
    legacy_zcode = next((inst for inst in cfg["instances"]
                         if inst.get("type") == "zcode_snapshot"), None)
    plan_instances = [inst for inst in cfg["instances"] if inst.get("type") == "bigmodel_plan"]
    if legacy_zcode and plan_instances:
        for inst in plan_instances:
            inst.setdefault("options", {})
            for key in ("log_dir", "stale_minutes", "history_days"):
                value = (legacy_zcode.get("options") or {}).get(key)
                if value not in (None, ""):
                    inst["options"].setdefault(key, value)
    legacy_local = next((inst for inst in cfg["instances"]
                         if inst.get("type") == "opencode_local"), None)
    opencode_primary = next((inst for inst in cfg["instances"] if inst.get("type") == "opencode"), None)
    if legacy_local and opencode_primary:
        opencode_primary.setdefault("options", {})
        for key in ("db_path", "free_model", "opencode_bin", "history_days"):
            value = (legacy_local.get("options") or {}).get(key)
            if value not in (None, ""):
                opencode_primary["options"].setdefault(key, value)
        custom_name = (legacy_local.get("name") or "").strip()
        if custom_name and custom_name != "OpenCode 免费池本地观察":
            opencode_primary["name"] = custom_name
    elif legacy_local:
        legacy_local["type"] = "opencode"
        legacy_local["id"] = "opencode-main"
    cfg["instances"] = [inst for inst in cfg["instances"]
                        if inst.get("type") not in ("litellm", "bigmodel_balance",
                                                    "zcode_snapshot", "opencode_local")]
    if not any(inst.get("type") == "volc_api" for inst in cfg["instances"]):
        volc_source = next((inst for inst in cfg["instances"] if inst.get("type") == "volc"), None)
        volc_api = default_instance("volc-api", "volc_api")
        if volc_source:
            volc_api["credentials"] = copy.deepcopy(volc_source.get("credentials", {}))
        cfg["instances"].append(volc_api)
    # v3：智谱卡片拆分 —— bigmodel_plan 只保留 GLM Coding Plan（需要 API Key），
    # ZCode 免费额度拆成独立的 zcode_plan 卡（沿用原 log_dir 等选项），紧随其后。
    for inst in [i for i in cfg["instances"] if i.get("type") == "bigmodel_plan"]:
        if (inst.get("name") or "").strip() in (
                "智谱 GLM / ZCode 套餐", "智谱 GLM Coding Plan（含 ZCode Start）"):
            inst["name"] = SOURCE_DEFS["bigmodel_plan"]["name"]
        iid = str(inst.get("id") or "bigmodel_plan-main")
        zid = f"{iid}-free"
        if any(i.get("id") == zid for i in cfg["instances"]):
            continue
        zc = default_instance(zid, "zcode_plan")
        for key in ("log_dir", "stale_minutes", "history_days"):
            value = (inst.get("options") or {}).get(key)
            if value not in (None, ""):
                zc["options"][key] = value
        cfg["instances"].insert(cfg["instances"].index(inst) + 1, zc)
    for inst in cfg["instances"]:
        if inst.get("id") == "zcode-start" and inst.get("name") in (
                "ZCode Start Plan", "智谱 GLM Coding Plan（含 ZCode Start）"):
            inst["name"] = SOURCE_DEFS["bigmodel_plan"]["name"]
    # v4：新增 MiniMax 两个来源 —— MiniMax Code（读本机客户端登录态的 M Plan 额度）
    # 与 MiniMax 开放平台（按量账户余额）。缺凭据也照样建卡，由 config_issue
    # 落成「未配置」状态，用户在设置里补 Key 即生效。
    for itype, iid in (("minimax_code", "minimax-code"), ("minimax_provider", "minimax-api")):
        if not any(inst.get("type") == itype for inst in cfg["instances"]):
            cfg["instances"].append(default_instance(iid, itype))
    # v8：新增 OpenKodo Plan 卡（官方 /api/plugin/usage，5小时/7天/月度）。
    # 首次升级自动建卡；之后用户删除不再复活（与其它来源一致）。
    if not any(inst.get("type") == "openkodo_plan" for inst in cfg["instances"]):
        cfg["instances"].append(default_instance("openkodo-plan", "openkodo_plan"))
    # v5（2026-12-09）：SCNet 两张卡 —— Token Plan（DeepSeek 专属部署）与普通 API。
    # v6（2026-12-13）：曾新增 SCNet 账号 B 的两张卡（a/b 双账号并存）。
    # v7（2026-12-17）：按用户指令移除 SCNet 账号 A —— 删除 A 的两张卡
    # （以及任何不属于账号 B 的 SCNet 实例），保留账号 B 两张卡；
    # 不自动补建已被删除的 B 卡（与其它来源一致，尊重用户删除）。
    removed = []
    kept = []
    for inst in cfg["instances"]:
        if not str(inst.get("type", "")).startswith("scnet"):
            kept.append(inst)
            continue
        account = normalize_account((inst.get("options") or {}).get("account"))
        iid = str(inst.get("id") or "")
        if iid in ("scnet-plan", "scnet-api") or account != SCNET_DEFAULT_ACCOUNT:
            removed.append(iid or inst.get("type"))
            continue
        inst.setdefault("options", {})["account"] = SCNET_DEFAULT_ACCOUNT
        kept.append(inst)
    if removed:
        cfg["instances"] = kept
    # v9：OpenCode 免费池按两把 Go Key（两个账号）拆成两张独立卡。
    # 只在升级时、且原配置仍有 opencode 主卡时补一张第二卡；之后用户删除不再复活。
    opencode_primary = next((inst for inst in cfg["instances"]
                             if inst.get("type") == "opencode"
                             and inst.get("id") != "opencode-main-2"), None)
    if opencode_primary and not any(inst.get("id") == "opencode-main-2"
                                    for inst in cfg["instances"]):
        second = _opencode_second_default()
        for key in ("db_path", "opencode_db", "free_model", "opencode_bin", "history_days"):
            value = (opencode_primary.get("options") or {}).get(key)
            if value not in (None, ""):
                second["options"][key] = value
        cfg["instances"].insert(cfg["instances"].index(opencode_primary) + 1, second)
    # v10：OpenKodo 第二把 Key（OPENKODO_API_KEY_2，独立账户独立计费）。
    # 只在升级时、且迁移入口原本已有主 OpenKodo 卡时补建第二卡（紧跟主卡之后、
    # 不复制凭据/额度）；之后用户删除不再复活。
    if (openkodo_primary is not None
            and not any(inst.get("id") == "openkodo-plan-2" for inst in cfg["instances"])):
        second = _openkodo_second_default()
        cfg["instances"].insert(cfg["instances"].index(openkodo_primary) + 1, second)


def save_config(cfg):
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)


def mask_secret(value):
    if not value:
        return ""
    s = str(value)
    if len(s) <= 8:
        return "****"
    return s[:4] + "****" + s[-4:]


def is_masked_secret(value):
    """判断一个值是否是 mask_secret()/MASK 的占位（回写配置时跳过，避免把脱敏串当真密钥保存）。"""
    if value == MASK:
        return True
    s = str(value or "")
    return s == "****" or (len(s) == 12 and s[4:8] == "****")
