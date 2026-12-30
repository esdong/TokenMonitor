"""千问 AI 平台 Token Plan / 阿里云百炼 Token·Coding Plan 订阅额度。

用户实际订阅购自千问 AI 平台（platform.qianwenai.com），数据路径按优先级：

1. 千问平台抓取缓存（tm/qianwen_scrape.py 用浏览器 Cookie 直连平台控制台接口）
   —— 平台账号侧订阅的唯一可见途径，无需任何凭据；
2. 阿里云 AccessKey 签名调官方 GetSubscriptionStats —— 仅当订阅在阿里云账号
   名下（百炼控制台购买或已绑定）时有效；套餐 Key（sk-sp-）官方不支持查额度；
3. 「上次调用」按优先级归因：opencode 会话日志（providerID 精确到供应商）→
   LiteLLM 网关（按实际 api_base 归因）→ 其他客户端（pi / Kimi Code / ZCode /
   cc-switch 代理 / Codex / Orca，按各客户端配置的 baseURL 反查）→ 订阅 Key
   反查（千问平台 Key 出现在哪些客户端配置里）→ cc-switch 请求日志（按模型 ID）。

三条路径都没有数据时给出诚实的状态与可执行提示，绝不伪造额度数字。
"""
import datetime as dt
import hashlib
import hmac
import pathlib
import urllib.parse
import uuid

from tm import qianwen_scrape

from . import (BaseAdapter, Result, attach_activity, ccswitch_last_activity,
               client_activity_for_host, codex_session_activity, epoch_ms, fmt_error,
               gateway_key_activity, http_json, is_primary_key_env,
               make_window, now_ms, num, opencode_session_activity as _opencode_session_activity,
               subscription_key_activity)

DEFAULT_ENDPOINT = "https://modelstudio.cn-beijing.aliyuncs.com"
STATS_PATH = "/tokenplan/subscription/stats"
ACS_ACTION = "GetSubscriptionStats"
ACS_VERSION = "2026-02-10"
EMPTY_BODY_SHA256 = hashlib.sha256(b"").hexdigest()

# opencode（v2 存储）把每条 assistant 消息的 model.providerID 落进 session_message.data。
# 这是唯一"精确到供应商"的调用痕迹：cc-switch 的 proxy_request_logs 只记
# provider_id=_opencode_session，看不到上游；LiteLLM 只覆盖经网关的部署。
OPENCODE_DB = pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"
# opencode 供应商标识（cc-switch 卡里配置的"供应商标识"）
OPENCODE_PROVIDER_IDS = ("qianwenai-token-plan",)
# cc-switch 日志兜底用的模型 ID：必须是千问卡独有的，不能与其它来源重名
# （glm-5.3 同时存在于火山 Agent Plan 卡与 WorkBuddy，不可用于归因）
UNIQUE_MODEL_IDS = ("qwen4-max", "deepseek-v4.1-flash-1017")
# 千问 Token Plan 的推理端点：平台版（单段 `token-plan.maas.qianwenaiapi.com`，
# 也可能是带 region 的 `token-plan.<region>.maas...`）、阿里云端点（带 region 或不带）
# 以及 Coding Plan 端点（按量 `dashscope.aliyuncs.com` 不算，不能归入套餐）。
ALIYUN_PLAN_HOSTS = ("token-plan.*maas.qianwenaiapi.com",
                     "token-plan.*maas.aliyuncs.com",
                     "coding.dashscope.aliyuncs.com")


def opencode_session_activity(db_path=None, provider_ids=OPENCODE_PROVIDER_IDS):
    """opencode 会话日志里这些供应商最近一次真实调用的 epoch ms（无则 None）。

    只读 assistant 消息（用户消息不含 model 字段），按 providerID 精确归因；
    不读凭据、不写数据库，库不存在或结构不符时返回 None。
    实现已收敛到 sources.opencode_session_activity，这里保留同名入口供测试与调用方使用。
    """
    return _opencode_session_activity(db_path, provider_ids=provider_ids)


def ccswitch_activity(models=UNIQUE_MODEL_IDS, db_path=None):
    """cc-switch 请求日志里这些模型最近一次调用的 epoch ms（按模型 ID 兜底）。"""
    return ccswitch_last_activity(db_path, models=models)

SEAT_LABELS = {"essential": "Essential 套餐", "lite": "Lite 套餐",
               "standard": "标准套餐", "pro": "Pro 套餐", "max": "Max 套餐"}
