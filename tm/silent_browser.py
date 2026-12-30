# -*- coding: utf-8 -*-
"""借用户浏览器做一次性登录态采集（WebBridge 后台标签 + 页内请求 + 用完即关）。

2026-12-09 起，日常抓取已改为 `tm.direct_http` 的 Cookie 直连；本模块只服务于
`tm.browser_cookies.capture`（登录态缺失/失效时同步一次），因此下面的标签生命周期
结论仍然适用，但不再是"每轮"执行。

2026-12-06/07 实测结论（Edge + WebBridge 扩展 2.0.37）：

1. **navigate 不带 tabId** → 复用"本 session 自己的标签"，没有就新建一个；
   带 tabId → 导航指定标签，且**不会**把它切到前台（实测导航后台标签后用户的
   前台标签没变）；`active:false` → 新建后台标签。
2. **attach_tab** 会让本 session 接管该标签，`evaluate` 必须先 attach（没接管
   就 evaluate 会报 `session has no tab`）。
3. **activate_tab 会把标签切到前台**——扩展 2.0.37 默认不聚焦操作系统窗口，
   但"前台标签跳走"用户仍然看得见，**静默抓取一律不激活**。
4. **每个抓取器必须用独立 session**（`tokenmonitor-silent-<key>`）：共用 session
   时，实测两次 `navigate` 返回同一个 tabId，第二次把第一个标签页直接导航成了
   另一个站点（差点劫持用户页面）。
5. **后台标签页照样能渲染 / 跑 fetch**：console.volcengine.com 在
   visibilityState=hidden 的后台标签里，6 秒内就能读到「Quota 可用余额」；
   千问平台页内 fetch 2~5 秒完成。不需要 activate_tab。
6. **采集时建+关**：不留常驻标签，用完即关——标签栏里不会长期挂着我们的标签。
   代价是每次同步登录态要新开一个后台标签（几秒）。
   `navigate` 超时可能把标签留在浏览器里（拿不到 tabId 关不掉），所以每轮结束
   扫一遍，只关"本次新开"的那些（`close_leaked_tabs`）。
7. 要"看一眼"别人的标签（确认遗留标签的创建时间）用独立的 inspect session
   attach：主会话一旦接管了用户页面，后续 navigate 就有可能误导航它。
"""
import json
import time
import urllib.error

from sources import http_json

BRIDGE = "http://127.0.0.1:10086/command"
SESSION_PREFIX = "tokenmonitor-silent"
DEFAULT_TIMEOUT = 20


def session_for(key):
    """每个 key 一个独立 session：避免不同抓取器互相"接管"对方的标签。"""
    return f"{SESSION_PREFIX}-{key}"


def command(key, action, args=None, timeout=DEFAULT_TIMEOUT):
    """按 key 所属的独立 session 发一条 WebBridge 命令。"""
    session = session_for(key)
    body = {"session": session, "action": action,
            "args": {"session": session, **(args or {})}}
    try:
        payload, _raw = http_json("POST", BRIDGE, body=body, timeout=timeout)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"WebBridge HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise RuntimeError(f"WebBridge 不可用: {exc}") from exc
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise RuntimeError(str(error.get("message") or "webbridge 调用失败")[:160])
    return payload.get("data") or {}


def list_tabs(key):
    """列出浏览器里的所有标签；失败返回 None（调用方据此跳过清理，宁可不清理）。"""
    try:
        tabs = (command(key, "list_browser_tabs", {}) or {}).get("tabs") or []
    except RuntimeError:
        return None
    return tabs


