"""MiniMax Code（M Plan 额度）与 MiniMax 开放平台（按量账户）适配器。

两个数据源，按"稳定性优先"回退：

1. 订阅 Key（官方文档接口，默认路径）
   GET {base}/v1/token_plan/remains     Authorization: Bearer <订阅 Key>
   订阅 Key 是稳定凭据：不会过期、不需要唤起浏览器重新登录，
   填一次就能长期无感刷新（每轮轮询直接用它查额度）。

2. 本机 MiniMax Code 登录态（兜底 + 附加信息来源）
   读 %USERPROFILE%\\.minimax\\auth\\prod\\<region>\\mcode-public\\auth.json 里的 OAuth token，
   再调 agent-backend：会员信息（档位 / 到期 / 积分）+ 套餐额度窗口。
   这套接口没写进公开文档，而且 OAuth token 会过期、过期后要靠前端浏览器
   重新登录，所以只在没填订阅 Key（或 Key 失效）时接管额度；
   它的会员信息接口是档位 / 积分 / 到期的唯一来源，取不到就静默少显示几项。

3. 开放平台按量账户（普通 API Key）
   GET {base}/account/query_balance     Authorization: Bearer <API Key>

四个必须记住的语义（照抄会算错，官方 payload 实测）：

- MiniMax 可能在 HTTP 200 里返回失败，真实状态在 base_resp.status_code；
  只看 HTTP 码会把"Key 被拒"当成成功，卡片显示一片 0%。
- 额度百分比只有"剩余"字段 current_*_remaining_percent 可信；
  current_*_usage_count / current_*_total_count 在 general 上恒为 0，
  拿它们相除会得到 0%，看起来像"完全没消耗"。已用% = 100 - remaining_percent。
- current_*_status == 3 表示该窗口不限量；当成 0% 画条会被读成"额度充足"。
- 时间戳是毫秒（当秒用会落到 58000 年）。
"""
import hashlib
import json
import os
import sqlite3
import time
import urllib.parse

from . import (BaseAdapter, Result, TtlCache, attach_activity, fmt_error,
               gateway_key_activity, http_json, is_primary_key_env, make_balance,
               make_percent_window, now_ms, num, subscription_key_activity)

# agent-backend：MiniMax Code 客户端自己用的那套（会员 / 额度）
AGENT_HOSTS = {"cn": "https://agent.minimaxi.com", "en": "https://agent.minimax.io"}
# 订阅额度接口（官方文档示例用的 www 主机；api 主机响应同一套 JSON）
PLAN_HOSTS = {"cn": "https://www.minimaxi.com", "en": "https://www.minimax.io"}
# 按量账户余额接口
PAYG_HOSTS = {"cn": "https://api.minimaxi.com", "en": "https://api.minimax.io"}
# 本机登录态取额度用的 commerce 主机（与客户端保持一致）
COMMERCE_HOSTS = {"cn": "https://www.minimaxi.com", "en": "https://platform.minimax.io"}
# Starter/Coding 套餐的 API 主机：按量账户是 `api.minimaxi.com`（多一个 i），
# 两者是不同计费体系。归因只统计真正打到这些主机的调用（规则 142 补充）。
PLAN_ACTIVITY_HOSTS = ("api.minimax.cn", "api.minimax.io")
# LiteLLM models.yaml 里 MiniMax M Plan 部署的 model_info.source 标签
GATEWAY_SOURCE_TAG = "minimax-code"

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# 最近一次成功获取的会员积分（失败时继续展示上次值并标注同步时间）
CREDITS_CACHE_PATH = os.path.join(BASE_DIR, "data", "minimax_credits.json")

# MiniMax Code 本机 OAuth（mcode-public）：token 过期时用 refresh token 自动续期，
# 否则登录态超过 12h 后积分就会从卡片消失。端点/参数与客户端内置实现一致。
OAUTH_TOKEN_URLS = {
    "cn": "https://account.minimax.cn/oauth2/token",
    "en": "https://account.minimax.io/oauth2/token",
}
OAUTH_CLIENT_ID = "mcode-public"
OAUTH_SCOPE = "agent.default"
OAUTH_AUDIENCE = "agent-backend"
TOKEN_REFRESH_SKEW_MS = 5 * 60_000
AUTH_LOCK_DIR_SUFFIX = ".lock"
AUTH_LOCK_STALE_S = 90
AUTH_LOCK_WAIT_S = 2.0

