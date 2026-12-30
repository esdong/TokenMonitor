# -*- coding: utf-8 -*-
"""SCNet（超算互联网）控制台数据：浏览器 Cookie 直连（参考千问/火山模式）。

SCNet 没有面向 API Key 的余额/用量接口（api.scnet.cn 上 Bearer 一律网关
catch-all 401），但控制台网页（www.scnet.cn/ui/console）有准确的官方数据，
且页内请求只靠 Cookie 会话、无需额外签名：

- Token Plan（#/llm/token-plan 页）：
  GET /acx/charge/account/currentuser/tokenplan/list
  → 套餐实例 [{resourceId: "TP-Event-022", usedAmount: 4656.186,
    totalAmount: 50000, unit: "CREDITS", minValidTime, maxExpireTime, status}]
  （1 Credit = 1000 tokens，官方 overview 说明）
- 免费额度/按量（#/llm/free-credit 页）：
  POST /acx/charge/account/llmapi/resource/list/statistics  body {accountId}
  → {list: [{resourceId: "GLM-5.3-Flash", purchaseCount, balance, unit:
    "MTOKENS", expireTime, status}, ...], totalBalance, totalPurchaseCount,
    totalUsed}（数字即 tokens）
  accountId 是团队账号 ID（teamAccountId），控制台 URL 参数可见；作为卡选项
  account_id 配置一次（实测无面向当前用户的自动发现端点，候选路径全部 404）。

2026-12-09 起（对齐火山/千问模式）：
- 日常取数完全不开浏览器：Cookie 由 tm.browser_cookies 一次性采集（DPAPI
  加密落盘），之后 tm.direct_http 直连以上接口；
- 只有 Cookie 缺失/失效时才同步一次登录态（WebBridge 后台标签，用完即关）；
  失败有 6 小时冷却，「立即更新」可强制重试；
- 抓取结果落盘 data/scnet_plan_b.json 与 data/scnet_api_b.json（各自独立成败，
  失败保留上次数据，只写 lastError/lastTryAt）。

2026-12-17 起曾只保留账号 B；2026-12-22 恢复账号 A（SCNet-Max 免费额度）：
- Cookie 键 `scnet-console-b` / `scnet-console-a`，缓存 `data/scnet_plan_<account>.json`
  与 `data/scnet_api_<account>.json`，缓存内 account = "b" / "a"；
- 账号 A/B 都允许自动采集当前浏览器（Edge）里登录的那个账号，也支持手动导入：
      python -m tm.scnet_scrape --import-cookie a   （或 b）
  （从标准输入/getpass 读，不进 shell 历史；--cookie-file 可读文件）。
- 自动采集后用该账号配置的 `account_id` 调一次 statistics 校验归属：
  浏览器登录的是另一个账号时接口返回无权限，校验失败就拒绝写盘并保留旧
  Cookie（避免把 A 的登录态写进 B，或反之）。所以切换浏览器账号后，先让
  浏览器停在要同步的那个账号，再点对应卡片的「立即更新」。
"""
import argparse
import getpass
import json
import os
import sys
import threading

from sources import now_ms
from tm import browser_cookies, direct_http, silent_browser
from tm.bridge_supervisor import bridge_status
from tm.browser_cookies import browser_name  # noqa: F401  兼容既有引用
from tm.config import normalize_account

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
PLAN_CACHE = os.path.join(DATA_DIR, "scnet_plan_b.json")   # 账号 B
API_CACHE = os.path.join(DATA_DIR, "scnet_api_b.json")     # 账号 B
_WRITE_LOCK = threading.Lock()

KEY = "scnet-console-b"               # 账号 B 的登录态存储键（DPAPI 加密）
DEFAULT_ACCOUNT = "b"
# 允许从当前浏览器自动采集登录态的账号。采集后还会用各自 account_id 校验
# statistics 权限归属（见 _verify_captured_account），防止把 A 的登录态写成 B。
CAPTURE_ACCOUNTS = frozenset({"a", "b"})
TITLE = "[TokenMonitor] SCNet 控制台"
CONSOLE_ORIGIN = "https://www.scnet.cn"
CONSOLE_URL = CONSOLE_ORIGIN + "/ui/console/index.html#/llm/token-plan"
CONSOLE_HOST = "www.scnet.cn"
ACX = CONSOLE_ORIGIN + "/acx"
TP_LIST_API = ACX + "/charge/account/currentuser/tokenplan/list"
TP_OVERVIEW_API = ACX + "/llm/api/package/overview?packageType=TokenPlan"
STATS_API = ACX + "/charge/account/llmapi/resource/list/statistics"

