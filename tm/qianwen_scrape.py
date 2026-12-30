# -*- coding: utf-8 -*-
"""千问 AI 平台个人 Token Plan 额度抓取（浏览器 Cookie 直连，2/5/10 分钟自适应周期）。

用户的 Token Plan 购自千问 AI 平台（platform.qianwenai.com），订阅在平台账号侧，
阿里云 AccessKey 查不到（官方 GetSubscriptionStats 只覆盖阿里云账号名下席位）。
平台没有 API Key 形态的用量接口，控制台数据走 Cookie + sec_token 的会话网关。

2026-12-09 起改为：
- 日常取数完全不开浏览器：Cookie 由 `tm.browser_cookies` 一次性采集（DPAPI 加密），
  之后 `tm.direct_http` 直接 GET `platform-home.../tool/user/info.json` 取 secToken，
  再 POST `cs-data.../data/api.json` 调 subscription / usage / quota-config；
- 只有 Cookie 缺失或失效时才用 WebBridge 开一次后台标签，抓请求头里的 Cookie；
  失败有 6 小时冷却，点「立即更新」可强制重试；
- 平台在 info.json 里返回 `sessionExpireTimeStamp`，写入缓存（`sessionExpiresAt`），
  到期或接口返回 ConsoleNeedLogin 时提示重新登录。

接口形状（2026-11-30 实测）：
- GET  platform-home.qianwenai.com/tool/user/info.json -> data.secToken / sessionExpireTimeStamp
- POST cs-data.qianwenai.com/data/api.json?product=sfm_bailian&action=BroadScopeAspnGateway&api=<urlencoded Api>
  表单：product/action/sec_token/region(cn-beijing)/params；
  params = {"Api": <api>, "Data": {...data, "cornerstoneParam": {...}}, "V": "1.0"}；
  api = zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/<ep>，
  ep = subscription（Data 带 commodityCode）/ usage / quota-config。
- 未登录时网关返回 {"code":"ConsoleNeedLogin","successResponse":false}（已实测）。

解析全部防御性：网关信封 {successResponse, data} 内可能再包 {success, data}；
卡片展示的是平台月度用量百分比（两位小数），刷新频率按卡片档位对齐；
抓取失败时保留上次值并在卡片上给出可执行提示。
"""
import json
import os
import sys
import threading
import time
import urllib.parse

from sources import now_ms
from tm import browser_cookies, direct_http, silent_browser
from tm.bridge_supervisor import bridge_status
from tm.browser_cookies import browser_name  # noqa: F401  兼容既有引用

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_PATH = os.path.join(BASE_DIR, "data", "qianwen_plan.json")
_WRITE_LOCK = threading.Lock()

KEY = "qianwen-plan"                 # 登录态存储键（与火山各自独立）
TITLE = "[TokenMonitor] 千问额度"
PLATFORM_ORIGIN = "https://platform.qianwenai.com"
PLATFORM_HOST = "platform.qianwenai.com"
PLATFORM_URL = PLATFORM_ORIGIN + "/home/analytics/token-plan/individual"
HOME_ORIGIN = "https://platform-home.qianwenai.com"
DATA_ORIGIN = "https://cs-data.qianwenai.com"
PRODUCT = "sfm_bailian"
ACTION = "BroadScopeAspnGateway"   # 国内站（qianwenai.com）；国际站 qwencloud.com 为 Intl 前缀
API_PREFIX = "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2"
COMMODITY_CN = "sfm_tokenplansolo_public_cn"
CORNERSTONE = {
    "domain": "platform.qianwenai.com", "consoleSite": "QIANWENAI",
    "console": "ONE_CONSOLE", "xsp_lang": "zh-CN", "protocol": "V2",
    "productCode": "p_efm",
}