# agent-backend 的签名盐与算法（MiniMax Code 客户端内置常量，不是用户凭据）。
# 允许通过环境变量 MINIMAX_SIGN_SECRET 覆盖，便于上游调整时无需改代码；
# 默认值仅用于保持与本机客户端兼容。
SIGN_SECRET = os.environ.get("MINIMAX_SIGN_SECRET", "I*7Cf%WZ#S&%1RlZJ&C2")

# (窗口 key, 标签, 剩余百分比字段, 状态字段, 结束时间字段)
WINDOW_SPECS = (
    ("interval", "5小时", "current_interval_remaining_percent", "current_interval_status", "end_time"),
    ("weekly", "7天", "current_weekly_remaining_percent", "current_weekly_status", "weekly_end_time"),
)

# 模型分类的中文标签；general = 文本模型（M3.1 Flash 走这条）
CATEGORY_LABELS = {"general": "文本", "video": "视频", "image": "图片", "audio": "声音"}

# 会员信息（档位 / 积分 / 到期）变化很慢，缓存起来别每轮都打四个请求：
# 否则一轮轮询的延迟被登录态接口拖到两秒，心跳里的"平均延迟"也会被拉高。
MEMBERSHIP_TTL_MS = 30 * 60_000
MEMBERSHIP_FAIL_TTL_MS = 5 * 60_000
_MEMBERSHIP_CACHE = TtlCache(clock=lambda: now_ms())


class MiniMaxAuthError(RuntimeError):
    """Key 无效 / 未订阅：属于账号状态，不是采集故障（不计入失败退避）。"""

    def __init__(self, message, status="unsubscribed"):
        super().__init__(message)
        self.status = status


def _md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _encode_uri_component(text):
    """等价于 JS 的 encodeURIComponent（默认 safe 字符集不同，签名会不匹配）。"""
    safe = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()"
    out = []
    for char in text:
        if char in safe:
            out.append(char)
        else:
            out.extend(f"%{byte:02X}" for byte in char.encode("utf-8"))
    return "".join(out)


def _tz_offset_seconds():
    """当前时区相对 UTC 的秒数（东八区 = 28800）。

    客户端用的是 JS 的 getTimezoneOffset()*-60：它返回"落后 UTC 的分钟数"，
    取负号后才是向东为正的秒数。time.timezone/altzone 也是向西为正，所以要取负。
    """
    west = time.altzone if (time.daylight and time.localtime().tm_isdst > 0) else time.timezone
    return -int(west)


def _client_query(now, user_id):
    """客户端附带的公共查询参数（签名覆盖的是 path+query，所以必须逐字一致）。"""
    return {
        "device_platform": "mcode", "biz_id": "3", "app_id": "3001", "version_code": "22201",
        "unix": str(now), "timezone_offset": str(_tz_offset_seconds()),
        "sys_language": "zh", "lang": "zh",
        "device_id": "0", "os_name": "win32", "browser_name": "mcode",
        "user_id": str(user_id or "0"), "client": "mcode",
    }


def _agent_request(method, path, token, region="cn", user_id=None, body=None):
    """调 agent-backend：URL 参数与签名都要跟客户端一致，否则 401。"""
    now = now_ms()
    query = urllib.parse.urlencode(_client_query(now, user_id))
    path_with_query = f"{path}?{query}"
    url = f"{AGENT_HOSTS.get(region, AGENT_HOSTS['cn'])}{path_with_query}"
    body_text = json.dumps(body, ensure_ascii=False, separators=(",", ":")) if body is not None else ""
    timestamp = now // 1000
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "MiniMaxCode",
        "Authorization": f"Bearer {token}",
        "x-timestamp": str(timestamp),
        "x-signature": _md5(f"{timestamp}{SIGN_SECRET}{body_text}"),
        "yy": _md5(f"{_encode_uri_component(path_with_query)}_{body_text}{_md5(str(now))}ooui"),
    }
    payload = body_text.encode("utf-8") if body_text else None
    try:
        data, raw = http_json(method, url, headers=headers, body=payload, timeout=20)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"客户端接口请求失败: {fmt_error(exc, limit=200)}") from None
    return data, raw


def _check_envelope(data, label="MiniMax"):
    """HTTP 200 不代表成功：真实状态在 base_resp.status_code。"""
    if not isinstance(data, dict):
        raise RuntimeError(f"{label} 响应不是 JSON 对象")
    base = data.get("base_resp")
    if not isinstance(base, dict):
        raise RuntimeError(f"{label} 响应缺少 base_resp（接口契约可能已变）")
    code = num(base.get("status_code"))
    if code is None:
        return  # 没有状态码就不下结论（成功失败都不猜）
    if int(code) == 0:
        return
    message = str(base.get("status_msg") or "").strip()
    detail = message or f"status_code {int(code)}"
    if code in (1004, 1008, 1024) or "not authorized" in message.lower() or "login fail" in message.lower():
        raise MiniMaxAuthError(f"{label}: {detail}")
    raise RuntimeError(f"{label}: {detail}")