MAX_AGE_MS = 10 * 60_000      # 拿不到卡片档位时的兜底
RETRY_MS = 5 * 60_000
FIRST_DELAY_S = 60
CHECK_S = 30
STALE_MS = 24 * 3600_000      # 缓存超过 24h 卡片标「快照陈旧」

# 页内调用验证过：这些接口只认 Cookie 会话，无 CSRF/签名要求；
# direct_http 的 Accept/Accept-Language 已与控制台请求等价


class ManualCookieRequiredError(RuntimeError):
    """该账号不允许自动采集，只能用 --import-cookie 手动导入登录态。"""


def _safe_slug(account):
    slug = "".join(ch for ch in str(account or "")
                   if ch.isalnum() or ch in "-_")
    return slug or DEFAULT_ACCOUNT


def account_spec(account=None):
    """账号 → Cookie 键 / 缓存路径 / 是否允许自动采集（每次现算，便于测试替换）。

    账号 A 与 B 都允许自动采集（采集结果经 account_id 校验归属）；未知标识
    也给出确定路径，但禁止自动采集，避免误用浏览器登录态。
    """
    name = normalize_account(account)
    if name == DEFAULT_ACCOUNT:
        plan_cache, api_cache, cookie_key = PLAN_CACHE, API_CACHE, KEY
        label = "账号 B"
    else:
        slug = _safe_slug(name)
        plan_cache = os.path.join(DATA_DIR, f"scnet_plan_{slug}.json")
        api_cache = os.path.join(DATA_DIR, f"scnet_api_{slug}.json")
        cookie_key = f"scnet-console-{slug}"
        label = f"账号 {name.upper()}"
    return {
        "account": name,
        "label": label,
        "cookie_key": cookie_key,
        "plan_cache": plan_cache,
        "api_cache": api_cache,
        "capture": name in CAPTURE_ACCOUNTS,
    }


def import_hint(account=None):
    return f"python -m tm.scnet_scrape --import-cookie {normalize_account(account)}"


def load_plan_cache(account=None):
    return _load_cache(account_spec(account)["plan_cache"])


def load_api_cache(account=None):
    return _load_cache(account_spec(account)["api_cache"])


def _load_cache(path):
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and (data.get("fetchedAt") or data.get("lastError")):
            return data
    except (OSError, ValueError):
        pass
    return None


