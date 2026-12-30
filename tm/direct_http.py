# -*- coding: utf-8 -*-
"""带浏览器 Cookie 的直连 HTTP。

火山 quota 与千问平台额度都只能靠控制台会话态读取，但取数本身只是普通
HTTP 接口。凭据由 `tm.browser_cookies` 一次性采集，之后全部在这里直连，
不再每轮驱动浏览器（因此不会出现"Kimi 正在调试此浏览器"提示条）。

约定：
- 不自动抛 HTTPError：401/403/跳登录页交给调用方分类成"登录态失效"，
  与网络故障分开，避免把"该重新登录"误报成"WebBridge 不可用"；
- 编码优先用响应头 charset，其次 utf-8、gb18030（千问网关部分文案是 GBK）；
- Cookie 只用于本次请求；Set-Cookie 的合并由调用方决定是否回写。
"""
import ssl
import urllib.error
import urllib.parse
import urllib.request

# 与用户 Edge 的 UA 保持一致；部分控制台会按 UA 返回不同页面
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0")
DEFAULT_TIMEOUT = 25

_SSL_CTX = ssl.create_default_context()


class Response:
    """一次直连请求的结果（HTTP 错误码也算正常返回，不抛异常）。"""

    __slots__ = ("status", "url", "text", "headers")

    def __init__(self, status, url, text, headers):
        self.status = status
        self.url = url
        self.text = text
        self.headers = headers

    def json(self):
        import json
        return json.loads(self.text)


def _decode(raw, headers):
    charset = None
    try:
        charset = headers.get_content_charset()
    except AttributeError:
        charset = None
    encodings = []
    if charset:
        encodings.append(charset)
    encodings.extend(("utf-8", "gb18030"))
    for encoding in encodings:
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", "replace")


def request(method, url, *, cookie, ua=None, referer=None, origin=None,
            body=None, content_type=None, timeout=DEFAULT_TIMEOUT):
    """发一个带 Cookie 的请求，返回 Response（含 4xx/5xx）。"""
    headers = {
        "Cookie": cookie or "",
        "User-Agent": ua or DEFAULT_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    if referer:
        headers["Referer"] = referer
    if origin:
        headers["Origin"] = origin
    data = None
    if body is not None:
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = urllib.parse.urlencode(body).encode("utf-8")
        headers["Content-Type"] = content_type or "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            return Response(resp.status, resp.geturl(),
                            _decode(resp.read(), resp.headers), resp.headers)
    except urllib.error.HTTPError as exc:
        return Response(exc.code, exc.geturl(),
                        _decode(exc.read(), exc.headers), exc.headers)


def cookie_pairs(cookie):
    """把 Cookie 请求头拆成 name -> value（同名后者覆盖前者）。"""
    pairs = {}
    for part in str(cookie or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if name:
            pairs[name] = value.strip()
    return pairs


def join_cookies(pairs):
    return "; ".join(f"{name}={value}" for name, value in pairs.items())


def merge_set_cookie(cookie, headers):
    """把响应里的 Set-Cookie 合并回请求头；返回 (新 Cookie, 是否有变化)。

    控制台偶尔会在响应里轮换会话 cookie（例如会话续期），只读不写会让下一次
    请求用到已失效的旧值。这里只处理单站点场景，不实现 Domain/Path 匹配；
    **保留同名重复项**（火山同一 Cookie 名会因不同 Path 出现两次，按字典压平
    可能把另一个 Path 的值一起改掉）。
    """
    parts = []
    for part in str(cookie or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        parts.append([name.strip(), value.strip()])
    changed = False
    try:
        values = headers.get_all("Set-Cookie") or []
    except AttributeError:
        values = []
    for item in values:
        pair = str(item).split(";", 1)[0]
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        name, value = name.strip(), value.strip()
        if not name:
            continue
        matched = [part for part in parts if part[0] == name]
        if not matched:
            parts.append([name, value])
            changed = True
        elif any(part[1] != value for part in matched):
            for part in matched:
                part[1] = value
            changed = True
    return "; ".join(f"{name}={value}" for name, value in parts), changed
