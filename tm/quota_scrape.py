# -*- coding: utf-8 -*-
"""火山控制台 quota 余额：浏览器 Cookie 直连（日常不再驱动浏览器）。

quota 余额没有开放 API，只能读控制台的登录态数据。2026-12-09 起改成：

- **日常取数不开浏览器**：`tm.browser_cookies` 一次性从用户浏览器采集控制台
  Cookie（DPAPI 加密落盘），之后用 `tm.direct_http` 直接 GET 控制台内部接口
  `GetQuotaAcctInfo` → `Result.AvailableBalance`；
- **只在 Cookie 缺失/失效时同步一次登录态**：由 WebBridge 开一个后台标签，
  抓请求头里的 Cookie，随后立刻关掉；失败有 6 小时冷却，点「立即更新」可
  强制重试；
- 失败保留上一次金额与抓取时间，只写 lastError/lastTryAt 供卡片提示。

节奏仍跟随卡片档位（近期活跃 2 分钟 / 主卡 5 分钟 / 其余 10 分钟），
但现在每轮只是一次 HTTPS GET，不再产生标签页和浏览器提示条。
"""
import json
import re
import sys
import threading

from sources import now_ms
from tm import browser_cookies, direct_http, silent_browser
from tm.browser_cookies import browser_name  # noqa: F401  兼容既有引用
from tm.quota import load_quota, save_quota

KEY = "volc-quota"
TITLE = "[TokenMonitor] 火山余额"    # 意外漏掉的标签一眼认得出是我们的
CONSOLE_ORIGIN = "https://console.volcengine.com"
CONSOLE_URL = CONSOLE_ORIGIN + "/finance/account-overview"
CONSOLE_HOST = "console.volcengine.com"
# 控制台内部接口（GET，无需 CSRF Token）
QUOTA_API = ("/api/top/bill_volcano_engine/cn-north-1/2020-01-01/"
             "GetQuotaAcctInfo?AlertFlag=Y")

FALLBACK_MAX_AGE_MS = 15 * 60_000    # 拿不到卡片档位时的兜底
RETRY_MS = 5 * 60_000                # 失败后 5 分钟再试
FIRST_DELAY_S = 60                   # 服务启动后先让轮询稳定
CHECK_S = 30

LOGIN_RE = re.compile(r"账号登录|auth/login|signin")
AUTH_CODES = {"InvalidCSRFToken", "InvalidSession", "SessionExpired",
              "NotLogin", "Unauthorized"}


def _record_failure(message, browser=None):
    """抓取失败：保留上次金额与抓取时间，只记录失败原因与尝试时间。"""
    quota = load_quota() or {"amount": None, "currency": "CNY"}
    quota["lastError"] = str(message or "抓取失败")[:240]
    quota["lastTryAt"] = now_ms()
    if browser:
        quota["lastBrowser"] = browser
    save_quota(quota)


def _read_direct(cookie, ua=None):
    """带 Cookie 直连控制台接口；返回 (金额, 错误, 是否登录态问题, headers)。"""
    response = direct_http.request(
        "GET", CONSOLE_ORIGIN + QUOTA_API, cookie=cookie, ua=ua,
        referer=CONSOLE_URL, origin=CONSOLE_ORIGIN,
    )
    final_url = str(response.url or "")
    if response.status in (401, 403):
        return None, f"控制台返回 HTTP {response.status}（登录态失效）", True, response.headers
    if "signin." in final_url or "/auth/login" in final_url:
        return None, "火山控制台登录态已失效（被重定向到登录页）", True, response.headers
    if response.status != 200:
        return None, f"控制台接口返回 HTTP {response.status}", False, response.headers
    try:
        payload = json.loads(response.text)
    except ValueError:
        if LOGIN_RE.search(response.text[:2000]):
            return None, "火山控制台登录态已失效（返回登录页）", True, response.headers
        return (None, "控制台接口返回的不是 JSON（可能未登录或接口改版）",
                False, response.headers)
    error = (payload.get("ResponseMetadata") or {}).get("Error") or {}
    if error.get("Code"):
        code = str(error.get("Code"))
        message = f"控制台接口报错：{code} {error.get('Message') or ''}".strip()
        return None, message, code in AUTH_CODES, response.headers
    amount = (payload.get("Result") or {}).get("AvailableBalance")
    if amount in (None, ""):
        return None, "控制台接口没有返回余额字段", False, response.headers
    try:
        return float(str(amount).replace(",", "")), None, False, response.headers
    except ValueError:
        return None, f"余额字段无法解析：{amount!r}", False, response.headers


def _trigger_capture(session, tab_id):
    """在后台标签里发一次控制台请求，供 network 抓包取 Cookie。"""
    status, _text = silent_browser.fetch_text(session, tab_id, QUOTA_API)
    if status in (401, 403):
        raise browser_cookies.LoginRequiredError(
            "火山控制台返回 401（浏览器里未登录）")
    if status != 200:
        raise RuntimeError(f"控制台接口返回 HTTP {status}")


def _capture(force=False):
    return browser_cookies.capture(
        KEY, url=CONSOLE_URL, expect_host=CONSOLE_HOST,
        trigger=_trigger_capture, filter_substr="GetQuotaAcctInfo",
        title=TITLE, url_part="volcengine.com", force=force,
    )