# 常见签名错误给可操作提示，避免用户在密钥配置上来回试错
SIGN_HINTS = {
    "InvalidAccessKeyId.NotFound": "AccessKey ID 不存在或已禁用",
    "InvalidSignature": "Secret 不匹配（注意不要把 sk-sp- 套餐 Key 填进 Secret）",
    "SignatureDoesNotMatch": "Secret 不匹配",
}


def sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def acs3_sign(method, path, query, headers, access_key, secret_key):
    """ACS3-HMAC-SHA256 签名，返回 Authorization 头。

    headers 必须含 host 与全部 x-acs-* 签名头；canonical request 各段以 \n 连接：
    Method / CanonicalURI / CanonicalQueryString / CanonicalHeaders / SignedHeaders / PayloadHash。
    """
    signed_headers = sorted(headers)
    canonical_headers = "".join(
        f"{name}:{str(headers[name]).strip()}\n" for name in signed_headers)
    canonical_request = "\n".join([method, path, query, canonical_headers,
                                   ";".join(signed_headers),
                                   str(headers.get("x-acs-content-sha256", ""))])
    string_to_sign = "ACS3-HMAC-SHA256\n" + sha256_hex(canonical_request)
    signature = hmac.new(secret_key.encode("utf-8"), string_to_sign.encode("utf-8"),
                         hashlib.sha256).hexdigest()
    return (f"ACS3-HMAC-SHA256 Credential={access_key},"
            f"SignedHeaders={';'.join(signed_headers)},Signature={signature}")


def sign_stats_request(endpoint, access_key, secret_key):
    """构造 GetSubscriptionStats 请求：返回 (url, headers)。"""
    acs_date = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sign_headers = {
        "host": urllib.parse.urlsplit(endpoint).netloc,
        "x-acs-action": ACS_ACTION,
        "x-acs-version": ACS_VERSION,
        "x-acs-date": acs_date,
        "x-acs-signature-nonce": uuid.uuid4().hex,
        "x-acs-content-sha256": EMPTY_BODY_SHA256,
    }
    headers = {**sign_headers,
               "Authorization": acs3_sign("GET", STATS_PATH, "", sign_headers,
                                          access_key, secret_key),
               "Accept": "application/json"}
    # host 头由 HTTP 客户端按 URL 自动附加，不显式发送
    return endpoint + STATS_PATH, {k: v for k, v in headers.items() if k != "host"}


