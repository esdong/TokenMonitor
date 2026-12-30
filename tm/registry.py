"""来源适配器注册表（新增来源只需在这里加一行）。"""
from sources.aliyun import AliyunCodingAdapter
from sources.bigmodel import BigModelPlanAdapter
from sources.deepseek import DeepseekAdapter
from sources.kimi import KimiAdapter
from sources.minimax import MinimaxCodeAdapter, MinimaxProviderAdapter
from sources.nvidia import NvidiaAdapter
from sources.opencode_local import OpencodeLocalAdapter
from sources.opencode_go import OpencodeGoAdapter
from sources.openkodo import OpenkodoPlanAdapter
from sources.scnet import ScnetApiAdapter, ScnetTokenPlanAdapter
from sources.volc import VolcAdapter, VolcApiAdapter
from sources.zcode_snapshot import ZcodeSnapshotAdapter

ADAPTERS = {
    "kimi": KimiAdapter(),
    "volc": VolcAdapter(),
    "volc_api": VolcApiAdapter(),
    "deepseek": DeepseekAdapter(),
    "bigmodel_plan": BigModelPlanAdapter(),
    "zcode_plan": ZcodeSnapshotAdapter(),
    "aliyun_coding": AliyunCodingAdapter(),
    "opencode": OpencodeLocalAdapter(),
    "opencode_go": OpencodeGoAdapter(),
    "openkodo_plan": OpenkodoPlanAdapter(),
    "nvidia": NvidiaAdapter(),
    "minimax_code": MinimaxCodeAdapter(),
    "minimax_provider": MinimaxProviderAdapter(),
    "scnet_token_plan": ScnetTokenPlanAdapter(),
    "scnet": ScnetApiAdapter(),
}

# 支持「真实推理探测」的来源（手动按钮），其余只有取数
PROBE_TYPES = {"opencode", "nvidia"}
# 卡片底部展示「上次调用」的来源（前端不再维护同一份类型表）
CALL_TRACK_TYPES = {"kimi", "volc", "bigmodel_plan", "zcode_plan", "opencode", "nvidia",
                    "volc_api", "aliyun_coding", "minimax_code", "minimax_provider",
                    "deepseek", "opencode_go", "openkodo_plan", "scnet_token_plan",
                    "scnet"}