def _int_id(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def session_tabs(key):
    """本 session 创建、仍留在浏览器里的标签（扩展的 created 记录）；失败返回 None。"""
    try:
        tabs = (command(key, "list_tabs", {}) or {}).get("tabs") or []
    except RuntimeError:
        return None
    return tabs


def close_session_tabs(key, keep_ids=()):
    """关掉本 session 名下遗留的标签（不关 active / keep_ids）。返回关闭数。"""
    tabs = session_tabs(key)
    if not tabs:
        return 0
    active = next((_int_id(t.get("tabId")) for t in tabs if t.get("active")), None)
    keep = {_int_id(x) for x in keep_ids if _int_id(x) is not None}
    closed = 0
    for tab in tabs:
        tid = _int_id(tab.get("tabId"))
        if tid is None or tid == active or tid in keep:
            continue
        if close_tab(key, tid):
            closed += 1
    return closed


def close_duplicate_tabs(key, url_part, exact_urls=()):
    """兜底：扩展 session 记录丢失时，清理同一 URL 的重复后台标签。

    只处理非 active、URL 命中（exact_urls 精确匹配，否则包含 url_part）的标签；
    同一 URL 保留 1 个（可能是用户自己开的），其余关掉。返回关闭数。
    """
    tabs = list_tabs(key)
    if not tabs:
        return 0
    active = next((_int_id(t.get("tabId")) for t in tabs if t.get("active")), None)
    groups = {}
    for tab in tabs:
        tid = _int_id(tab.get("tabId"))
        url = (tab.get("url") or "").rstrip("/")
        if tid is None or tid == active:
            continue
        if exact_urls:
            if url not in exact_urls:
                continue
        elif not url_part or url_part not in (tab.get("url") or ""):
            continue
        groups.setdefault(url, []).append(tid)
    closed = 0
    for ids in groups.values():
        for tid in ids[1:]:
            if close_tab(key, tid):
                closed += 1
    return closed


def eval_js(key, tab_id, code):
    """在指定标签里执行 JS，返回值原样传出（不激活标签）。"""
    info = command(key, "evaluate", {"tabId": tab_id, "code": code}) or {}
    return info.get("value") if isinstance(info, dict) else None


def fetch_text(key, tab_id, path, method="GET", body=None):
    """在标签页里发一个同源请求，返回 (status, text)。

    页内 fetch 带 cookies，所以等价于用户已登录的会话；GET 不需要 CSRF Token。
    """
    code = (
        "(async () => {"
        "  try {"
        "    const r = await fetch(%s, {credentials: 'include', method: %s,"
        "      headers: {'Content-Type': 'application/json'},"
        "      body: %s});"
        "    const t = await r.text();"
        "    return JSON.stringify({status: r.status, text: t});"
        "  } catch (e) {"
        "    return JSON.stringify({status: 0, error: String(e)});"
        "  }"
        "})()" % (json.dumps(path), json.dumps(method),
                  json.dumps(json.dumps(body) if body is not None else None))
    )
    raw = eval_js(key, tab_id, code)
    if not isinstance(raw, str):
        return 0, str(raw or "")
    try:
        parsed = json.loads(raw)
    except ValueError:
        return 0, raw[:400]
    return int(parsed.get("status") or 0), str(parsed.get("text") or parsed.get("error") or "")


def open_tab(key, url, title=None):
    """开一个后台标签页（active:false），用完由调用方 close。返回 tabId。

    不复用用户已打开的页面：navigate 不带 tabId 时会复用"本 session 自己的
    标签"——每次采集用完即关，所以 session 里不会有遗留标签，这里永远新建。
    """
    data = command(key, "navigate", {"url": url, "active": False}, timeout=30)
    tab_id = _int_id(data.get("tabId"))
    if tab_id is None:
        raise RuntimeError("WebBridge 未返回标签页")
    try:
        command(key, "attach_tab", {"tabId": tab_id})
    except RuntimeError:
        pass
    if title:
        _mark_title(key, tab_id, title)
    return tab_id


def close_tab(key, tab_id):
    """关掉我们自己的标签（失败不抛错，交给遗留清理兜底）。

    标签若不在本 session 的已接管状态（例如 navigate 超时没拿到 tabId、
    或是历史遗留标签），直接 close_tab 会被扩展拒绝（502）；先 attach_tab
    接管再关一次。
    """
    tid = _int_id(tab_id)
    if tid is None:
        return False
    for attempt in range(2):
        try:
            command(key, "close_tab", {"tabId": tid})
            return True
        except RuntimeError:
            if attempt == 0:
                try:
                    command(key, "attach_tab", {"tabId": tid})
                except (RuntimeError, OSError):
                    return False
    return False


def _mark_title(key, tab_id, title):
    """给我们的后台标签改个一眼认得出的名字（不激活也能改）。"""
    try:
        eval_js(key, tab_id,
                "(() => { try { document.title = %s; } catch (e) {} return true; })()"
                % json.dumps(title, ensure_ascii=False))
    except RuntimeError:
        pass


def wait_ready(key, tab_id, host, attempts=12, interval=2):
    """等标签页加载完成且停在目标域名上（后台标签同样会加载）。

    已加载完成但停在别的域名（典型：控制台未登录被重定向到 signin.*）时，
    连续两次确认就提前失败，不再空等满 attempts 轮。
    """
    wrong_host = 0
    for _ in range(attempts):
        time.sleep(interval)
        try:
            value = eval_js(key, tab_id,
                            "(() => ({ready: document.readyState === 'complete',"
                            " host: location.hostname, href: location.href}))()")
        except RuntimeError:
            continue
        if isinstance(value, dict) and value.get("ready"):
            if not host or value.get("host") == host:
                return True
            if value.get("host"):
                wrong_host += 1
                if wrong_host >= 2:
                    return False
    return False


def page_text(key, tab_id, pattern):
    """在标签页里按正则抓一段文本（回退路径：接口改了名时用页面 DOM）。"""
    code = (
        "(() => { const t = document.body ? document.body.innerText : '';"
        " const m = t.match(%s);"
        " return JSON.stringify({match: m ? m[1] : null, href: location.href,"
        "   title: document.title}); })()" % json.dumps(pattern)
    )
    raw = eval_js(key, tab_id, code)
    if not isinstance(raw, str):
        return None, {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        return None, {}
    return parsed.get("match"), parsed


def close_leaked_tabs(key, before_ids, since_ms=0, url_part=""):
    """清理本次取数期间新开、却没能关掉的后台标签页。

    `navigate` 超时/异常时，标签页其实已经在浏览器里建好了，但我们拿不到
    tabId，没有 close_tab 调用——2026-12-06 实测 13:49、14:50 各漏一个，用户
    浏览器里攒下 2 个空标签。兜底：取数前先记下已有的同类标签，取完再列一次，
    只关"新出现、且不是用户当前活动标签、且文档创建时间晚于取数开始"的那些，
    绝不碰用户自己开着的页面。

    所有判据都 fail-closed：取数前列不到标签、取数后列不到、或读不到文档
    创建时间，一律跳过不关（宁可留一个也不误关用户的页面）。
    """
    if before_ids is None:
        return          # 取数前就没列成功：宁可不清理，也不能误关用户的页面
    tabs = list_tabs(key)
    if tabs is None:
        return
    active = next((_int_id(t.get("tabId")) for t in tabs if t.get("active")), None)
    for t in tabs:
        tid = _int_id(t.get("tabId"))
        if tid is None or tid in before_ids or tid == active:
            continue
        if url_part and url_part not in (t.get("url") or ""):
            continue
        if since_ms:
            inspect_key = f"inspect-{key}"
            try:
                # evaluate 必须先 attach；用独立的 inspect session 接管，
                # 免得主会话"接管"了用户自己的页面（之后可能被误导航）。
                try:
                    command(inspect_key, "attach_tab", {"tabId": tid})
                except (RuntimeError, OSError):
                    pass
                origin = eval_js(inspect_key, tid, "Math.round(performance.timeOrigin)")
            except RuntimeError:
                continue
            if not isinstance(origin, (int, float)) or origin < since_ms:
                continue      # 读不到创建时间或早于本次取数 → 不能证明是我们开的，不动
        close_tab(key, tid)