# 抓取节奏：卡片展示的是平台月度百分比（两位小数），实测日间 5 小时能从 55% 涨到 94%，
# 因此跟随 scheduler 的卡片档位（活跃 2 / 主卡 5 / 聚合 10 分钟）。直连后没有浏览器
# 打扰，这个频率只是几次 HTTPS 请求。MAX_AGE_MS 仅作为拿不到 monitor 时的兜底。
MAX_AGE_MS = 10 * 60_000
RETRY_MS = 5 * 60_000
TARGET_HOURS = None             # 全天可抓
WINDOW_H = 0
FIRST_DELAY_S = 60
CHECK_S = 30
STALE_MS = 24 * 3600_000        # 缓存超过 24h 卡片标「快照陈旧」
TIMEOUT_PREFIX = "平台接口超时"   # 采集登录态时的超时分类

# 采集登录态时在平台页面里启动异步抓取：先取 secToken，再并发调三个接口。
# 仅用于 capture 触发请求，日常不执行。
KICKOFF_JS = """(() => {
  if (window.__tmQwPlan && !window.__tmQwPlan.done) return {started: false, pending: true};
  window.__tmQwPlan = {done: false};
  const HOME = 'https://platform-home.qianwenai.com';
  const DATA = 'https://cs-data.qianwenai.com';
  const CORNERSTONE = {
    domain: location.hostname, consoleSite: 'QIANWENAI', console: 'ONE_CONSOLE',
    xsp_lang: 'zh-CN', protocol: 'V2', productCode: 'p_efm',
  };
  const call = (sec, api, data) => {
    const body = new URLSearchParams({
      product: 'sfm_bailian', action: 'BroadScopeAspnGateway', sec_token: sec,
      region: 'cn-beijing',
      params: JSON.stringify({
        Api: 'zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/' + api,
        Data: {...data, cornerstoneParam: CORNERSTONE},
        V: '1.0',
      }),
    });
    const url = DATA + '/data/api.json?product=sfm_bailian&action=BroadScopeAspnGateway'
      + '&api=' + encodeURIComponent('zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/' + api);
    return fetch(url, {
      method: 'POST', credentials: 'include',
      headers: {'Content-Type': 'application/x-www-form-urlencoded'},
      body: body.toString(),
    }).then((r) => r.json());
  };
  (async () => {
    try {
      const info = await fetch(HOME + '/tool/user/info.json',
                               {credentials: 'include'}).then((r) => r.json());
      const sec = info && info.data && info.data.secToken;
      if (!sec) {
        window.__tmQwPlan = {done: true, error: 'need_login',
          message: (info && (info.message || info.code)) || 'no secToken'};
        return;
      }
      const [subscription, usage, quotaConfig] = await Promise.all([
        call(sec, 'subscription', {commodityCode: 'sfm_tokenplansolo_public_cn'}),
        call(sec, 'usage', {}),
        call(sec, 'quota-config', {}),
      ]);
      window.__tmQwPlan = {done: true, subscription, usage, quotaConfig,
                           ua: navigator.userAgent};
    } catch (e) {
      window.__tmQwPlan = {done: true, error: 'fetch_failed', message: String(e).slice(0, 200)};
    }
  })();
  return {started: true, url: location.href, title: document.title};
})()"""

POLL_JS = "(() => window.__tmQwPlan || {pending: true})()"


def load_cache():
    """最近一次抓取结果（含失败记录）；没有文件或内容损坏返回 None。"""
    try:
        with open(CACHE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and (data.get("fetchedAt") or data.get("lastError")):
            return data
    except (OSError, ValueError):
        pass
    return None


def save_cache(data):
    """原子写入：先写同目录临时文件再 os.replace，避免并发读到半截 JSON。"""
    os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
    with _WRITE_LOCK:
        tmp = CACHE_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, CACHE_PATH)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    return data


def _num(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).strip().replace(",", ""))
    except (TypeError, ValueError):
        return None


def _epoch(value):
    """平台时间戳统一成 ms：秒级（<1e12）乘 1000，非法值返回 None。"""
    number = _num(value)
    if number is None or number <= 0:
        return None
    if number < 1e12:
        number *= 1000
    return int(number)


