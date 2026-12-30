# -*- coding: utf-8 -*-
"""SCNet（超算互联网）Token Plan 与免费额度/按量：控制台官方数据适配器。

数据源（tm/scnet_scrape.py 用浏览器 Cookie 直连控制台接口，官方准确值）：
- Token Plan 卡（group=plan）：GET /acx/charge/account/currentuser/tokenplan/list
  → 套餐实例 {usedAmount, totalAmount, unit: "CREDITS", minValidTime,
  maxExpireTime}（1 Credit = 1000 tokens，官方 overview 说明）；
- API 卡（group=api）：POST /acx/charge/account/llmapi/resource/list/statistics
  → 逐资源包 {resourceId, purchaseCount, balance} + totals
  （balance = 剩余 tokens，used = purchaseCount - balance）。

口径与语义（2026-12-09 与用户确认）：
- 消耗**不只走 LiteLLM 网关**（SCNet 自有客户端 + 其他 agent 直连 API 都算），
  所以消耗/剩余一律取控制台官方值；SpendLogs 不再用于消耗测算，只保留
  「上次调用」归因（仅覆盖经网关的部署，卡上有说明）。
- SCNet-Max 等免费包到期失效（无重置概念），窗口 resetAt 用包的 expireTime，
  界面文案语义是「额度到期」。
- 免费额度包按**上游模型独立**（`GLM-5.3-Flash` / `SCNet-Max`；2026-12-14 用户
  确认）：同一账号 + 同一 Key + 同一模型的多个包是同一份额度，合并计算；不同
  模型/不同账号互不共享。每个模型窗口标注 `model` / `packageId`（=模型名）/
  `overage="paid"` / `expiryOnly=True`，供网关按 deployment 的上游模型精确封禁，
  并在免费额度耗尽转按量计费前提前摘除。
- 消耗百分比（2026-12-14 用户口径）：分母只算"当前仍有余量的包"。一个账号
  可能同时持有多个并行的 Token Plan / 资源包，已耗尽的包（remaining=0）不再
  把它的额度留在分母里，否则历史累计消耗会让卡片"已用%"虚高；全部包都耗尽时
  退回全部包，让「已用 100%」仍然成立。窗口上的 `packageExhausted` 标记供
  `sources.percent_pool`（服务端健康度/告警）与前端 `aggregateWindowStates`
  （环图/条形图）共用，两处口径必须一致。
"""
import datetime as dt

from tm import scnet_scrape

from . import (BaseAdapter, Result, attach_activity, client_activity_for_host,
               epoch_ms, litellm_activity, make_window, now_ms, num)

STALE_MS = scnet_scrape.STALE_MS
CREDITS_TO_TOKENS = 1000     # 官方 overview：1 Credit = 1000 Token
_SH_TZ = dt.timezone(dt.timedelta(hours=8))

# SCNet 两套计费共用同一个 host `api.scnet.cn`（Token Plan 套餐 vs 免费额度/按量），
# 「上次调用」必须按卡片边界分开，不能按 host 合并（规则 154/157）：
# - Token Plan 的 provider 模型是 `Auto`；免费额度包是逐模型资源（SCNet-Max 等）。
# - provider 名/前缀作为并行判据：cc-switch 代理镜像行有的只存 baseURL/Key，
#   没有模型清单，而 Kimi Code 的模型定义不在 provider 块内。
SCNET_HOSTS = ("api.scnet.cn",)
TOKEN_PLAN_MODEL_HINTS = ("Auto",)
TOKEN_PLAN_PROVIDER_NAMES = ("scnet", "scnet-token-plan", "cc-switch-scnet-tp")
API_MODEL_HINTS = ("SCNet-Max", "GLM-5.3-Flash", "DeepSeek-V4.1-Flash-1017")
API_PROVIDER_NAMES = ("scnet-api", "cc-switch-scnet-api")

# 网关为每个 SCNet deployment 打的账号标签（models.yaml model_info）。
# 2026-12-17 起账号 A 已移除，只保留账号 B（标签值 b）。
ACCOUNT_TAG_FIELD = "scnet_account"
# 账号 B 下有两把独立订阅 Key：Token Plan（DeepSeek）与免费额度包
# （SCNet-Max / GLM-5.3-Flash）。只按账号标签取 deployment 会把免费包的调用
# 算到已耗尽的 Token Plan 卡上（表现为「额度 100% 却仍在频繁调用」），
# 因此「上次调用」必须再按 Key 边界过滤（模型清单 tags 由网关 model_info.key_env 提供）。
KEY_ENV_FIELD = "key_env"
DEFAULT_KEY_ENV = {
    "scnet_token_plan": "SCNET_TOKEN_PLAN_API_KEY_2",
    "scnet": "SCNET_API_KEY_2",
}