def local_region():
    """本机 MiniMax Code 的区域（cn/en）；读不到就按 cn。"""
    path = os.path.join(os.path.expanduser("~"), ".minimax", "preferences", "mcode-region.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return "cn"
    regions = data.get("regions") if isinstance(data, dict) else None
    value = (regions or {}).get("prod") if isinstance(regions, dict) else None
    return str(value or "cn").strip().lower()


def local_auth_path(region=None):
    """本机 MiniMax Code 登录态文件路径；没有则返回 None。"""
    base = os.path.join(os.path.expanduser("~"), ".minimax", "auth", "prod")
    candidates = []
    if region:
        candidates.append(os.path.join(base, region, "mcode-public", "auth.json"))
    try:
        for name in sorted(os.listdir(base)):
            candidates.append(os.path.join(base, name, "mcode-public", "auth.json"))
    except OSError:
        pass
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def _auth_record(data):
    """从 auth.json 取第一条有效登录记录 → (记录键, 记录体, access token)。"""
    records = data.get("records") if isinstance(data, dict) else None
    if not isinstance(records, dict):
        return None, None, None
    for key, value in records.items():
        if isinstance(value, str) and value.strip():
            return key, value, value.strip()
        if isinstance(value, dict):
            for field in ("accessToken", "access_token", "token"):
                token = value.get(field)
                if isinstance(token, str) and token.strip():
                    return key, value, token.strip()
    return None, None, None


def _read_auth_file(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def local_token(region=None, *, refresh=False):
    """从登录态里取 access token；只读本机文件，不打印也不外传。

    refresh=True 时若 access token 已过期（或即将过期），用 refresh token 调
    OAuth 端点续期并原子写回；续期失败仍返回旧 token（调用方会 401，走缓存兜底）。
    """
    path = local_auth_path(region)
    if not path:
        return None
    data = _read_auth_file(path)
    if data is None:
        return None
    key, record, token = _auth_record(data)
    if not token:
        return None
    expires = num(record.get("expiresAtMs")) if isinstance(record, dict) else None
    if refresh and key is not None and expires is not None \
            and now_ms() >= expires - TOKEN_REFRESH_SKEW_MS:
        refreshed = _refresh_local_token(path, region)
        if refreshed:
            return refreshed
    return token


def _acquire_auth_lock(lock_dir):
    """与 MiniMax Code 客户端兼容的目录锁（proper-lockfile 用 mkdir 抢占）。"""
    deadline = time.time() + AUTH_LOCK_WAIT_S
    while True:
        try:
            os.mkdir(lock_dir)
            return True
        except FileExistsError:
            try:
                if time.time() - os.path.getmtime(lock_dir) > AUTH_LOCK_STALE_S:
                    os.rmdir(lock_dir)
                    continue
            except OSError:
                pass
            if time.time() >= deadline:
                return False
            time.sleep(0.1)
        except OSError:
            return False


def _release_auth_lock(lock_dir):
    try:
        os.rmdir(lock_dir)
    except OSError:
        pass


def _atomic_json_write(path, data):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _update_auth_state_expiry(auth_path, expires_at_ms):
    state_path = os.path.join(os.path.dirname(auth_path), "auth-state.json")
    state = _read_auth_file(state_path)
    if state is None:
        return
    state["expiresAtMs"] = int(expires_at_ms)
    _atomic_json_write(state_path, state)


def _refresh_local_token(auth_path, region):
    """用 refresh token 续期并写回登录态；失败返回 None（不抛异常、不打印 token）。"""
    lock_dir = auth_path + AUTH_LOCK_DIR_SUFFIX
    acquired = _acquire_auth_lock(lock_dir)
    try:
        # 拿到锁后重读：客户端可能已抢先刷新（避免重复消费一次性 refresh token）
        data = _read_auth_file(auth_path)
        if data is None:
            return None
        current_key, record, token = _auth_record(data)
        if not isinstance(record, dict) or current_key is None:
            return token
        expires = num(record.get("expiresAtMs"))
        if acquired and expires is not None and now_ms() < expires - TOKEN_REFRESH_SKEW_MS:
            return token
        if not acquired:
            return token if expires is not None and now_ms() < expires else None
        refresh_token = record.get("refreshToken") or record.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token.strip():
            return token
        endpoint = OAUTH_TOKEN_URLS.get(str(region or "cn").lower(), OAUTH_TOKEN_URLS["cn"])
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token.strip(),
            "client_id": OAUTH_CLIENT_ID,
            "scope": OAUTH_SCOPE,
            "audience": OAUTH_AUDIENCE,
        }).encode("utf-8")
        try:
            response, _raw = http_json(
                "POST", endpoint,
                headers={"Accept": "application/json",
                         "Content-Type": "application/x-www-form-urlencoded"},
                body=form, timeout=20)
        except Exception:  # noqa: BLE001 - 续期失败由缓存兜底；不把 token 写进日志
            return token
        access = response.get("access_token") if isinstance(response, dict) else None
        expires_in = num(response.get("expires_in")) if isinstance(response, dict) else None
        if not isinstance(access, str) or not access.strip() or not expires_in or expires_in <= 0:
            return token
        new_expires = now_ms() + int(expires_in * 1000)
        record["accessToken"] = access.strip()
        new_refresh = response.get("refresh_token")
        if isinstance(new_refresh, str) and new_refresh.strip():
            record["refreshToken"] = new_refresh.strip()
        token_type = response.get("token_type")
        if isinstance(token_type, str) and token_type.strip():
            record["tokenType"] = token_type.strip()
        scope = response.get("scope")
        if isinstance(scope, str) and scope.strip():
            record["scopes"] = scope.split()
        record["expiresAtMs"] = new_expires
        records = data.get("records")
        if not isinstance(records, dict):
            return token
        records[current_key] = record
        try:
            _atomic_json_write(auth_path, data)
            _update_auth_state_expiry(auth_path, new_expires)
        except OSError:
            return token
        return record["accessToken"]
    finally:
        if acquired:
            _release_auth_lock(lock_dir)