def _save_cache(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with _WRITE_LOCK:
        tmp = path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass


def _record_failure(which, message, browser=None, account=None):
    """抓取失败：保留上次成功数据，只记录失败原因与尝试时间（参考千问）。"""
    spec = account_spec(account)
    path = spec["plan_cache"] if which in ("plan", "both") else spec["api_cache"]
    for target in ({spec["plan_cache"], spec["api_cache"]} if which == "both" else {path}):
        cache = _load_cache(target) or {}
        cache["account"] = spec["account"]
        cache["lastError"] = str(message or "抓取失败")[:240]
        cache["lastTryAt"] = now_ms()
        if browser:
            cache["lastBrowser"] = browser
        state = bridge_status()
        if state is None or not state.get("running"):
            cache["lastBridgeState"] = "daemon_down"
        elif not state.get("extension_connected"):
            cache["lastBridgeState"] = "no_extension"
        else:
            cache["lastBridgeState"] = "ok"
        _save_cache(target, cache)


def _auth_failed(response):
    """登录态失效判定：401/403 或网关返回登录相关文案。"""
    if response.status in (401, 403):
        return True
    text = (response.text or "")[:500]
    return ("未登录" in text or "login" in text.lower()
            or response.status in (302, 301))


def _fetch_tp(cookie, ua):
    """Token Plan：套餐实例 + 套餐目录。返回 (payload, error, auth_failed, headers)。"""
    out = {}
    headers = None
    for name, url in (("instances", TP_LIST_API), ("catalog", TP_OVERVIEW_API)):
        response = direct_http.request(
            "GET", url, cookie=cookie, ua=ua,
            referer=CONSOLE_URL, origin=CONSOLE_ORIGIN)
        headers = response.headers
        if _auth_failed(response):
            return None, f"{name} 接口返回 HTTP {response.status}（登录态失效）", True, headers
        if response.status != 200:
            return None, f"{name} 接口返回 HTTP {response.status}", False, headers
        try:
            payload = json.loads(response.text)
        except ValueError:
            return None, f"{name} 接口返回的不是 JSON", False, headers
        if str(payload.get("code")) != "0":
            return None, f"{name} 接口报错：{payload.get('msg')}", False, headers
        out[name] = payload.get("data")
    out["ua"] = ua
    return out, None, False, headers


def _fetch_stats(cookie, ua, account_id):
    """免费额度/按量资源包清单。accountId 由卡选项 account_id 提供。"""
    account_id = str(account_id or "").strip()
    if not account_id:
        return None, "未配置 accountId（SCNet 团队账号 ID，见 free-credit 页 statistics 请求体）", False, None
    response = direct_http.request(
        "POST", STATS_API, cookie=cookie, ua=ua,
        referer=CONSOLE_URL, origin=CONSOLE_ORIGIN,
        body=json.dumps({"accountId": account_id}),
        content_type="application/json")
    headers = response.headers
    if _auth_failed(response):
        return None, f"statistics 接口返回 HTTP {response.status}（登录态失效）", True, headers
    if response.status != 200:
        return None, f"statistics 接口返回 HTTP {response.status}", False, headers
    try:
        payload = json.loads(response.text)
    except ValueError:
        return None, "statistics 接口返回的不是 JSON", False, headers
    if str(payload.get("code")) != "0":
        return None, f"statistics 接口报错：{payload.get('msg')}", False, headers
    return payload.get("data"), None, False, headers


def _trigger_capture(session, tab_id):
    """在后台标签页里触发一次控制台同源请求，供 network 抓包取 Cookie。"""
    status, _text = silent_browser.fetch_text(session, tab_id,
                                              "/acx/charge/account/currentuser/tokenplan/list")
    if status in (401, 403):
        raise browser_cookies.LoginRequiredError("SCNet 控制台返回 401（浏览器里未登录）")
    if status != 200:
        raise RuntimeError(f"SCNet 控制台接口返回 HTTP {status}")


def _verify_captured_account(cookie, ua, account_id, spec):
    """确认捕获的浏览器登录态确实能访问目标账号的 statistics。

    同一浏览器同一时间只登录一个 SCNet 账号；如果当前登录的是另一个账号，
    用目标 accountId 请求 statistics 会被官方网关拒绝（实测返回
    `code=CHARGE010006 无权限访问`），这里就拒绝写入，避免把 A 的 Cookie
    存到 B 的键下（或反之）。返回已取到的 `{"stats", "headers"}` 供后续复用。
    """
    account_id = str(account_id or "").strip()
    if not account_id:
        return None
    stats, error, auth_failed, headers = _fetch_stats(cookie, ua, account_id)
    if stats is None:
        if auth_failed:
            raise browser_cookies.LoginRequiredError(
                f"捕获的登录态无法访问{spec['label']}：请确认浏览器已登录"
                f"该账号的控制台后点「立即更新」")
        raise browser_cookies.LoginRequiredError(
            f"当前浏览器登录的不是{spec['label']}（{error}）："
            f"请把浏览器切换到该账号后点「立即更新」")
    records = _stats_resources(stats)
    ids = {str(item.get("accountId") or "").strip()
           for item in (records or []) if isinstance(item, dict)}
    ids.discard("")
    if ids and account_id not in ids:
        raise browser_cookies.LoginRequiredError(
            f"当前浏览器登录的不是{spec['label']}（控制台返回的 accountId "
            f"不匹配）：请把浏览器切换到该账号后点「立即更新」")
    return {"stats": stats, "headers": headers}


def _capture(spec, force=False, account_id=None):
    if not spec["capture"]:
        raise ManualCookieRequiredError(
            f"{spec['label']} 不支持自动采集控制台登录态；"
            f"请手动导入：{import_hint(spec['account'])}")
    validate = None
    if str(account_id or "").strip():
        account_id = str(account_id).strip()

        def validate(cookie, ua, _account_id=account_id, _spec=spec):
            return _verify_captured_account(cookie, ua, _account_id, _spec)

    return browser_cookies.capture(
        spec["cookie_key"], url=CONSOLE_URL, expect_host=CONSOLE_HOST,
        trigger=_trigger_capture, filter_substr="tokenplan/list",
        title=TITLE, url_part="scnet.cn", force=force, validate=validate,
    )


def _merge_cookie(spec, cookie, ua, browser, headers):
    if cookie is None:
        return
    new_cookie, changed = direct_http.merge_set_cookie(cookie, headers)
    if changed:
        browser_cookies.put(spec["cookie_key"], new_cookie, ua=ua, browser=browser)


def _save_plan(spec, payload, browser, note_cookie=None, ua=None, headers=None):
    if note_cookie is not None:
        _merge_cookie(spec, note_cookie, ua, browser, headers)
    _save_cache(spec["plan_cache"], {
        "fetchedAt": now_ms(),
        "source": "cookie-direct",
        "account": spec["account"],
        "accountLabel": spec["label"],
        "browser": browser,
        "instances": payload.get("instances"),
        "catalog": payload.get("catalog"),
        "note": ("www.scnet.cn Token Plan 控制台接口（浏览器 Cookie 直连，"
                 "官方准确值；只有登录态失效时才同步一次 Cookie）"),
    })
    print(f"[scnet-scrape] Token Plan 已更新（{spec['label']}，{browser or '浏览器 Cookie'}）",
          file=sys.stderr)


def _stats_resources(payload):
    """statistics 接口的资源包清单。

    官方响应 `data` 里资源明细的键是 `records`（实测 2026-12-24，同时带
    pages/total）；旧版/旧测试夹具用 `list`。只取其中一个时，另一形态会被
    存成 None，适配器就把"已成功同步"误判成"控制台数据尚未同步"。
    """
    for key in ("records", "list"):
        items = (payload or {}).get(key)
        if isinstance(items, list):
            return items
    return None


def _save_stats(spec, payload, browser, note_cookie=None, ua=None, headers=None):
    if note_cookie is not None:
        _merge_cookie(spec, note_cookie, ua, browser, headers)
    _save_cache(spec["api_cache"], {
        "fetchedAt": now_ms(),
        "source": "cookie-direct",
        "account": spec["account"],
        "accountLabel": spec["label"],
        "browser": browser,
        "accountIdUsed": True,
        "resources": _stats_resources(payload),
        "totalBalance": payload.get("totalBalance"),
        "totalPurchaseCount": payload.get("totalPurchaseCount"),
        "totalUsed": payload.get("totalUsed"),
        "note": ("www.scnet.cn free-credit 控制台接口（浏览器 Cookie 直连，"
                 "官方准确值）"),
    })
    print(f"[scnet-scrape] 免费额度/按量已更新（{spec['label']}，{browser or '浏览器 Cookie'}）",
          file=sys.stderr)


_scrape_lock = threading.Lock()


def _manual_cookie_failure(spec):
    """非保留账号（不支持自动采集）：没有可用 Cookie 时的统一失败说明。"""
    if browser_cookies.get(spec["cookie_key"]):
        return (f"{spec['label']} 的控制台登录态已失效，请重新导入："
                f"{import_hint(spec['account'])}")
    return (f"{spec['label']} 尚未导入控制台 Cookie，请登录该账号后导入："
            f"{import_hint(spec['account'])}")


def _scrape(force_capture=False, account_id=None, account=None):
    """先直连后采集；plan 与 api 两路独立成败（同一账号的 Cookie 会话）。"""
    spec = account_spec(account)
    entry = browser_cookies.get(spec["cookie_key"])
    browser = (entry or {}).get("browser")
    cookie = (entry or {}).get("cookie") if entry and not browser_cookies.is_expired(entry) else None
    results = {"plan": None, "api": None}

    if cookie:
        payload, error, auth_failed, headers = _fetch_tp(cookie, (entry or {}).get("ua"))
        if payload is not None:
            _save_plan(spec, payload, browser or "浏览器", cookie,
                       (entry or {}).get("ua"), headers)
            results["plan"] = True
        elif auth_failed:
            cookie = None          # 登录态失效：走采集流程
        else:
            print(f"[scnet-scrape] {error}", file=sys.stderr)
            _record_failure("plan", error, browser, spec["account"])
        if cookie:
            stats, error, auth_failed, headers = _fetch_stats(cookie, (entry or {}).get("ua"),
                                                              account_id)
            if stats is not None:
                _save_stats(spec, stats, browser or "浏览器", cookie,
                            (entry or {}).get("ua"), headers)
                results["api"] = True
            elif auth_failed:
                cookie = None
            else:
                print(f"[scnet-scrape] {error}", file=sys.stderr)
                _record_failure("api", error, browser, spec["account"])

    if results["plan"] is not None and results["api"] is not None:
        return results            # 两路都直连成功，无需浏览器

    if not spec["capture"]:
        # 非保留账号：绝不自动开标签采集（会拿到当前浏览器登录的账号 B）。
        message = _manual_cookie_failure(spec)
        print(f"[scnet-scrape] {message}", file=sys.stderr)
        for part in ("plan", "api"):
            if results[part] is None:
                _record_failure(part, message, browser, spec["account"])
        return results

    # 登录态缺失/失效：同步一次 Cookie 后重试失败的那几路。传 account_id
    # 让采集流程先校验浏览器登录态确实属于本账号，再落盘/取数。
    try:
        captured = _capture(spec, force=force_capture, account_id=account_id)
    except (browser_cookies.LoginRequiredError, browser_cookies.CaptureCoolingDownError,
            RuntimeError, OSError) as exc:
        print(f"[scnet-scrape] 同步登录态失败: {exc}", file=sys.stderr)
        for part in ("plan", "api"):
            if results[part] is None:
                _record_failure(part, str(exc), browser, spec["account"])
        return results or None

    ua = captured.get("ua")
    browser = captured.get("browser") or browser
    # 新采集的登录态必须写回；否则这一轮用新 Cookie 取完数后，磁盘里仍是
    # 已 401 的旧 Cookie，下一轮又得开浏览器标签重新采集（千问/火山同款路径）。
    if captured.get("cookie"):
        browser_cookies.put(spec["cookie_key"], captured["cookie"], ua=ua,
                            browser=browser,
                            note=f"自动同步 {spec['label']} 控制台登录态")
    if results["plan"] is None:
        payload, error, _auth, headers = _fetch_tp(captured["cookie"], ua)
        if payload is not None:
            _save_plan(spec, payload, browser, captured["cookie"], ua, headers)
            results["plan"] = True
        else:
            print(f"[scnet-scrape] {error}", file=sys.stderr)
            _record_failure("plan", error, browser, spec["account"])
    if results["api"] is None:
        verified = captured.get("validated") if isinstance(captured.get("validated"), dict) else {}
        stats = verified.get("stats")
        headers = verified.get("headers")
        error = None
        if stats is None:
            stats, error, _auth, headers = _fetch_stats(captured["cookie"], ua, account_id)
        if stats is not None:
            _save_stats(spec, stats, browser, captured["cookie"], ua, headers)
            results["api"] = True
        else:
            print(f"[scnet-scrape] {error}", file=sys.stderr)
            _record_failure("api", error, browser, spec["account"])
    return results


def scrape_once(force_capture=False, account_id=None, account=None):
    """尝试抓取一个账号（加锁防并发）；返回 {"plan": bool|None, "api": bool|None}。"""
    if not _scrape_lock.acquire(blocking=False):
        return None
    try:
        return _scrape(force_capture=force_capture, account_id=account_id,
                       account=account)
    finally:
        _scrape_lock.release()


def _scnet_instances(config):
    return [inst for inst in (config or {}).get("instances", [])
            if str(inst.get("type", "")).startswith("scnet")]


def _account_of(inst):
    return normalize_account(((inst or {}).get("options") or {}).get("account"))


def _account_id_for(config, account):
    """同一账号的 accountId 可能在另一张卡上（Token Plan 卡通常不填）。"""
    target = normalize_account(account)
    for inst in _scnet_instances(config):
        if _account_of(inst) != target:
            continue
        value = str(((inst.get("options") or {}).get("account_id")) or "").strip()
        if value:
            return value
    return None


def scrape_on_refresh(inst_id=None, config=None, monitor=None):
    """用户点「立即更新/刷新」时抓一次（后台线程；手动刷新跳过采集冷却）。

    合并卡片的「立即更新」按钮传的是成员 ID 逗号列表（如
    `scnet-api-b,scnet-api-a`），因此这里必须逐个解析；只匹配单个 id 会让
    合并卡点击静默失效（2026-12-24 实测）。

    抓取完成后再通知 monitor 刷新对应实例：`/api/refresh` 会立刻触发一次
    轮询，若采集需要开浏览器（数秒），那次轮询可能在缓存写入前就读完旧
    缓存，必须补一次刷新才能让卡片及时显示新数据。
    """
    instances = _scnet_instances(config)
    if not instances:
        return False
    if inst_id in (None, "all"):
        targets = instances
    else:
        wanted = {part.strip() for part in str(inst_id).split(",") if part.strip()}
        targets = [i for i in instances if i.get("id") in wanted]
        if not targets:
            return False
    if _scrape_lock.locked():
        return False
    # 同账号只抓一次；accountId 从该账号的任意一张卡取。
    accounts = []
    for inst in targets:
        account = _account_of(inst)
        if account not in accounts:
            accounts.append(account)
    jobs = [(account, _account_id_for(config, account)) for account in accounts]

    def run():
        try:
            for account, account_id in jobs:
                try:
                    scrape_once(force_capture=True, account_id=account_id, account=account)
                except Exception as exc:  # noqa: BLE001
                    print(f"[scnet-scrape] {exc}", file=sys.stderr)
                    _record_failure("both", str(exc), account=account)
        finally:
            if monitor is not None:
                target_ids = ",".join(str(inst.get("id")) for inst in targets
                                      if inst.get("id"))
                try:
                    monitor.request_refresh(target_ids)
                except (AttributeError, RuntimeError, OSError):
                    pass

    threading.Thread(target=run, name="scnet-scrape-refresh", daemon=True).start()
    return True


def _account_id_from_config(config, inst_id=None):
    """取某个 scnet 实例所属账号的 accountId（兼容旧调用：不指定实例取第一个）。

    同一账号的 Token Plan / 免费额度卡共用 accountId；账号 A 与 B 各自独立，
    不会回退到其它账号。
    """
    if inst_id not in (None, "all"):
        inst = next((i for i in _scnet_instances(config) if i.get("id") == inst_id), None)
        if inst is not None:
            return _account_id_for(config, _account_of(inst))
    for inst in _scnet_instances(config):
        value = str(((inst.get("options") or {}).get("account_id")) or "").strip()
        if value:
            return value
    return None


class ScnetConsoleScraper(threading.Thread):
    """跟随卡片档位直连抓取（活跃 2 / 主卡 5 / 聚合 10 分钟；不开浏览器）；
    每个账号独立判到期、独立重试，只在配置了 scnet_* 实例时工作。"""

    def __init__(self, monitor=None):
        super().__init__(name="scnet-scrape", daemon=True)
        self.monitor = monitor
        self.stop_flag = threading.Event()
        self.last_try_ms = {}         # account -> 上次尝试时间（互不拖累）

    def stop(self):
        self.stop_flag.set()

    def _instances(self):
        instances = (self.monitor.cfg.get("instances") if self.monitor else None) or []
        return [i for i in instances
                if str(i.get("type", "")).startswith("scnet") and i.get("enabled", True)]

    def _instance_ids(self):
        return [i.get("id") for i in self._instances()]

    def _accounts(self):
        out = []
        for inst in self._instances():
            account = _account_of(inst)
            if account not in out:
                out.append(account)
        return out

    def _account_id(self, account=None):
        if account is not None:
            return _account_id_for(self.monitor.cfg if self.monitor else None, account)
        return _account_id_from_config(self.monitor.cfg if self.monitor else None)

    def _max_age_ms(self, account=None):
        """跟随卡片的刷新档位；同一账号取该账号卡片里最短的一档。"""
        best = None
        for inst in self._instances():
            if account is not None and _account_of(inst) != account:
                continue
            iid = inst.get("id")
            if self.monitor is not None:
                try:
                    seconds = self.monitor.refresh_interval(iid)
                except (AttributeError, KeyError, TypeError):
                    seconds = None
                if isinstance(seconds, (int, float)) and 30 <= seconds <= 24 * 3600:
                    best = seconds if best is None else min(best, seconds)
        return int(best * 1000) if best else MAX_AGE_MS

    def _account_due(self, account):
        max_age = self._max_age_ms(account)
        for cache in (load_plan_cache(account), load_api_cache(account)):
            fetched = int((cache or {}).get("fetchedAt") or 0)
            if not fetched or now_ms() - fetched >= max_age:
                return True
        return False

    def due(self):
        return any(self._account_due(account) for account in self._accounts())

    def _refresh_monitor(self):
        if self.monitor is None:
            return
        for iid in self._instance_ids():
            self.monitor.request_refresh(iid)

    def run(self):
        if self.stop_flag.wait(FIRST_DELAY_S):
            return
        while not self.stop_flag.is_set():
            for account in self._accounts():
                if not self._account_due(account):
                    continue
                last = self.last_try_ms.get(account, 0)
                if now_ms() - last < RETRY_MS:
                    continue
                self.last_try_ms[account] = now_ms()
                try:
                    scrape_once(account_id=self._account_id(account), account=account)
                    self._refresh_monitor()
                except (RuntimeError, OSError, ValueError) as exc:
                    print(f"[scnet-scrape] {exc}", file=sys.stderr)
            self.stop_flag.wait(CHECK_S)


# ---------------------------------------------------------------- 手工导入 CLI
def _read_cookie_from_stdin():
    if sys.stdin is not None and sys.stdin.isatty():
        try:
            return getpass.getpass("粘贴 SCNet Cookie（输入不回显）：")
        except (EOFError, KeyboardInterrupt):
            return ""
    return sys.stdin.readline() if sys.stdin is not None else ""


def _import_cookie(account, cookie, ua=None):
    cookie = str(cookie or "").strip()
    if not cookie:
        raise SystemExit("Cookie 为空，未写入")
    if "\n" in cookie or "\r" in cookie:
        raise SystemExit("Cookie 里含换行（粘贴可能被折行）；请确认是一整行后再导入")
    if "=" not in cookie:
        raise SystemExit("Cookie 不含 name=value，未写入")
    spec = account_spec(account)
    browser_cookies.put(spec["cookie_key"], cookie, ua=ua, browser="manual",
                        note=f"手动导入 {spec['label']} 控制台登录态")
    names = sorted({part.split("=", 1)[0].strip() for part in cookie.split(";")
                    if "=" in part})
    print(f"已写入 {spec['label']}（{len(cookie)} 字符，{len(names)} 个 cookie: "
          f"{', '.join(names)}）", file=sys.stderr)
    return 0


def _print_status():
    payload = {}
    for account in ("a", DEFAULT_ACCOUNT):
        spec = account_spec(account)
        entry = browser_cookies.get(spec["cookie_key"]) or {}
        plan = load_plan_cache(account) or {}
        api = load_api_cache(account) or {}
        payload[spec["account"]] = {
            "label": spec["label"],
            "cookie": {"capturedAt": entry.get("capturedAt"),
                       "browser": entry.get("browser")} if entry else None,
            "planCache": {"fetchedAt": plan.get("fetchedAt"),
                          "lastError": plan.get("lastError")} if plan else None,
            "apiCache": {"fetchedAt": api.get("fetchedAt"),
                         "lastError": api.get("lastError")} if api else None,
        }
    print(json.dumps(payload, ensure_ascii=False, indent=1))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="SCNet 控制台登录态工具（不打印 Cookie）")
    parser.add_argument("--import-cookie", metavar="ACCOUNT",
                        help="从标准输入/getpass 导入该账号的 Cookie（a 或 b）")
    parser.add_argument("--cookie-file", metavar="PATH",
                        help="与 --import-cookie 搭配：从文件读取 Cookie（避免回显）")
    parser.add_argument("--ua", metavar="UA", default=None,
                        help="与 --import-cookie 搭配：浏览器 User-Agent（可选）")
    parser.add_argument("--forget", metavar="ACCOUNT",
                        help="删除该账号的登录态（下次需重新导入/登录）")
    parser.add_argument("--status", action="store_true", help="查看账号 A/B 登录态与缓存状态")
    args = parser.parse_args(argv)

    if args.status or not (args.import_cookie or args.forget):
        return _print_status()
    if args.forget:
        spec = account_spec(args.forget)
        browser_cookies.remove(spec["cookie_key"])
        print(f"已删除 {spec['label']} 的登录态", file=sys.stderr)
        return 0
    if args.cookie_file:
        with open(args.cookie_file, encoding="utf-8") as fh:
            cookie = fh.read()
    else:
        cookie = _read_cookie_from_stdin()
    return _import_cookie(args.import_cookie, cookie, args.ua)


if __name__ == "__main__":  # pragma: no cover - 手工排查用
    sys.exit(main())