def _account(instance):
    """卡选项 account（a/b；空值 = 默认账号 b）。"""
    options = (instance or {}).get("options") or {}
    return scnet_scrape.normalize_account(options.get("account"))


def _account_label(account):
    return f"账号 {account.upper()}"


def _unsynced_notice(account):
    spec = scnet_scrape.account_spec(account)
    if spec["capture"]:
        return (f"在浏览器登录账号 {account.upper()} 的 www.scnet.cn 后点「立即更新」触发抓取；"
                "若登录态失效会自动同步一次 Cookie"
                f"（或手动导入：{scnet_scrape.import_hint(account)}）")
    return (f"先手动导入账号 {account.upper()} 的控制台 Cookie（"
            + scnet_scrape.import_hint(account) + "），"
            "再点「立即更新」")


def _instance_key_env(instance, adapter_type):
    """该卡片对应的网关 Key 环境变量名（显式 key_env > 类型默认）。"""
    options = (instance or {}).get("options") or {}
    explicit = str(options.get("key_env") or "").strip()
    if explicit:
        return explicit
    itype = str((instance or {}).get("type") or adapter_type or "")
    return DEFAULT_KEY_ENV.get(itype)


def _direct_activity(adapter_type, models=()):
    """客户端直连/经代理调用 SCNet 的最近一次（按卡片边界过滤）。

    SCNet 消耗不只走 LiteLLM 网关：opencode / pi / Kimi Code / ZCode / cc-switch
    代理等客户端都直连 `api.scnet.cn/api/llm/...`。只读网关会漏掉这些真实调用。
    两套额度共用同一 host，必须按模型清单（Token Plan=`Auto`；API=SCNet-Max 等
    资源包模型）与 provider 名/前缀区分，避免把另一张卡的调用算进来。
    """
    if adapter_type == "scnet_token_plan":
        names = TOKEN_PLAN_PROVIDER_NAMES
        model_hints = TOKEN_PLAN_MODEL_HINTS
        card = "Token Plan"
    elif adapter_type == "scnet":
        names = API_PROVIDER_NAMES
        model_hints = tuple(models) or API_MODEL_HINTS
        card = "免费额度/按量"
    else:
        return None, None
    candidates = client_activity_for_host(
        SCNET_HOSTS, models=model_hints, name_patterns=names)
    if not candidates:
        return None, None
    at, label = max(candidates, key=lambda item: item[0])
    return at, f"{label}（SCNet {card} 直连归因）"


def _gateway_activity(account, instance=None, adapter_type=None, models=()):
    """「上次调用」：LiteLLM 网关 + 客户端直连/代理日志取最新，按卡片边界区分。

    网关侧优先按 `model_info.key_env` 精确到订阅 Key（Token Plan 与免费额度包是
    两套独立额度）；旧库还没打 key_env 标签时再回退到账号标签，最后才沿用
    按 host 的旧行为（仅限保留账号 b）。直连侧见 `_direct_activity`。
    """
    candidates = []
    key_tags = litellm_activity.deployment_ids_by_tag(KEY_ENV_FIELD)
    if key_tags:
        key_env = _instance_key_env(instance, adapter_type)
        ids = key_tags.get(key_env) or ()
        if ids:
            gateway = litellm_activity.last_activity("scnet", model_ids=ids)
            if gateway:
                candidates.append((gateway,
                                   f"LiteLLM Gateway SpendLogs（SCNet {_account_label(account)} / "
                                   f"{key_env} 部署）"))
    else:
        tags = litellm_activity.deployment_ids_by_tag(ACCOUNT_TAG_FIELD)
        if tags:
            ids = tags.get(account) or ()
            if ids:
                gateway = litellm_activity.last_activity("scnet", model_ids=ids)
                if gateway:
                    candidates.append((gateway,
                                       f"LiteLLM Gateway SpendLogs（SCNet {_account_label(account)}部署）"))
        elif account == scnet_scrape.DEFAULT_ACCOUNT:
            gateway = litellm_activity.last_activity("scnet")
            if gateway:
                candidates.append((gateway, "LiteLLM Gateway SpendLogs（SCNet 部署）"))
    direct, direct_source = _direct_activity(adapter_type, models)
    if direct:
        candidates.append((direct, direct_source))
    if not candidates:
        return None, None
    return max(candidates, key=lambda item: item[0])