def _read_credits_cache():
    try:
        with open(CREDITS_CACHE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _load_credits_cache(region):
    record = _read_credits_cache().get(region)
    if not isinstance(record, dict) or not isinstance(record.get("credits"), dict):
        return None
    return record


def _save_credits_cache(region, extras):
    credits = extras.get("credits") if isinstance(extras, dict) else None
    if not isinstance(credits, dict) or not credits:
        return
    record = {"credits": credits, "fetchedAt": now_ms()}
    for field in ("plan", "planPeriod"):
        if extras.get(field):
            record[field] = extras[field]
    data = _read_credits_cache()
    data[region] = record
    _atomic_json_write(CREDITS_CACHE_PATH, data)


def local_usage_activity():
    """MiniMax Code 本机最后一次真实调用时间（epoch ms）。

    读客户端自己的 token 用量表；表缺失或被占用时返回 None，不影响卡片其它数据。
    """
    path = os.path.join(os.path.expanduser("~"), ".minimax", "v2", "sqlite", "runtime-state.sqlite")
    if not os.path.isfile(path):
        return None
    uri = "file:" + path.replace("\\", "/") + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return None
    try:
        row = connection.execute(
            "SELECT MAX(ts) FROM local_runtime_token_usage").fetchone()
    except sqlite3.Error:
        return None
    finally:
        connection.close()
    if not row or row[0] is None:
        return None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return None


def gateway_activity(instance=None):
    """LiteLLM Gateway 上 MiniMax M Plan 部署的最近一次真实调用（epoch ms）。

    2026-12-21 用户反馈「minimax code 卡片的调用没有正确跟踪」：实际调用
    （pi / opencode 经 `litellm` provider 的 `plan/minimax-m4`、`plan/minimax-m3.1-flash`）
    走的是 LitellM 部署，SpendLogs 里 model_id 是 `plan-minimax-m4-minimax` 等、
    api_base 是 https://api.minimaxi.com/anthropic；旧逻辑只读本机表 + 按订阅 Key
    反查客户端配置，完全看不到网关这一路，卡片停在 12-14。

    多 Key 兼容：按实例 options.key_env 对应的网关部署 model_info.key_env 标签
    过滤（缺标签 fail-closed，不回退全量查询）。
    """
    return gateway_key_activity("minimax_code", instance)


def activity_for(subscription_key=None, instance=None):
    """最近一次消耗 Starter 套餐额度的真实调用（extras）。

    2026-12-04 用户反馈"页面没有正确跟踪 Starter 套餐的调用"：卡片此前只读
    MiniMax Code 客户端自己的 token 用量表（`local_runtime_token_usage`），而这把
    `sk-cp-` 订阅 Key 同时被 opencode / pi / Kimi Code / ZCode 配置使用——那些
    调用完全不在本机表里（实测 opencode 12-04 22:28 用 MiniMax-M4，卡片却停在
    12-02 17:42）。

    口径必须是"同一把订阅 Key"而不是"同一个 host"：按量账户走 `api.minimaxi.com`
    + 普通 API Key，属另一张卡（minimax_provider），绝不能算进来。因此用订阅 Key
    在各客户端配置里的出现位置反查 provider 键，再读各自的会话日志。
    2026-12-06 再补一道端点校验：只统计 baseURL 命中 PLAN_ACTIVITY_HOSTS 的
    provider——实测 ZCode 的 minimax provider 曾把订阅 Key 配到按量端点
    `api.minimaxi.com/anthropic`（模板默认值），这种调用不能算作套餐消耗。

    本机 token 用量表没有 Key 维度，只属于默认 Key 实例；第二把 Key 不借用。
    """
    candidates = []
    if is_primary_key_env(instance):
        local = local_usage_activity()
        if local:
            candidates.append((local, "MiniMax Code 本机 token 用量表"))
    if subscription_key:
        for at, label in subscription_key_activity(
                subscription_key, host_patterns=PLAN_ACTIVITY_HOSTS):
            candidates.append((at, label))
    gateway = gateway_activity(instance)
    if gateway:
        candidates.append((gateway, "LiteLLM Gateway SpendLogs（MiniMax M Plan 部署）"))
    if not candidates:
        return {}
    activity, _newest = max(candidates, key=lambda item: item[0])
    labels = []
    for _at, label in sorted(candidates, key=lambda item: -item[0]):
        if label not in labels:
            labels.append(label)
    extras = {}
    attach_activity(extras, activity, " / ".join(labels))
    return extras


def parse_remains(data):
    """解析 model_remains → (窗口列表, 不限量窗口列表, 出现的模型分类)。

    口径：已用% = 100 - 剩余%（剩余% 是唯一可信字段）；status==3 是不限量，
    不限量窗口不进窗口列表——进度条会把它画成 0%，读成"完全没消耗"。
    """
    entries = data.get("model_remains") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return [], [], []
    windows = []
    unlimited = []
    categories = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        model = str(entry.get("model_name") or "").strip()
        if not model:
            continue
        if model not in categories:
            categories.append(model)
        for key, label, remain_field, status_field, end_field in WINDOW_SPECS:
            remaining = num(entry.get(remain_field))
            if remaining is None:
                continue
            if num(entry.get(status_field)) == 3:
                unlimited.append((model, label))
                continue
            used = max(0.0, min(100.0, 100.0 - remaining))
            windows.append({
                "key": f"{model}_{key}", "model": model, "label": label,
                "percent": round(used, 2), "reset_at": entry.get(end_field),
            })
    return windows, unlimited, categories


def order_windows(windows, categories):
    """排序：文本分类优先、周期短的在前。

    标签只给"非主分类"加前缀（视频 5小时）：次要窗口的标签列是定宽的
    （实测 40px），"文本 5小时"会被截成"文本 5..."；主分类用"5小时"，
    与 Kimi 卡同列同宽，不会截断。
    """
    def rank(window):
        model = window["model"]
        primary = 0 if model == "general" else (1 if model == categories[0] else 2)
        period = 0 if window["key"].endswith("_interval") else 1
        return (primary, period)

    ordered = sorted(windows, key=rank)
    primary = "general" if "general" in categories else (categories[0] if categories else None)
    for window in ordered:
        if window["model"] != primary:
            window["label"] = f"{CATEGORY_LABELS.get(window['model'], window['model'])} {window['label']}"
    return ordered


def build_windows(windows):
    """转成项目统一的窗口结构（百分比口径：已用 x% / 共 100%）。"""
    out = []
    for window in windows:
        out.append(make_percent_window(
            window["key"], window["label"], float(window["percent"]),
            reset_at=window.get("reset_at")))
    return out


class MinimaxCodeAdapter(BaseAdapter):
    """MiniMax Code 账号的 M Plan 额度（5 小时 / 7 天窗口）+ 可用积分。

    取数优先级：订阅 Key → 本机登录态。

    订阅 Key 是稳定凭据：不会过期、不需要唤起浏览器重新登录，官方文档接口，
    填一次就长期无感刷新（每轮轮询直接用它查额度）。
    本机登录态是 OAuth token，会过期、过期后要靠前端浏览器重新登录，
    只作为兜底（没填 Key 时）以及附加信息来源（档位 / 积分 / 到期）——
    它取不到时静默降级，不影响额度本身。
    """

    type_id = "minimax_code"

    def _local_context(self, region):
        """本机登录态上下文：token + 账号标识（用户 ID / 工作区 / op group）。"""
        token = local_token(region, refresh=True)
        if not token:
            raise RuntimeError("未找到本机 MiniMax Code 登录态")
        identity, _raw = _agent_request("GET", "/v1/api/user/info", token, region)
        user_info = ((identity.get("data") or {}).get("userInfo")
                     or (identity.get("data") or {}).get("user_info") or {})
        user_id = user_info.get("realUserID") or user_info.get("real_user_id")

        workspace, _raw = _agent_request(
            "POST", "/matrix/api/v1/user/get_user_extra_info", token, region, user_id, body={})
        workspaces = workspace.get("workspaces") or (workspace.get("data") or {}).get("workspaces") or []
        context = {"token": token, "user_id": user_id, "workspace_id": None,
                   "op_group_id": None, "tier": None}
        for item in workspaces:
            if not isinstance(item, dict) or item.get("workspace_type") != 0:
                continue
            context["workspace_id"] = item.get("workspace_id")
            context["op_group_id"] = item.get("op_group_id")
            context["tier"] = item.get("token_plan_tier")
            break
        if context["workspace_id"] is None:
            raise RuntimeError("账号没有可用工作区")
        return context

    def _local_membership(self, region):
        """会员信息（档位 / 套餐到期 / 可用积分）：尽力而为，失败返回空字典。

        这些字段只有 agent-backend 给得到，订阅 Key 接口没有；
        取不到就少显示几项，不影响额度窗口。
        """
        try:
            context = self._local_context(region)
            body, _raw = _agent_request(
                "POST", "/matrix/api/v1/commerce/get_membership_info", context["token"], region,
                context["user_id"], body={"workspace_id": context["workspace_id"]})
        except Exception:  # noqa: BLE001 - 附加信息取不到不影响额度展示
            return {}
        # 会员字段在响应顶层（data 为空对象），data 只是兼容写法
        membership = dict(body.get("data") or {})
        for key, value in body.items():
            if key not in ("data", "base_resp"):
                membership.setdefault(key, value)
        extras = {}
        tier = membership.get("token_plan_tier") or context.get("tier")
        if tier:
            extras["plan"] = tier
        expires = num(membership.get("token_plan_expires_at"))
        if expires:
            extras["planPeriod"] = {"endsAt": int(expires)}
        credits = _credits(membership)
        if credits:
            extras["credits"] = credits
        return extras

    def _membership_extras(self, region, instance=None):
        """会员信息（带缓存）：按实例+区域隔离；命中成功缓存 30 分钟，失败/过期缓存 5 分钟。

        本机登录态失效（含 refresh 失败）时继续返回最近一次成功获取的积分，并标记
        creditsStale + creditsFetchedAt，卡片不会因为 OAuth 过期而整块消失积分。
        """
        ident = f"{(instance or {}).get('id') or ''}:{region}"

        def produce():
            try:
                extras = self._local_membership(region) or {}
            except Exception:  # noqa: BLE001 - 会员信息失败不应影响额度窗口
                extras = {}
            if extras.get("credits"):
                try:
                    _save_credits_cache(region, extras)
                except OSError:
                    pass
                return extras
            cached = _load_credits_cache(region)
            if not cached:
                return extras
            merged = {}
            for field in ("plan", "planPeriod"):
                if extras.get(field):
                    merged[field] = extras[field]
                elif cached.get(field):
                    merged[field] = cached[field]
            merged["credits"] = dict(cached["credits"])
            if cached.get("fetchedAt") is not None:
                merged["creditsFetchedAt"] = cached["fetchedAt"]
            merged["creditsStale"] = True
            return merged

        return _MEMBERSHIP_CACHE.get_or_set(
            ident,
            lambda value: MEMBERSHIP_FAIL_TTL_MS
            if (not value or value.get("creditsStale")) else MEMBERSHIP_TTL_MS,
            produce,
            cache_none=True,
        )

    def _fetch_local_quota(self, region):
        """本机登录态兜底取额度（客户端自己用的那套接口）。"""
        context = self._local_context(region)
        url = (f"{COMMERCE_HOSTS.get(region, COMMERCE_HOSTS['cn'])}"
               "/v1/api/openplatform/coding_plan/remains?business=Agent&device_platform=mcode")
        headers = {"Accept": "application/json", "Authorization": f"Bearer {context['token']}"}
        if context["op_group_id"]:
            headers["X-Group-Id"] = str(context["op_group_id"])
        data, raw = http_json("GET", url, headers=headers, timeout=20)
        _check_envelope(data, "MiniMax 套餐额度")
        return data, raw

    def _fetch_with_key(self, subscription_key, region):
        """订阅 Key 路径：官方文档接口。"""
        url = f"{PLAN_HOSTS.get(region, PLAN_HOSTS['cn'])}/v1/token_plan/remains"
        data, raw = http_json(
            "GET", url,
            headers={"Accept": "application/json", "Authorization": f"Bearer {subscription_key}"},
            timeout=20)
        _check_envelope(data, "MiniMax 订阅额度")
        return data, raw

    def fetch(self, instance):
        start = now_ms()
        creds = instance.get("credentials", {}) or {}
        opts = instance.get("options", {}) or {}
        subscription_key = (creds.get("subscription_key") or "").strip()
        primary = is_primary_key_env(instance)
        region_opt = (opts.get("region") or "").strip()
        region = "" if region_opt in ("", "auto") else region_opt
        region = region or local_region()
        errors = []

        if not subscription_key and (
                not primary or not local_auth_path(region)):
            return Result(ok=False, status="unconfigured",
                          error=("本机 MiniMax Code 登录态与本机额度只归默认 Key 实例；"
                                 "第二把 Key 实例请填写订阅 Key")
                          if not primary else
                          "未配置订阅 Key，且未检测到本机 MiniMax Code 登录态",
                          extras=activity_for(None, instance),
                          fetched_at=start, latency_ms=now_ms() - start)

        # 先算"上次调用"：即便本轮额度接口失败，卡片也应有最后一次真实调用时间。
        activity_extras = activity_for(subscription_key, instance)
        data = raw = None
        extras = {}
        # 1) 订阅 Key 优先：稳定凭据、官方接口，不会因登录态过期而失效。
        if subscription_key:
            try:
                data, raw = self._fetch_with_key(subscription_key, region)
                extras["source"] = "订阅 Key"
            except MiniMaxAuthError as exc:
                errors.append(f"订阅 Key: {exc}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"订阅 Key: {exc}")
        # 2) 兜底：本机登录态（默认 Key 实例且没填 Key，或 Key 失效时接管额度）。
        #    第二把 Key 的本机登录态属于别的账号，绝不能借用。
        if data is None and primary:
            try:
                data, raw = self._fetch_local_quota(region)
                extras["source"] = "本机 MiniMax Code 登录态"
            except MiniMaxAuthError as exc:
                errors.append(f"本机登录态: {exc}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"本机登录态: {exc}")
        if data is None:
            return Result(ok=False, error="；".join(errors) or "MiniMax 额度获取失败",
                          extras=activity_extras,
                          fetched_at=start, latency_ms=now_ms() - start)

        # 3) 附加信息（档位 / 积分 / 到期）：来自本机登录态，只归默认 Key 实例。
        #    这里再兜一层：附加信息是"锦上添花"，它的任何异常都不该带走额度窗口。
        if primary:
            try:
                extras.update(self._membership_extras(region, instance))
            except Exception:  # noqa: BLE001
                pass
        if data is None:
            return Result(ok=False, error="；".join(errors) or "MiniMax 额度获取失败",
                          extras=activity_extras,
                          fetched_at=start, latency_ms=now_ms() - start)

        windows, unlimited, categories = parse_remains(data)
        if not windows and not unlimited:
            return Result(ok=False, error="MiniMax 未返回可显示的额度窗口",
                          extras=activity_extras,
                          raw=data, raw_text=raw, fetched_at=start, latency_ms=now_ms() - start)
        ordered = order_windows(windows, categories)

        balances = []
        credits = extras.get("credits")
        if credits:
            balance = make_balance(
                "可用额度", credits.get("total"), "积分",
                [{"label": "已购", "amount": credits.get("purchased")},
                 {"label": "免费", "amount": credits.get("free")}])
            if extras.get("creditsStale"):
                balance["stale"] = True
                if extras.get("creditsFetchedAt") is not None:
                    balance["fetchedAt"] = extras["creditsFetchedAt"]
            balances.append(balance)
        extras["unlimitedWindows"] = [f"{CATEGORY_LABELS.get(model, model)} {label}"
                                      for model, label in unlimited]
        # 提示行只报主分类的不限量窗口：非主分类（如视频）在低档位整类都是
        # "不限量"，那其实是"本档位不含该模型"，报成不限量会误导。
        primary = "general" if "general" in categories else (categories[0] if categories else None)
        primary_unlimited = [label for model, label in unlimited if model == primary]
        notices = []
        if primary_unlimited:
            notices.append("不限量：" + "、".join(primary_unlimited))
        if extras.get("plan"):
            notices.append(f"档位 {extras['plan']}")
        extras["apiNotice"] = " · ".join(notices) if notices else None
        if extras.get("apiNotice") is None:
            extras.pop("apiNotice")

        # 本机表 + 各客户端按订阅 Key 反查的调用（含端点校验），取最新并写明来源
        extras.update(activity_extras)

        quality = {
            "level": "official_api_exact", "confidence": "high",
            "basis": "MiniMax 套餐额度接口（5 小时 / 7 天窗口，剩余百分比口径）"}
        return Result(ok=True, windows=build_windows(ordered), balances=balances,
                      extras=extras, raw=data, raw_text=raw,
                      fetched_at=start, latency_ms=now_ms() - start,
                      quality=quality)


def _credits(membership):
    """从会员信息里取可用积分（已购 + 免费）。积分不是钱，单独标注来源。"""
    summary = membership.get("op_credit_summary")
    summary = summary if isinstance(summary, dict) else {}
    total = num(summary.get("total_remaining_amount"))
    if total is None:
        total = num(membership.get("opcredit_balance"))
    if total is None:
        return None
    purchased = num(summary.get("purchased_remaining_amount"))
    free = num(summary.get("free_remaining_amount"))
    return {"total": total, "purchased": purchased, "free": free}


class MinimaxProviderAdapter(BaseAdapter):
    """MiniMax 开放平台按量账户：钱包余额（余额快照差值估算当日消耗）。"""

    type_id = "minimax_provider"

    def fetch(self, instance):
        result = self._fetch(instance)
        try:
            gateway = gateway_key_activity("minimax_provider", instance)
        except Exception:  # noqa: BLE001 网关不可用不影响余额查询
            gateway = None
        attach_activity(result.extras, gateway,
                        "LiteLLM Gateway SpendLogs（MiniMax 直连部署）")
        return result

    def _fetch(self, instance):
        start = now_ms()
        creds = instance.get("credentials", {}) or {}
        opts = instance.get("options", {}) or {}
        api_key = (creds.get("api_key") or "").strip()
        if not api_key:
            return Result(ok=False, status="unconfigured", error="未配置开放平台 API Key",
                          fetched_at=start, latency_ms=now_ms() - start)
        region = (opts.get("region") or "").strip() or "cn"
        currency_opt = (opts.get("currency") or "").strip()
        currency = "CNY" if region == "cn" else "USD"
        if currency_opt and currency_opt != "auto":
            currency = currency_opt
        url = f"{PAYG_HOSTS.get(region, PAYG_HOSTS['cn'])}/account/query_balance"
        try:
            data, raw = http_json(
                "GET", url,
                headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"},
                timeout=20)
        except Exception as exc:  # noqa: BLE001
            return Result(ok=False, error=fmt_error(exc), fetched_at=start,
                          latency_ms=now_ms() - start, raw_text=None)
        try:
            _check_envelope(data, "MiniMax 按量余额")
        except MiniMaxAuthError as exc:
            return Result(ok=False, status=exc.status, error=str(exc),
                          fetched_at=start, latency_ms=now_ms() - start)
        except Exception as exc:  # noqa: BLE001
            return Result(ok=False, error=str(exc), raw=data, raw_text=raw,
                          fetched_at=start, latency_ms=now_ms() - start)

        available = num(data.get("available_amount"))
        if available is None:
            return Result(ok=False, error="响应中未找到 available_amount（接口契约可能已变）",
                          raw=data, raw_text=raw, fetched_at=start, latency_ms=now_ms() - start)
        cash = num(data.get("cash_balance"))
        voucher = num(data.get("voucher_balance"))
        detail = []
        if cash is not None:
            detail.append({"label": "现金", "amount": cash})
        if voucher is not None:
            detail.append({"label": "代金券", "amount": voucher})
        balances = [make_balance("可用余额", available, currency, detail)]

        extras = {"apiNotice": "按量账户余额；不含 M Plan 套餐额度，两者分开计费"}
        return Result(ok=True, windows=[], balances=balances, extras=extras,
                      raw=data, raw_text=raw, fetched_at=start, latency_ms=now_ms() - start,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": "MiniMax account/query_balance"})
