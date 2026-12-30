# -*- coding: utf-8 -*-
"""浏览器登录态的一次性采集、加密存储与失效刷新。

背景（2026-12-09）：火山 quota 与千问平台额度没有可用的 OpenAPI，只能读
控制台会话态。此前每轮都开一个后台标签页，浏览器会为"扩展正在调试此标签"
显示提示条，压缩视口并触发看板重排，用户体感很差。

现在改成：
- 日常取数用 `tm.direct_http` 带 Cookie 直连，完全不开浏览器；
- 只有 Cookie 缺失/失效时才用 WebBridge 开一次后台标签，抓取控制台请求头里
  的 Cookie（`capture`），随后仍是直连；
- Cookie 用 Windows DPAPI 加密后落盘（`data/browser_cookies.json`），
  与当前 Windows 用户绑定，不写明文、不入库。

采集失败（例如浏览器里没登录控制台）有 6 小时冷却，避免每 5 分钟开一次
标签页；用户点卡片「立即更新」时传 force=True 可跳过冷却立即重试。
"""
import base64
import ctypes
import json
import os
import sys
import threading
import time
from ctypes import wintypes

from sources import now_ms
from tm import silent_browser

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORE_PATH = os.path.join(BASE_DIR, "data", "browser_cookies.json")

CAPTURE_FAIL_COOLDOWN_MS = 6 * 3600_000
NETWORK_SETTLE_S = 1.2

_CAPTURE_LOCK = threading.RLock()
_last_fail_ms = {}
_WRITE_LOCK = threading.Lock()

# 各采集器会话对应的 URL 特征：用于启动/采集前清理历史遗留的 TokenMonitor 标签。
# 键是 cookie 键（capture 的 session 为 cookie-capture-<key>），值是 URL 片段。
CAPTURE_URL_PARTS = {
    "volc-quota": "volcengine.com",
    "qianwen-plan": "qianwenai.com",
    "scnet-console-a": "scnet.cn",
    "scnet-console-b": "scnet.cn",
}


class LoginRequiredError(RuntimeError):
    """浏览器里没有可用的控制台登录态。"""


class CaptureCoolingDownError(RuntimeError):
    """上次采集失败后的冷却期内，不再打扰浏览器。"""


# ---------------------------------------------------------------- DPAPI

class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data):
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))), buf