def _epoch_of(value):
    """控制台时间（'YYYY-MM-DD HH:MM:SS' / ISO）→ epoch ms（北京时区）。

    控制台时间是北京本地时间（实测 currentTime 与墙钟一致）；不能走
    epoch_ms 的 naive=UTC 默认，否则 resetAt/planPeriod 会偏 8 小时。
    """
    text = str(value or "").replace("T", " ").strip()
    if not text:
        return None
    try:
        parsed = dt.datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")
        return int(parsed.replace(tzinfo=_SH_TZ).timestamp() * 1000)
    except ValueError:
        return epoch_ms(text)


def _snapshot_extras(cache, basis, account=None):
    fetched_at = int(cache.get("fetchedAt") or now_ms())
    extras = {"snapshotSource": "SCNet 控制台（浏览器 Cookie 直连）",
              "snapshotAt": fetched_at,
              "scnetAccount": account or cache.get("account") or scnet_scrape.DEFAULT_ACCOUNT,
              "snapshotBrowser": cache.get("browser")}
    if now_ms() - fetched_at > STALE_MS:
        extras["snapshotStale"] = True
    if cache.get("lastError"):
        extras["lastScrapeError"] = cache["lastError"]
        bridge_state = cache.get("lastBridgeState")
        if bridge_state:
            extras["lastScrapeBridgeState"] = bridge_state
    extras["consumptionSemantics"] = (
        "消耗/剩余为 SCNet 控制台官方准确值（含不走网关的调用）；"
        "消耗百分比的分母只计当前仍有余量的套餐包（已耗尽的包不再留分母）；"
        "「上次调用」按 LiteLLM 网关 SpendLogs + 客户端直连/代理日志归因，"
        "并按卡片边界区分 Token Plan 与免费额度/按量")
    extras["snapshotBasis"] = basis
    return extras


class ScnetTokenPlanAdapter(BaseAdapter):
    """SCNet Token Plan：套餐 Credits 用量（官方准确值）。"""

    type_id = "scnet_token_plan"

    def fetch(self, instance):
        start = now_ms()
        account = _account(instance)
        cache = scnet_scrape.load_plan_cache(account)
        if not cache or not cache.get("instances"):
            extras = {"scnetAccount": account,
                      "apiNotice": "SCNet 控制台数据尚未同步：" + _unsynced_notice(account)}
            if cache and cache.get("lastError"):
                extras["lastScrapeError"] = cache["lastError"]
            return Result(ok=False, status="error", error="SCNet 控制台数据尚未同步",
                          extras=extras, fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "控制台抓取缓存缺失"})
        instances = [item for item in cache.get("instances") or []
                     if isinstance(item, dict) and item.get("status") == "enable"]
        if not instances:
            return Result(ok=True, status="unsubscribed",
                          extras={**_snapshot_extras(cache, "tokenplan/list", account),
                                  "apiNotice": "SCNet 控制台显示当前账号没有启用的 Token Plan"},
                          fetched_at=int(cache.get("fetchedAt") or start),
                          latency_ms=now_ms() - start,
                          quality={"level": "official_client_snapshot",
                                   "confidence": "high",
                                   "basis": "SCNet 控制台（无启用套餐）"})
        windows = []
        extras = _snapshot_extras(cache, "tokenplan/list", account)
        catalog = cache.get("catalog") or []
        for item in instances:
            total = num(item.get("totalAmount"))
            used = num(item.get("usedAmount"))
            expire = _epoch_of(item.get("maxExpireTime"))
            valid = _epoch_of(item.get("minValidTime"))
            if total is None or used is None:
                continue
            remaining = max(0.0, total - used)
            percent = round(used / total * 100.0, 2) if total else None
            window = make_window("scnet_tp_credits", "套餐额度",
                                 used=used, limit=total, unit="Credits",
                                 percent=percent, remaining=remaining,
                                 reset_at=expire, subscribe_at=valid)
            # 条形图左侧标签列固定 4em，含字距后"套餐额度"会被省略成"套餐额…"；
            # 环形主图仍用完整 label，这里只给紧凑行一个两字短名。
            window["shortLabel"] = "套餐"
            # 已耗尽的包不再参与卡片百分比（口径见 ScnetApiAdapter 注释与
            # tm/scheduler._window_pool）：同一账号可能有多个并行套餐，
            # 历史包保持 100% 会把整卡的"已用%"顶死。
            window["packageExhausted"] = remaining <= 0
            window["quotaSemantics"] = (
                "SCNet Token Plan 套餐 Credits（官方准确值；1 Credit = 1000 tokens）")
            # 套餐标识：同一账号可同时持有多个并行套餐（不同 resourceId），
            # 彼此额度独立。网关侧据此判断"还有别的套餐有余额 → 源可用"。
            window["packageId"] = str(item.get("resourceId") or "")
            code = str(item.get("resourceId") or "")
            definition = next((d for d in catalog
                               if isinstance(d, dict) and d.get("code") == code), None)
            request_limit = None
            if definition:
                request = (definition.get("request") or [{}])[0]
                request_limit = num(request.get("limit"))
                window["packageModels"] = str(definition.get("models") or "")
            if request_limit is not None:
                extras["requestLimitPerMonth"] = request_limit
            windows.append(window)
        extras["creditSemantics"] = "1 Credit = 1000 tokens（官方换算）"
        if windows:
            first = instances[0]
            extras["planPeriod"] = {"startedAt": _epoch_of(first.get("minValidTime")),
                                    "endsAt": _epoch_of(first.get("maxExpireTime")),
                                    "source": "SCNet Token Plan 套餐"}
            extras["planSpec"] = str(first.get("name") or first.get("resourceId") or "")
        gateway, activity_source = _gateway_activity(
            account, instance=instance, adapter_type=self.type_id)
        attach_activity(extras, gateway, activity_source)
        return Result(ok=True, windows=windows, extras=extras, fetched_at=start,
                      latency_ms=now_ms() - start,
                      quality={"level": "official_client_snapshot",
                               "confidence": "high",
                               "basis": "SCNet 控制台 tokenplan/list"})