def _save_success(amount, browser, cookie=None, ua=None, headers=None):
    if cookie is not None:
        new_cookie, changed = direct_http.merge_set_cookie(cookie, headers)
        if changed:
            browser_cookies.put(KEY, new_cookie, ua=ua, browser=browser)
    save_quota({
        "amount": amount,
        "currency": "CNY",
        "source": "cookie-direct",
        "browser": browser,
        "note": ("console.volcengine.com 费用中心（浏览器 Cookie 直连，日常不再开标签页；"
                 "只有登录态失效时才同步一次 Cookie）"),
        "fetchedAt": now_ms(),
    })


_scrape_lock = threading.Lock()


def scrape_once(force_capture=False):
    """尝试抓取一次；成功写盘并返回金额，失败返回 None（保留上一次的值）。"""
    if not _scrape_lock.acquire(blocking=False):
        return None            # 已有一次抓取在进行
    try:
        return _scrape(force_capture=force_capture)
    finally:
        _scrape_lock.release()


def scrape_on_refresh(inst_id=None):
    """用户点"立即更新/刷新"时顺带抓一次 quota（后台线程，不阻塞 API）。

    手动刷新允许跳过登录态同步的冷却，方便用户刚登录完立即生效。
    """
    if inst_id not in (None, "all", "volc-api"):
        return False
    if _scrape_lock.locked():
        return False

    def run():
        try:
            scrape_once(force_capture=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[quota-scrape] {exc}", file=sys.stderr)
            _record_failure(str(exc))

    threading.Thread(target=run, name="quota-scrape-refresh", daemon=True).start()
    return True


def _scrape(force_capture=False):
    """实际抓取流程：先直连，登录态失效才同步一次 Cookie。"""
    entry = browser_cookies.get(KEY)
    browser = (entry or {}).get("browser")
    if entry and not browser_cookies.is_expired(entry):
        amount, error, auth_failed, headers = _read_direct(
            entry["cookie"], entry.get("ua"))
        if amount is not None:
            _save_success(amount, browser or "浏览器", entry["cookie"],
                          entry.get("ua"), headers)
            print(f"[quota-scrape] 直连更新 quota 余额 {amount:.2f} CNY"
                  f"（{browser or '浏览器 Cookie'}）", file=sys.stderr)
            return amount
        if not auth_failed:
            print(f"[quota-scrape] {error}", file=sys.stderr)
            _record_failure(error, browser)
            return None
        print(f"[quota-scrape] 登录态失效，尝试同步一次：{error}", file=sys.stderr)

    try:
        captured = _capture(force=force_capture)
    except (browser_cookies.LoginRequiredError, browser_cookies.CaptureCoolingDownError,
            RuntimeError, OSError) as exc:
        print(f"[quota-scrape] 同步登录态失败: {exc}", file=sys.stderr)
        _record_failure(str(exc), browser)
        return None

    amount, error, _auth_failed, headers = _read_direct(
        captured["cookie"], captured.get("ua"))
    if amount is None:
        print(f"[quota-scrape] {error}", file=sys.stderr)
        _record_failure(error, captured.get("browser") or browser)
        return None
    browser = captured.get("browser") or browser
    browser_cookies.put(KEY, captured["cookie"], ua=captured.get("ua"),
                        browser=browser)
    _save_success(amount, browser or "浏览器", captured["cookie"],
                  captured.get("ua"), headers)
    print(f"[quota-scrape] 已同步登录态并直连更新 {amount:.2f} CNY"
          f"（{browser or '浏览器'}）", file=sys.stderr)
    return amount


class DailyQuotaScraper(threading.Thread):
    """跟随卡片档位刷新 quota 余额（Cookie 直连，不开浏览器）。"""

    def __init__(self, monitor=None):
        super().__init__(name="quota-scrape", daemon=True)
        self.monitor = monitor
        self.stop_flag = threading.Event()
        self.last_try_ms = 0

    def stop(self):
        self.stop_flag.set()

    def _max_age_ms(self):
        """与 scheduler 的卡片档位一致：活跃 2 / 主卡 5 / 聚合 10 分钟。"""
        if self.monitor is not None:
            try:
                seconds = self.monitor.refresh_interval("volc-api")
            except (AttributeError, KeyError, TypeError):
                seconds = None
            if isinstance(seconds, (int, float)) and 30 <= seconds <= 24 * 3600:
                return int(seconds) * 1000
        return FALLBACK_MAX_AGE_MS

    def due(self):
        quota = load_quota()
        if quota and now_ms() - int(quota.get("fetchedAt") or 0) < self._max_age_ms():
            return False
        return True

    def run(self):
        if self.stop_flag.wait(FIRST_DELAY_S):
            return
        while not self.stop_flag.is_set():
            if self.due() and now_ms() - self.last_try_ms >= RETRY_MS:
                self.last_try_ms = now_ms()
                try:
                    scrape_once()
                    if self.monitor is not None:
                        self.monitor.request_refresh("volc-api")
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"[quota-scrape] {exc}", file=sys.stderr)
            self.stop_flag.wait(CHECK_S)