def _unwrap(payload, depth=0):
    """剥网关/业务信封，返回业务 dict；失败返回 {"__error__": 消息}。

    网关外层 {successResponse, data, code, message}；zelda 业务层可能再包
    {success, data} 或 {DataV2: {data: ...}}。只在信封特征明确时下钻，
    避免误剥业务数据（usage 的 per1*/subscription 的 groups 都没有 data 键）。
    """
    if not isinstance(payload, dict):
        return {"__error__": f"响应不是 JSON 对象: {str(payload)[:80]}"}
    if (payload.get("successResponse") is False or payload.get("success") is False
            or payload.get("failed") is True):
        code = (payload.get("code") or payload.get("errorCode")
                or payload.get("codeEnum") or "")
        message = (payload.get("message") or payload.get("msg")
                   or payload.get("errorMsg") or code or "调用失败")
        return {"__error__": str(message)[:200], "__code__": str(code)}
    if depth >= 4:
        return payload
    data_v2 = payload.get("DataV2")
    if isinstance(data_v2, dict) and isinstance(data_v2.get("data"), dict):
        return _unwrap(data_v2["data"], depth + 1)
    inner = payload.get("data")
    if isinstance(inner, dict) and (
            "success" in payload or "successResponse" in payload
            or set(payload) <= {"data", "requestId", "code", "message"}):
        return _unwrap(inner, depth + 1)
    return payload


def parse_plan(cache):
    """缓存 -> 归一化套餐结构；关键接口都失败时返回 None。

    返回 {subscribed, spec, remaining_days, auto_renew, start_ms, end_ms,
          groups[], five_hour{}, week{}, month{}, quota{}, errors[]}：
    - five_hour/week/month: {percent: 0-100, reset_ms}（平台官方口径的周期用量
      百分比；实测 usage 接口只返回 per1MonthPercentage，所以 Essential 套餐只有
      month 有值，其余为 {}——没有用量数据时不得伪造窗口）；
    - quota: 按 subscription.specCode 从 quota-config 选出的周期总额度
      {five_hour, weekly, monthly}（多键且无 spec 匹配时不猜，宁缺毋滥）；
    - groups: 席位/加油包 [{spec, seat_total, credits_total, credits_remaining}]。
    """
    if not isinstance(cache, dict) or not cache.get("fetchedAt"):
        return None
    usage = _unwrap(cache.get("usage"))
    subscription = _unwrap(cache.get("subscription"))
    quota_cfg = _unwrap(cache.get("quotaConfig"))
    if "__error__" in usage and "__error__" in subscription:
        return None
    plan = {"subscribed": None, "spec": None, "remaining_days": None,
            "auto_renew": None, "instance_code": None,
            "start_ms": None, "end_ms": None,
            "groups": [], "five_hour": {}, "week": {}, "month": {},
            "quota": {}, "errors": []}
    for name, payload in (("usage", usage), ("subscription", subscription),
                          ("quotaConfig", quota_cfg)):
        if "__error__" in payload:
            plan["errors"].append(f"{name}: {payload['__error__']}")
    if "__error__" not in subscription:
        has = subscription.get("hasSubscription")
        status = str(subscription.get("status") or "").strip().lower()
        if has is not None:
            plan["subscribed"] = bool(has)
        elif status:
            plan["subscribed"] = status == "valid"
        spec = str(subscription.get("specCode") or "").strip().lower()
        plan["spec"] = spec or None
        plan["remaining_days"] = _num(subscription.get("remainingDays"))
        renew = subscription.get("autoRenewFlag")
        plan["auto_renew"] = bool(renew) if renew is not None else None
        plan["instance_code"] = subscription.get("instanceCode") or None
        plan["start_ms"] = _epoch(subscription.get("startTime"))
        plan["end_ms"] = _epoch(subscription.get("endTime"))
        for group in subscription.get("groups") or []:
            if not isinstance(group, dict):
                continue
            plan["groups"].append({
                "spec": str(group.get("specType") or "").strip().lower(),
                "seat_total": _num(group.get("seatTotal")),
                "credits_total": _num(group.get("creditsTotal")),
                "credits_remaining": _num(group.get("creditsSurplus")),
            })
    if "__error__" not in usage:
        for src, dst in (("per5HourPercentage", "five_hour"),
                         ("per1WeekPercentage", "week"),
                         ("per1MonthPercentage", "month")):
            percent = _num(usage.get(src))
            reset = _epoch(usage.get(src.replace("Percentage", "ResetTime")))
            if percent is not None and 0 <= percent <= 1:
                plan[dst] = {"percent": round(percent * 100, 4), "reset_ms": reset}
    if "__error__" not in quota_cfg:
        entries = {key: value for key, value in quota_cfg.items()
                   if isinstance(value, dict)}
        chosen = None
        if plan.get("spec") and plan["spec"] in entries:
            chosen = entries[plan["spec"]]       # 按订阅规格精确匹配
        elif len(entries) == 1:
            chosen = next(iter(entries.values()))
        if chosen:
            plan["quota"] = {key: _num(chosen.get(key))
                             for key in ("five_hour", "weekly", "monthly")}
    return plan