class ScnetApiAdapter(BaseAdapter):
    """SCNet 免费额度/按量资源包（官方准确值）。"""

    type_id = "scnet"

    def fetch(self, instance):
        start = now_ms()
        account = _account(instance)
        cache = scnet_scrape.load_api_cache(account)
        if not cache or not cache.get("resources"):
            extras = {"scnetAccount": account,
                      "apiNotice": "SCNet 控制台数据尚未同步：" + _unsynced_notice(account)}
            if cache and cache.get("lastError"):
                extras["lastScrapeError"] = cache["lastError"]
            return Result(ok=False, status="error", error="SCNet 控制台数据尚未同步",
                          extras=extras, fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none",
                                   "basis": "控制台抓取缓存缺失"})
        resources = [item for item in cache.get("resources") or []
                     if isinstance(item, dict)]
        extras = _snapshot_extras(cache, "resource/list/statistics", account)
        now = now_ms()
        # 配额包按 resourceId 逐模型独立（2026-12-14 用户确认）：
        # GLM-5.3-Flash 与 SCNet-Max 各有一套资源包，一个耗尽不影响另一个。
        # 必须逐模型出窗口，网关才能按 deployment 的上游模型精确封禁；把两个
        # 模型合成一个窗口会让"GLM 已耗尽、Max 还有余额"被判成整源可用，
        # 于是 GLM 请求静默落到付费余额（SCNet 免费额度用尽不报错）。
        #
        # 百分比口径（2026-12-14 用户指令）：分母只算当前仍有余量的资源包。
        # 已经消耗完的包（balance=0）不再把它的额度留在分母里，否则历史累计
        # 消耗会让"已用%"一直虚高、看不出当前包的余量。全部包都耗尽时退回
        # 全部资源包，这样"已用 100%"仍然成立。该口径现在按模型分别计算。
        by_model = {}
        per_model = {}
        packages = []
        for item in resources:
            resource_id = str(item.get("resourceId") or "unknown")
            purchase = num(item.get("purchaseCount")) or 0.0
            balance = num(item.get("balance")) or 0.0
            used = max(0.0, purchase - balance)
            expire = str(item.get("expireTime") or "")
            expire_ms = _epoch_of(expire)
            entry = per_model.setdefault(resource_id, {"tokens": 0.0, "packages": 0})
            entry["tokens"] += used
            entry["packages"] += 1
            packages.append({"model": resource_id, "purchaseTokens": purchase,
                             "remainingTokens": balance, "usedTokens": used,
                             "expireTime": expire,
                             "status": str(item.get("status") or "")})
            # 已到期 / 已禁用的包不可用：不能把过期余额算进"当前可用额度"，
            # 否则网关会以为还有免费额度，实际请求直接按量计费。
            # 仍然保留在 by_model 里（有效余额按 0 计）：全部包都过期时窗口
            # 必须显示"已用 100%"，否则源会从 feed 里消失，网关无法区分
            # "所有包已过期"与"探测失败"，会一直放行到付费余额。
            usable = (str(item.get("status") or "enable") == "enable"
                      and (expire_ms is None or expire_ms > now))
            by_model.setdefault(resource_id, []).append((item, usable))

        windows = []
        for model, entries in sorted(by_model.items()):
            active = [item for item, usable in entries
                      if usable and (num(item.get("balance")) or 0.0) > 0]
            pool = active or [item for item, _usable in entries]
            pool_limit = sum(num(item.get("purchaseCount")) or 0.0 for item in pool)
            usable_map = {id(item): usable for item, usable in entries}
            pool_balance = sum(
                (num(item.get("balance")) or 0.0)
                for item in pool if usable_map.get(id(item)))
            pool_used = max(0.0, pool_limit - pool_balance)
            if not pool_limit:
                continue
            if active:
                # 到期失效语义：仍有余量的包取最早到期时间（下一张失效的包）。
                expire = min((item.get("expireTime") for item in active
                              if item.get("expireTime")), default=None)
            else:
                # 全部耗尽时 pool 退回全部历史包，min 会拿到早已过期的日期
                # （实测 B 卡显示 12/20 到期）；多账号合并时前端取各实例
                # resetAt 最小值，会把 A 仍有效额度的到期日也盖掉。耗尽时
                # 改取最晚到期时间，仅作展示，不影响"已用 100%"语义。
                expire = max((item.get("expireTime") for item, _usable in entries
                              if item.get("expireTime")), default=None)
            window = make_window(
                "scnet_free_quota", f"{model} 免费额度",
                used=pool_used, limit=pool_limit, unit="tokens",
                percent=round(pool_used / pool_limit * 100.0, 2),
                remaining=pool_balance,
                reset_at=_epoch_of(expire))
            window["shortLabel"] = (
                "Max" if model == "SCNet-Max"
                else "GLM" if "GLM" in model else model)
            # 网关按 deployment 的上游模型过滤窗口（model 字段是资源包边界）。
            window["model"] = model
            # 同一模型的多个包是顺序消耗的同一份额度（不是并行套餐），
            # packageId 用模型名，保证活动检测/套餐分组的稳定标识。
            window["packageId"] = model
            # 免费额度包耗尽后 SCNet 不报错、直接转按量计费（用户实测）：
            # 网关据此在剩余额度低于留底阈值时提前封禁。
            window["overage"] = "paid"
            # 包到期失效，不是周期重置：网关不得把到期时间当成自动解封时刻。
            window["expiryOnly"] = True
            window["quotaSemantics"] = (
                "SCNet 免费额度包官方准确值（balance=剩余 tokens）；"
                "按上游模型独立核算（GLM-5.3-Flash / SCNet-Max 互不共享）；"
                "包到期失效，不重置；百分比分母仅含仍有余量的包")
            # 供前端/健康度把"整卡都耗尽"与"仅部分包耗尽"区分开
            window["packageExhausted"] = not active
            windows.append(window)
        extras["packages"] = packages
        # 逐模型已用（同模型多包合并；官方逐包明细放 extras.packages）
        usages = [{"model": model, "tokens": int(entry["tokens"]),
                   "period": "额度包（全部）"}
                  for model, entry in sorted(per_model.items(),
                                             key=lambda kv: -kv[1]["tokens"])]
        gateway, activity_source = _gateway_activity(
            account, instance=instance, adapter_type=self.type_id,
            models=tuple(sorted(by_model)))
        attach_activity(extras, gateway, activity_source)
        return Result(ok=True, windows=windows, usages=usages,
                      fetched_at=start, latency_ms=now_ms() - start,
                      extras=extras,
                      quality={"level": "official_client_snapshot",
                               "confidence": "high",
                               "basis": "SCNet 控制台 resource/list/statistics"})