class AliyunCodingAdapter(BaseAdapter):
    type_id = "aliyun_coding"

    @staticmethod
    def _empty_notice(payload):
        """官方接口无席位时的提示：区分「完全没数据」与「有数据结构但席位为空」。"""
        if not payload:
            return ("官方接口正常，但该阿里云账号名下没有 Token Plan 席位。"
                    "若订阅购自千问 AI 平台（platform.qianwenai.com），属正常——"
                    "额度以平台同步为准，无需 AccessKey；若购自百炼控制台，"
                    "请在平台核对是否已绑定此阿里云账号")
        return "当前阿里云账号没有 Coding Plan / Token Plan 套餐订阅"

    @staticmethod
    def _gateway_activity(instance=None):
        """最近一次真实调用：默认 Key 额外合并本机客户端日志，第二把 Key 只认 Key 精确路径。

        - 网关：按实例 options.key_env 的 LiteLLM 部署 key_env 标签过滤（缺标签 fail-closed）；
        - 订阅 Key：按 plan_key 值精确反查客户端配置与日志，两把 Key 互不混入；
        - opencode/Codex/cc-switch 等无 Key 维度的本机日志与无 Key 时的 host 级归因，
          只归默认 Key 实例（第二把 Key 账号不能借用默认账号的本机痕迹）。
        """
        options = (instance or {}).get("options", {}) or {}
        creds = (instance or {}).get("credentials", {}) or {}
        plan_key = (creds.get("plan_key") or "").strip()
        primary = is_primary_key_env(instance)
        candidates = []
        if primary:
            try:
                session = opencode_session_activity(options.get("opencode_db"))
                if session:
                    candidates.append((session, "opencode 会话日志（providerID=qianwenai-token-plan）"))
            except Exception:  # noqa: BLE001 会话库不可用不影响额度查询
                pass
            try:
                codex = codex_session_activity(host_patterns=ALIYUN_PLAN_HOSTS)
                if codex:
                    candidates.append((codex, "Codex 会话日志（config.toml 指向 Token Plan）"))
            except Exception:  # noqa: BLE001
                pass
        try:
            gateway = gateway_key_activity("aliyun", instance)
            if gateway:
                candidates.append((gateway, "LiteLLM Gateway SpendLogs（千问 Token Plan 实际部署）"))
        except Exception:  # noqa: BLE001
            pass
        if not plan_key and primary:
            try:
                for at, label in client_activity_for_host(ALIYUN_PLAN_HOSTS):
                    candidates.append((at, label))
            except Exception:  # noqa: BLE001 客户端日志不可读不影响额度查询
                pass
        if plan_key:
            try:
                for at, label in subscription_key_activity(
                        plan_key, host_patterns=ALIYUN_PLAN_HOSTS):
                    candidates.append((at, label))
            except Exception:  # noqa: BLE001
                pass
        if primary:
            try:
                proxied = ccswitch_activity()
                if proxied:
                    candidates.append((proxied, "cc-switch 请求日志（按千问独有模型 ID 归因）"))
            except Exception:  # noqa: BLE001
                pass
        if not candidates:
            return None, None
        return max(candidates, key=lambda item: item[0])

    @classmethod
    def _activity_extras(cls, instance=None):
        activity, source = cls._gateway_activity(instance)
        return attach_activity({}, activity, source)

    def fetch(self, instance):
        start = now_ms()
        creds = instance.get("credentials", {}) or {}
        access_key = (creds.get("access_key") or "").strip()
        secret_key = (creds.get("secret_key") or "").strip()
        plan_key = (creds.get("plan_key") or "").strip()
        primary = is_primary_key_env(instance)
        activity_extras = self._activity_extras(instance)

        # 1) 订阅在阿里云账号名下时，官方 AccessKey 路径最精确（official_api_exact）
        official_notice = None
        official_error = None
        if access_key and secret_key:
            official = self._fetch_official(instance, start)
            if official.windows:
                official.extras.update(activity_extras)
                return official
            if official.ok:
                official_notice = (official.extras or {}).get("apiNotice")
            else:
                official_error = official

        # 2) 千问 AI 平台抓取缓存（平台账号侧订阅的实际路径）。
        #    平台控制台登录态只有一份，只归默认 Key 实例；第二把 Key 实例不得借用。
        cache = qianwen_scrape.load_cache() if primary else None
        plan = qianwen_scrape.parse_plan(cache) if cache else None
        if plan:
            result = self._result_from_plan(plan, cache, start)
            if result is not None:
                result.extras.update(activity_extras)
                return result

        # 3) 官方接口硬错误（签名/权限等）且无平台数据、无套餐 Key：按错误展示
        if official_error is not None and not plan_key:
            official_error.extras.update(activity_extras)
            return official_error

        # 4) 没有任何额度数据：诚实说明每条路径的状态
        return self._fallback(start, plan_key=plan_key,
                              has_ak=bool(access_key and secret_key),
                              official_notice=official_notice
                              or (official_error.error if official_error else None),
                              cache=cache, activity_extras=activity_extras,
                              is_primary=primary)

    # ---- 路径 1：阿里云官方 GetSubscriptionStats（AccessKey 签名） ----------

    def _fetch_official(self, instance, start):
        creds = instance.get("credentials", {}) or {}
        access_key = (creds.get("access_key") or "").strip()
        secret_key = (creds.get("secret_key") or "").strip()
        opts = instance.get("options", {}) or {}
        endpoint = str(opts.get("endpoint") or "").strip().rstrip("/") or DEFAULT_ENDPOINT
        url, headers = sign_stats_request(endpoint, access_key, secret_key)
        try:
            data, raw = http_json("GET", url, headers=headers, timeout=15)
        except Exception as exc:  # noqa: BLE001
            return Result(error=fmt_error(exc), fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "unavailable"})
        latency = now_ms() - start
        if not isinstance(data, dict):
            return Result(error="订阅额度接口返回非 JSON 对象", raw_text=raw,
                          fetched_at=start, latency_ms=latency)
        if data.get("Success") is not True:
            code = str(data.get("Code") or "").strip()
            message = str(data.get("Message") or code or "调用失败").strip()
            hint = SIGN_HINTS.get(code)
            error = f"订阅额度查询失败: {message}"
            if hint and hint not in error:
                error += f"；{hint}"
            return Result(error=error, raw=data, raw_text=raw,
                          fetched_at=start, latency_ms=latency)
        payload = data.get("Data") if isinstance(data.get("Data"), dict) else {}
        items = [item for item in payload.get("Items") or [] if isinstance(item, dict)]
        if not items:
            return Result(ok=True, status="unsubscribed",
                          extras={"apiNotice": self._empty_notice(payload)},
                          raw=data, raw_text=raw, fetched_at=start, latency_ms=latency,
                          quality={"level": "official_api_exact", "confidence": "high",
                                   "basis": "阿里云 GetSubscriptionStats（无有效席位）"})
        windows = []
        for item in items:
            seat = str(item.get("SeatType") or "standard").strip().lower()
            total = num(item.get("SeatCredits"))
            remaining = num(item.get("SeatRemainingCredits"))
            used = None
            if total is not None and remaining is not None:
                used = total - remaining
            window = make_window(
                f"aliyun_credits_{seat}", SEAT_LABELS.get(seat, f"{seat} 套餐"),
                used=used, limit=total, unit="credits", remaining=remaining,
                reset_at=epoch_ms(item.get("SeatRefreshTime")),
                subscribe_at=epoch_ms(payload.get("SubscriptionStartTime")),
            )
            window["quotaSemantics"] = ("套餐积分（Credits），非 token；官方只给总量与本周期剩余，"
                                        "已用为两者差值")
            windows.append(window)
        windows.sort(key=lambda w: (w.get("resetAt") or 0))   # 最先重置的窗口进环形主图
        extras = {"planPeriod": {"endsAt": epoch_ms(payload.get("SubscriptionEndTime")),
                                 "startedAt": epoch_ms(payload.get("SubscriptionStartTime")),
                                 "source": "订阅接口"}}
        return Result(ok=True, windows=windows, extras=extras, raw=data, raw_text=raw,
                      fetched_at=start, latency_ms=latency,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": "阿里云 Model Studio GetSubscriptionStats"})

    # ---- 路径 2：千问平台抓取缓存 ------------------------------------------

    def _result_from_plan(self, plan, cache, start):
        fetched_at = int(cache.get("fetchedAt") or start)
        extras = {"snapshotSource": "千问 AI 平台控制台（浏览器 Cookie 直连）",
                  "snapshotAt": fetched_at,
                  "snapshotBrowser": cache.get("browser")}
        if now_ms() - fetched_at > qianwen_scrape.STALE_MS:
            extras["snapshotStale"] = True
        # 上次抓取失败时把 WebBridge 的故障形态带出来：用户才知道是"去开浏览器"
        # 还是"等自动重启 daemon"，而不是只看到一句泛化的失败文案。
        if cache.get("lastError"):
            extras["lastScrapeError"] = cache["lastError"]
            bridge_state = cache.get("lastBridgeState")
            if bridge_state:
                extras["lastScrapeBridgeState"] = bridge_state
        if plan.get("start_ms") or plan.get("end_ms"):
            extras["planPeriod"] = {"startedAt": plan.get("start_ms"),
                                    "endsAt": plan.get("end_ms"),
                                    "source": "千问平台订阅"}
        if plan.get("spec"):
            extras["planSpec"] = SEAT_LABELS.get(plan["spec"], plan["spec"])
        if plan.get("remaining_days") is not None:
            extras["remainingDays"] = plan["remaining_days"]
        if plan.get("auto_renew") is not None:
            extras["autoRenew"] = plan["auto_renew"]
        if plan.get("errors"):
            extras["snapshotWarnings"] = plan["errors"]
        if plan.get("subscribed") is False:
            return Result(ok=True, status="unsubscribed",
                          extras={**extras,
                                  "apiNotice": "千问 AI 平台显示当前账号没有 Token Plan 订阅"
                                               "（若刚购买，点「立即更新」重新同步）"},
                          fetched_at=fetched_at, latency_ms=now_ms() - start,
                          quality={"level": "official_client_snapshot",
                                   "confidence": "high",
                                   "basis": "千问 AI 平台控制台（无订阅）"})
        windows = []
        quota = plan.get("quota") or {}
        for key, label, quota_key in (("week", "7天", "weekly"),
                                      ("month", "本月", "monthly")):
            period = plan.get(key) or {}
            percent = period.get("percent")
            if percent is None:
                continue
            limit = quota.get(quota_key)
            used = round(limit * percent / 100, 2) if limit else None
            window = make_window(f"qianwen_{key}", label, used=used, limit=limit,
                                 unit="credits", percent=percent,
                                 reset_at=period.get("reset_ms"),
                                 subscribe_at=plan.get("start_ms"))
            window["quotaSemantics"] = ("千问 AI 平台 Token Plan 周期额度（Credits），"
                                        "百分比为平台官方口径")
            # 平台网页端展示的是「剩余量 xx.x%」；已用比例可能小到 0.00x%，
            # 取整后会被读成 0%。这里附带精确剩余百分比，供界面按网页端口径显示。
            window["remainingPercent"] = round(100 - percent, 4)
            # 条形图左侧标签列宽度只有 4em，统一两字行名（"本月"），完整语义在 quotaSemantics
            if key == "month":
                window["shortLabel"] = "本月"
            windows.append(window)
        if quota.get("five_hour") and plan.get("five_hour"):
            # 5 小时窗口必须有真实用量百分比才展示：平台 usage 接口目前只返回
            # per1MonthPercentage，five_hour 只是 quota-config 里的额度上限，
            # 没有用量数据时绝不显示"参考不足"的占位窗口。
            period = plan["five_hour"]
            limit = quota["five_hour"]
            percent = period.get("percent")
            used = round(limit * percent / 100, 2) if percent is not None and limit else None
            window = make_window("qianwen_five_hour", "5小时", used=used, limit=limit,
                                 unit="credits", percent=percent,
                                 reset_at=period.get("reset_ms"),
                                 subscribe_at=plan.get("start_ms"))
            window["quotaSemantics"] = ("千问 AI 平台 Token Plan 周期额度（Credits），"
                                        "百分比为平台官方口径")
            windows.append(window)
        for group in plan.get("groups") or []:
            total = group.get("credits_total")
            remaining = group.get("credits_remaining")
            if total is None and remaining is None:
                continue
            used = (total - remaining
                    if total is not None and remaining is not None else None)
            spec = group.get("spec") or "default"
            windows.append(make_window(
                f"qianwen_credits_{spec}", SEAT_LABELS.get(spec, f"{spec} 套餐"),
                used=used, limit=total, unit="credits", remaining=remaining,
                subscribe_at=plan.get("start_ms")))
        if not windows and plan.get("subscribed") is not True:
            return None     # 什么都没解析出来，交给兜底逻辑
        windows.sort(key=lambda w: (w.get("resetAt") is None, w.get("resetAt") or 0))
        if not windows:
            extras["apiNotice"] = "平台订阅有效，用量窗口待下一次抓取补充"
        return Result(ok=True, windows=windows, extras=extras,
                      fetched_at=fetched_at, latency_ms=now_ms() - start,
                      quality={"level": "official_client_snapshot",
                               "confidence": "high",
                               "basis": "千问 AI 平台控制台接口（cs-data.qianwenai.com）"})

    # ---- 兜底：没有任何额度数据 ---------------------------------------------

    def _fallback(self, start, *, plan_key, has_ak, official_notice, cache,
                  activity_extras, is_primary=True):
        extras = dict(activity_extras)
        notices = []
        if official_notice:
            notices.append(official_notice)
        last_error = (cache or {}).get("lastError") if is_primary else None
        if not is_primary:
            notices.append("第二把 Key 实例不读取千问平台控制台登录态（只归默认 Key 实例）；"
                           "请配置阿里云 AccessKey 走官方 GetSubscriptionStats 查额度")
        elif last_error:
            notices.append(f"千问平台抓取失败：{last_error}")
        else:
            notices.append("千问平台额度尚未同步：服务端会在登录态可用后自动直连抓取，"
                           "点「立即更新」可立即触发；若登录态失效，会在浏览器后台同步一次 Cookie")
        if not (plan_key or has_ak):
            notices.append("填写套餐 Key（sk-sp-）可显示「上次调用」；"
                           "额度同步本身不需要凭据")
        extras["apiNotice"] = "；".join(notices)
        if plan_key:
            # sk-sp- 只随套餐发放——手里有 Key 就说明有订阅，只是额度还没同步到
            extras["subscriptionUnknown"] = True
            return Result(ok=True, status="partial", extras=extras,
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none"})
        if has_ak and official_notice:
            if last_error:
                # AccessKey 说没席位、平台又没抓成——订阅状态未知，如实标注
                extras["subscriptionUnknown"] = True
                return Result(ok=True, status="partial", extras=extras,
                              fetched_at=start, latency_ms=now_ms() - start,
                              quality={"level": "unavailable", "confidence": "none"})
            # AccessKey 路径已给出确定结论（该阿里云账号无席位）
            return Result(ok=True, status="unsubscribed", extras=extras,
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "official_api_exact", "confidence": "high",
                                   "basis": "阿里云 GetSubscriptionStats（无有效席位）"})
        return Result(ok=True, status="unconfigured", extras=extras,
                      fetched_at=start, latency_ms=now_ms() - start,
                      quality={"level": "unavailable", "confidence": "none"})