def _record_failure(message, browser=None):
    """抓取失败：保留上次成功数据与抓取时间，只记录失败原因与尝试时间。"""
    cache = load_cache() or {}
    cache["lastError"] = str(message or "抓取失败")[:240]
    cache["lastTryAt"] = now_ms()
    if browser:
        cache["lastBrowser"] = browser
    # 失败时记下 WebBridge 的形态：只有"同步登录态"才会用到它，
    # 卡片据此区分"去登录"与"等守护进程恢复"。
    state = bridge_status()
    if state is None or not state.get("running"):
        cache["lastBridgeState"] = "daemon_down"
    elif not state.get("extension_connected"):
        cache["lastBridgeState"] = "no_extension"
    else:
        cache["lastBridgeState"] = "ok"
    save_cache(cache)


def _gateway_request(api, sec, data, cookie, ua):
    """按控制台前端同一配方调用 cs-data 网关。"""
    params = json.dumps({
        "Api": f"{API_PREFIX}/{api}",
        "Data": {**data, "cornerstoneParam": CORNERSTONE},
        "V": "1.0",
    }, separators=(",", ":"))
    form = urllib.parse.urlencode({
        "product": PRODUCT, "action": ACTION, "sec_token": sec,
        "region": "cn-beijing", "params": params,
    })
    url = (DATA_ORIGIN + "/data/api.json?product=" + PRODUCT +
           "&action=" + ACTION + "&api=" +
           urllib.parse.quote(f"{API_PREFIX}/{api}", safe=""))
    return direct_http.request(
        "POST", url, cookie=cookie, ua=ua, referer=PLATFORM_URL,
        origin=PLATFORM_ORIGIN, body=form,
        content_type="application/x-www-form-urlencoded",
    )


def _fetch_direct(cookie, ua=None):
    """纯 Python 取平台数据；返回 (payload, 错误, 是否登录态问题, headers)。"""
    info = direct_http.request(
        "GET", HOME_ORIGIN + "/tool/user/info.json", cookie=cookie, ua=ua,
        referer=PLATFORM_URL, origin=PLATFORM_ORIGIN,
    )
    if info.status in (401, 403):
        return None, f"平台用户信息接口返回 HTTP {info.status}", True, info.headers
    if info.status != 200:
        return None, f"平台用户信息接口返回 HTTP {info.status}", False, info.headers
    try:
        info_payload = json.loads(info.text)
    except ValueError:
        return None, "平台用户信息不是 JSON（可能未登录）", True, info.headers
    info_data = info_payload.get("data") if isinstance(info_payload, dict) else None
    sec = (info_data or {}).get("secToken")
    if not sec:
        return None, "平台未返回 secToken（登录态失效）", True, info.headers
    expires_at = _epoch((info_data or {}).get("sessionExpireTimeStamp"))

    payloads = {}
    for name, api, extra in (
            ("subscription", "subscription", {"commodityCode": COMMODITY_CN}),
            ("usage", "usage", {}),
            ("quotaConfig", "quota-config", {})):
        response = _gateway_request(api, sec, extra, cookie, ua)
        if response.status in (401, 403):
            return None, f"{name} 接口返回 HTTP {response.status}", True, response.headers
        if response.status != 200:
            return None, f"{name} 接口返回 HTTP {response.status}", False, response.headers
        try:
            payload = json.loads(response.text)
        except ValueError:
            return None, f"{name} 接口返回的不是 JSON", False, response.headers
        if isinstance(payload, dict) and payload.get("code") == "ConsoleNeedLogin":
            return None, f"{name} 返回 ConsoleNeedLogin（登录态失效）", True, response.headers
        payloads[name] = payload
    payloads.update({"ua": ua, "expiresAt": expires_at})
    return payloads, None, False, info.headers