if os.name == "nt":
    _crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(_DataBlob)]
    _crypt32.CryptProtectData.restype = wintypes.BOOL
    _crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DataBlob)]
    _crypt32.CryptUnprotectData.restype = wintypes.BOOL
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _protect(data):
    if os.name != "nt":
        raise RuntimeError("Cookie 加密依赖 Windows DPAPI（当前系统不支持）")
    in_blob, keepalive = _blob(data)  
    out_blob = _DataBlob()
    if not _crypt32.CryptProtectData(
            ctypes.byref(in_blob), "TokenMonitor browser cookie", None,
            None, None, 0x1, ctypes.byref(out_blob)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


def _unprotect(data):
    if os.name != "nt":
        raise RuntimeError("Cookie 解密依赖 Windows DPAPI（当前系统不支持）")
    in_blob, keepalive = _blob(data)  
    out_blob = _DataBlob()
    if not _crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0x1,
            ctypes.byref(out_blob)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        _kernel32.LocalFree(ctypes.cast(out_blob.pbData, ctypes.c_void_p))


# ---------------------------------------------------------------- 存储

def _read_raw():
    try:
        with open(STORE_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            data.setdefault("entries", {})
            data.setdefault("failures", {})
            return data
    except (OSError, ValueError):
        pass
    return {"version": 1, "entries": {}, "failures": {}}


def _write_raw(data):
    os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
    with _WRITE_LOCK:
        tmp = STORE_PATH + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, STORE_PATH)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def load_all():
    """读取所有登录态；DPAPI 解不开（换用户/换机器）的条目直接跳过。"""
    entries = {}
    for key, record in (_read_raw().get("entries") or {}).items():
        if not isinstance(record, dict) or not record.get("secret"):
            continue
        try:
            cookie = _unprotect(base64.b64decode(record["secret"])).decode("utf-8")
        except (ValueError, OSError, RuntimeError):
            continue
        meta = {k: v for k, v in record.items() if k != "secret"}
        meta["cookie"] = cookie
        entries[key] = meta
    return entries


def get(key):
    return load_all().get(key)


def put(key, cookie, *, ua=None, browser=None, expires_at=None, note=None):
    data = _read_raw()
    entries = data.setdefault("entries", {})
    names = sorted(name for name in _cookie_names(cookie))
    entries[key] = {
        "secret": base64.b64encode(_protect(cookie.encode("utf-8"))).decode("ascii"),
        "ua": ua,
        "browser": browser,
        "capturedAt": now_ms(),
        "expiresAt": int(expires_at) if expires_at else None,
        "names": names,
        "chars": len(cookie or ""),
        "note": note,
    }
    _write_raw(data)
    return entries[key]


def remove(key):
    data = _read_raw()
    if (data.get("entries") or {}).pop(key, None) is not None:
        _write_raw(data)


def is_expired(entry, now=None):
    """平台明确给出会话到期时间时按它判断；未知到期时间交给 401 兜底。"""
    if not entry:
        return True
    expires_at = entry.get("expiresAt")
    if not expires_at:
        return False
    return (now or now_ms()) >= int(expires_at)


def _cookie_names(cookie):
    for part in str(cookie or "").split(";"):
        if "=" in part:
            name = part.split("=", 1)[0].strip()
            if name:
                yield name


# ---------------------------------------------------------------- 采集

def browser_name(user_agent):
    """从 UA 判断登录态来自哪个浏览器（只用于提示）。"""
    text = str(user_agent or "")
    if "Edg/" in text or "EdgA/" in text:
        return "Edge"
    if "OPR/" in text:
        return "Opera"
    if "Firefox/" in text:
        return "Firefox"
    if "Chrome/" in text or "CriOS/" in text:
        return "Chrome"
    if "Safari/" in text:
        return "Safari"
    return None


def _cookie_from_headers(headers):
    if isinstance(headers, list):
        for item in headers:
            if isinstance(item, dict) and str(item.get("name", "")).lower() == "cookie":
                return item.get("value")
        return None
    if isinstance(headers, dict):
        for name, value in headers.items():
            if str(name).lower() == "cookie":
                return value
    return None


def _failure_at(key):
    """失败冷却时间取内存与磁盘的较大值：重启后也不会立刻再开标签页。"""
    stored = (_read_raw().get("failures") or {}).get(key) or 0
    return max(int(stored), int(_last_fail_ms.get(key, 0)))


def _mark_failure(key):
    stamp = now_ms()
    _last_fail_ms[key] = stamp
    data = _read_raw()
    data.setdefault("failures", {})[key] = stamp
    _write_raw(data)


def _clear_failure(key):
    _last_fail_ms.pop(key, None)
    data = _read_raw()
    if (data.get("failures") or {}).pop(key, None) is not None:
        _write_raw(data)


def _sweep_session(session, url_part):
    """关掉本 session 名下遗留标签 + 同 URL 的重复后台标签，返回关闭数。"""
    closed = silent_browser.close_session_tabs(session)
    closed += silent_browser.close_duplicate_tabs(session, url_part)
    return closed


def sweep_orphan_tabs(keys=None):
    """清理历次采集遗留的 TokenMonitor 后台标签（服务启动 / 采集前调用）。

    只动非 active 标签：先按扩展的 session created 记录精确关；扩展记录丢失时
    退回到"同一 URL 的重复后台标签只留 1 个"。返回关闭总数。
    """
    with _CAPTURE_LOCK:
        closed = 0
        for key in (keys or CAPTURE_URL_PARTS):
            url_part = CAPTURE_URL_PARTS.get(key)
            if not url_part:
                continue
            session = f"cookie-capture-{key}"
            try:
                closed += _sweep_session(session, url_part)
            except (RuntimeError, OSError):
                continue
        return closed


def start_orphan_sweeper(delay_s=3.0):
    """服务启动后在后台扫一遍遗留标签（不阻塞启动）。"""
    def run():
        if delay_s:
            time.sleep(delay_s)
        try:
            closed = sweep_orphan_tabs()
            if closed:
                print(f"[browser-cookies] 已清理遗留的后台标签 {closed} 个",
                      file=sys.stderr)
        except (RuntimeError, OSError, ValueError) as exc:
            print(f"[browser-cookies] 清理遗留标签失败: {exc}", file=sys.stderr)

    threading.Thread(target=run, name="tab-sweep", daemon=True).start()


def capture(key, *, url, expect_host, trigger, filter_substr, title,
            url_part="", force=False, validate=None):
    """借浏览器后台标签抓一次控制台 Cookie。

    `trigger(session, tab_id)` 负责在页面里发起一次真实控制台请求；
    `filter_substr` 用来在 network 列表里找到那条请求。
    `validate(cookie, ua)` 可选：用于确认捕获的登录态属于目标账号；抛
    LoginRequiredError 时本次采集记为失败（触发冷却）且不会返回 Cookie。
    返回 {cookie, ua, browser[, validated]}；浏览器未登录时抛 LoginRequiredError。
    """
    now = now_ms()
    failed_at = _failure_at(key)
    if not force and now - failed_at < CAPTURE_FAIL_COOLDOWN_MS:
        raise CaptureCoolingDownError(
            "上次同步浏览器登录态失败，%.0f 分钟后再试；"
            "也可以现在登录控制台后点「立即更新」"
            % ((CAPTURE_FAIL_COOLDOWN_MS - (now - failed_at)) / 60_000))

    with _CAPTURE_LOCK:
        session = f"cookie-capture-{key}"
        # 先清掉历史遗留（崩溃/超时没关掉的旧标签），再给本次采集拍快照。
        try:
            _sweep_session(session, url_part)
        except (RuntimeError, OSError):
            pass
        before_tabs = silent_browser.list_tabs(session)
        before = ({tab.get("tabId") for tab in before_tabs
                   if tab.get("tabId") is not None}
                  if before_tabs is not None else None)
        started_ms = now_ms()
        tab_id = None
        try:
            tab_id = silent_browser.open_tab(session, url, title=title)
            if not silent_browser.wait_ready(session, tab_id, expect_host,
                                             attempts=10, interval=2):
                _mark_failure(key)
                raise LoginRequiredError(
                    f"浏览器未登录 {expect_host}：请在 Edge 登录控制台后重试")
            silent_browser.command(session, "network", {"cmd": "start"})
            try:
                trigger(session, tab_id)
            except LoginRequiredError:
                _mark_failure(key)
                raise
            except RuntimeError as exc:
                _mark_failure(key)
                raise LoginRequiredError(f"控制台请求失败：{exc}") from exc
            time.sleep(NETWORK_SETTLE_S)
            listing = silent_browser.command(
                session, "network", {"cmd": "list", "filter": filter_substr}) or {}
            requests = listing.get("requests") or []
            cookie = None
            for item in requests:
                request_id = item.get("requestId")
                if request_id is None:
                    continue
                detail = silent_browser.command(
                    session, "network", {"cmd": "detail",
                                         "requestId": request_id}) or {}
                cookie = _cookie_from_headers(detail.get("requestHeaders") or {})
                if cookie:
                    break
            if not cookie:
                _mark_failure(key)
                raise LoginRequiredError("没有捕获到控制台 Cookie（可能未登录）")
            ua = silent_browser.eval_js(session, tab_id, "navigator.userAgent")
            validated = None
            if validate is not None:
                try:
                    validated = validate(cookie, ua)
                except LoginRequiredError:
                    _mark_failure(key)
                    raise
                except (RuntimeError, ValueError) as exc:
                    _mark_failure(key)
                    raise LoginRequiredError(str(exc)) from exc
            _clear_failure(key)
            out = {"cookie": cookie, "ua": ua,
                   "browser": browser_name(ua)}
            if validated is not None:
                out["validated"] = validated
            return out
        finally:
            try:
                silent_browser.command(session, "network", {"cmd": "stop"})
            except (RuntimeError, OSError):
                pass
            if tab_id is not None:
                silent_browser.close_tab(session, tab_id)
            # 兜底：本 session 名下还没清掉的（含 navigate 超时没拿到 tabId 的）
            try:
                silent_browser.close_session_tabs(session)
            except (RuntimeError, OSError):
                pass
            silent_browser.close_leaked_tabs(session, before, since_ms=started_ms,
                                             url_part=url_part)


def status():
    """给诊断/接口用的脱敏状态：不含 Cookie 值。"""
    entries = load_all()
    out = {}
    for key, entry in entries.items():
        out[key] = {
            "browser": entry.get("browser"),
            "capturedAt": entry.get("capturedAt"),
            "expiresAt": entry.get("expiresAt"),
            "names": entry.get("names") or [],
            "chars": entry.get("chars"),
        }
    return out


if __name__ == "__main__":  # pragma: no cover - 手工排查用
    print(json.dumps(status(), ensure_ascii=False, indent=1))
    print("store:", STORE_PATH, file=sys.stderr)