def _trigger_capture(session, tab_id):
    """在后台标签页里触发平台自己的请求，供 network 抓包取 Cookie。"""
    try:
        silent_browser.eval_js(
            session, tab_id, "(() => { window.__tmQwPlan = null; return true; })()")
    except RuntimeError:
        pass
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            silent_browser.eval_js(session, tab_id, KICKOFF_JS)
        except RuntimeError:
            pass
        time.sleep(2)
        try:
            value = silent_browser.eval_js(session, tab_id, POLL_JS)
        except RuntimeError:
            continue
        if isinstance(value, dict) and value.get("done"):
            if value.get("error") == "need_login":
                raise browser_cookies.LoginRequiredError("千问平台登录态失效")
            if value.get("error"):
                raise RuntimeError(value.get("message") or value["error"])
            return
    raise RuntimeError(f"{TIMEOUT_PREFIX}（采集登录态 30 秒无响应）")


def _capture(force=False):
    return browser_cookies.capture(
        KEY, url=PLATFORM_URL, expect_host=PLATFORM_HOST,
        trigger=_trigger_capture, filter_substr="data/api.json",
        title=TITLE, url_part="qianwenai.com", force=force,
    )


_scrape_lock = threading.Lock()


def scrape_once(force_capture=False):
    """尝试抓取一次；成功写盘返回 True，失败返回 None（保留上一次的值）。"""
    if not _scrape_lock.acquire(blocking=False):
        return None            # 已有一次抓取在进行
    try:
        return _scrape(force_capture=force_capture)
    finally:
        _scrape_lock.release()


def _save_payload(payload, browser, cookie, ua, headers):
    new_cookie, changed = direct_http.merge_set_cookie(cookie, headers)
    if changed:
        browser_cookies.put(KEY, new_cookie, ua=ua, browser=browser,
                            expires_at=payload.get("expiresAt"))
    save_cache({
        "fetchedAt": now_ms(),
        "source": "cookie-direct",
        "browser": browser,
        "sessionExpiresAt": payload.get("expiresAt"),
        "subscription": payload.get("subscription"),
        "usage": payload.get("usage"),
        "quotaConfig": payload.get("quotaConfig"),
        "note": ("platform.qianwenai.com 个人 Token Plan（cs-data 控制台网关接口），"
                 "浏览器 Cookie 直连；只有登录态失效时才同步一次 Cookie"),
    })
    print(f"[qianwen-scrape] 直连更新千问平台 Token Plan（{browser or '浏览器 Cookie'}）",
          file=sys.stderr)


def _scrape(force_capture=False):
    entry = browser_cookies.get(KEY)
    browser = (entry or {}).get("browser")
    if entry and not browser_cookies.is_expired(entry):
        payload, error, auth_failed, headers = _fetch_direct(
            entry["cookie"], entry.get("ua"))
        if payload is not None:
            _save_payload(payload, browser or "浏览器", entry["cookie"],
                          entry.get("ua"), headers)
            return True
        if not auth_failed:
            print(f"[qianwen-scrape] {error}", file=sys.stderr)
            _record_failure(error, browser)
            return None
        print(f"[qianwen-scrape] 登录态失效，尝试同步一次：{error}", file=sys.stderr)

    try:
        captured = _capture(force=force_capture)
    except (browser_cookies.LoginRequiredError, browser_cookies.CaptureCoolingDownError,
            RuntimeError, OSError) as exc:
        print(f"[qianwen-scrape] 同步登录态失败: {exc}", file=sys.stderr)
        _record_failure(str(exc), browser)
        return None

    payload, error, _auth_failed, headers = _fetch_direct(
        captured["cookie"], captured.get("ua"))
    if payload is None:
        print(f"[qianwen-scrape] {error}", file=sys.stderr)
        _record_failure(error, captured.get("browser") or browser)
        return None
    browser = captured.get("browser") or browser
    browser_cookies.put(KEY, captured["cookie"], ua=captured.get("ua"),
                        browser=browser, expires_at=payload.get("expiresAt"))
    _save_payload(payload, browser or "浏览器", captured["cookie"],
                  captured.get("ua"), headers)
    print(f"[qianwen-scrape] 已同步登录态并直连更新（{browser or '浏览器'}）",
          file=sys.stderr)
    return True


def scrape_on_refresh(inst_id=None, config=None):
    """用户点「立即更新/刷新」时顺带抓一次（后台线程，不阻塞 API 响应）。

    只对 aliyun_coding 实例或「全部刷新」生效；失败写 lastError 供卡片提示。
    手动刷新允许跳过登录态同步的冷却。
    """
    if inst_id not in (None, "all"):
        inst = next((i for i in (config or {}).get("instances", [])
                     if i.get("id") == inst_id), None)
        if not inst or inst.get("type") != "aliyun_coding":
            return False
    if _scrape_lock.locked():
        return False

    def run():
        try:
            scrape_once(force_capture=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[qianwen-scrape] {exc}", file=sys.stderr)
            _record_failure(str(exc))

    threading.Thread(target=run, name="qianwen-scrape-refresh", daemon=True).start()
    return True


class QianwenPlanScraper(threading.Thread):
    """跟随卡片档位直连抓取（活跃 2 / 主卡 5 / 聚合 10 分钟；不开浏览器）；
    只在配置了 aliyun_coding 实例时工作。"""

    def __init__(self, monitor=None):
        super().__init__(name="qianwen-scrape", daemon=True)
        self.monitor = monitor
        self.stop_flag = threading.Event()
        self.last_try_ms = 0

    def stop(self):
        self.stop_flag.set()

    def _instance_id(self):
        instances = (self.monitor.cfg.get("instances") if self.monitor else None) or []
        inst = next((i for i in instances
                     if i.get("type") == "aliyun_coding" and i.get("enabled", True)), None)
        return inst.get("id") if inst else None

    def _max_age_ms(self):
        """跟随卡片的刷新档位：活跃 2 分钟 / 主卡 5 分钟 / 聚合与其余 10 分钟。"""
        iid = self._instance_id()
        if iid and self.monitor is not None:
            try:
                seconds = self.monitor.refresh_interval(iid)
            except (AttributeError, KeyError, TypeError):
                seconds = None
            if isinstance(seconds, (int, float)) and 30 <= seconds <= 24 * 3600:
                return int(seconds) * 1000
        return MAX_AGE_MS

    def due(self):
        if not self._instance_id():
            return False
        cache = load_cache()
        if cache and now_ms() - int(cache.get("fetchedAt") or 0) < self._max_age_ms():
            return False
        hour = time.localtime().tm_hour
        if TARGET_HOURS is None:
            return True
        return any(target <= hour < target + WINDOW_H for target in TARGET_HOURS)

    def _refresh_monitor(self):
        """抓取后立刻让千问卡重算一次（成功与失败都要刷新）。"""
        if self.monitor is None:
            return
        iid = self._instance_id()
        if iid:
            self.monitor.request_refresh(iid)

    def run(self):
        if self.stop_flag.wait(FIRST_DELAY_S):
            return
        while not self.stop_flag.is_set():
            if self.due() and now_ms() - self.last_try_ms >= RETRY_MS:
                self.last_try_ms = now_ms()
                try:
                    scrape_once()
                    self._refresh_monitor()
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"[qianwen-scrape] {exc}", file=sys.stderr)
            self.stop_flag.wait(CHECK_S)
