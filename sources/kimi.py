"""Kimi Coding Plan 与会员月度共享额度。"""
import atexit
import base64
import calendar as _calendar
import datetime as _dt
import json
import shutil
import socket
import subprocess
import threading
import time
import urllib.error

from . import (BaseAdapter, Result, attach_activity, client_activity_for_host, epoch_ms,
               first_present, fmt_error, gateway_key_activity, http_json, kimi_wire_activity,
               make_percent_window, make_window, now_ms,
               is_primary_key_env, subscription_key_activity)

HOSTS = {"china": "https://api.kimi.com", "international": "https://api.kimi.ai"}
WEB_HOSTS = {"china": "https://www.kimi.com", "international": "https://www.kimi.ai"}
WEB_STATS_URL = "/apiv2/kimi.gateway.membership.v2.MembershipService/GetSubscriptionStats"
# 网页登录态的 refresh_token 换 access_token（2026-11-23 实测：同一 refresh_token 可反复使用）
AUTH_REFRESH_URL = "https://auth.kimi.com/api/account.gateway.v1.AuthService/RefreshToken"
_CLI_SERVER = {"process": None, "token": None, "port": None, "lock": threading.Lock()}
_WEB_TOKEN_CACHE = {}   # web_token(原始) -> {"accessToken": str, "expireAt": epoch秒, "refreshToken": str}
_WEB_REFRESH_LATEST = {}  # web_token(原始) -> 最新 refresh_token（服务端每次刷新都会轮换）


def _stop_cli_server():
    process = _CLI_SERVER.get("process")
    if process and process.poll() is None:
        process.terminate()


atexit.register(_stop_cli_server)
TIME_UNITS = {
    "TIME_UNIT_MINUTE": 1, "TIME_UNIT_HOUR": 60, "TIME_UNIT_DAY": 1440,
    "TIME_UNIT_WEEK": 10080, "TIME_UNIT_MONTH": 43200,
}


def num_or_none(v):
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def window_label(duration_min, idx):
    if duration_min:
        if 250 <= duration_min <= 400:
            return "5小时"
        if 9500 <= duration_min <= 11000:
            return "7天"
        if 40000 <= duration_min <= 46000:
            return "每月"
        if duration_min % 1440 == 0 and duration_min >= 1440:
            return f"{duration_min // 1440}天"
        if duration_min % 60 == 0:
            return f"{duration_min // 60}小时"
        return f"{duration_min}分钟"
    return f"窗口{idx + 1}"


def _jwt_claims(token):
    """解码 JWT payload（失败返回 None）。用于区分 access / refresh token 与过期时间。"""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return None
    segment = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def web_access_token(web_token):
    """网页授权：refresh_token → 15 分钟 access_token（按 token 缓存到过期前 60 秒）。

    - 直接填 access_token 且未过期时原样使用；
    - refresh_token 走 auth.kimi.com 的 RefreshToken；实测同一 refresh_token 可反复换取，
      因此不会与浏览器端的登录态互相踢下线；服务端返回的新 refresh_token 会由
      server.py 安全回写本地配置，避免长期使用后失效。
    """
    web_token = str(web_token or "").strip()
    if not web_token:
        raise RuntimeError("未填写网页授权")
    now = int(time.time())
    cached = _WEB_TOKEN_CACHE.get(web_token)
    if cached and cached["expireAt"] > now + 60:
        return cached["accessToken"]
    claims = _jwt_claims(web_token)
    if claims and claims.get("typ") == "access":
        exp = int(claims.get("exp") or 0)
        if exp > now + 60:
            _WEB_TOKEN_CACHE[web_token] = {"accessToken": web_token, "expireAt": exp}
            return web_token
        raise RuntimeError("网页 access_token 已过期，请改填 refresh_token")
    try:
        data, _raw = http_json(
            "POST", AUTH_REFRESH_URL, timeout=20, body={"refresh_token": web_token},
            headers={"Accept": "*/*", "connect-protocol-version": "1",
                     "Origin": "https://www.kimi.com", "Referer": "https://www.kimi.com/"})
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(fmt_error(exc, limit=300)) from None
    access = data.get("accessToken") if isinstance(data, dict) else None
    if not access:
        raise RuntimeError(f"刷新返回异常: {json.dumps(data, ensure_ascii=False)[:200]}")
    # 服务端每次刷新都会轮换 refresh_token：旧 token 仍可用但寿命更短，
    # 记录最新值供 server.py 回写配置，避免长期使用后彻底失效。
    rotated = data.get("refreshToken") if isinstance(data, dict) else None
    exp = (_jwt_claims(access) or {}).get("exp")
    entry = {
        "accessToken": access,
        "expireAt": int(exp) if isinstance(exp, (int, float)) else now + 900,
        "refreshToken": rotated,
    }
    if rotated:
        _WEB_REFRESH_LATEST[web_token] = rotated
        # 轮换后的新 refresh_token 也共用这个 access_token，下次轮询直接命中缓存
        _WEB_TOKEN_CACHE[rotated] = entry
        _WEB_REFRESH_LATEST[rotated] = rotated
    _WEB_TOKEN_CACHE[web_token] = entry
    return access


class KimiAdapter(BaseAdapter):
    type_id = "kimi"

    @staticmethod
    def _activity_extras(instance):
        """「上次调用」：默认 Key 可用本机会话/CLI 日志；第二把 Key 只认该 Key 的路径。

        - 网关：按卡片 options.key_env 的 LiteLLM 部署标签过滤（缺标签 fail-closed）；
        - 客户端：有 api_key 时按 Key 值精确反查各客户端配置，避免把另一把 Key
          的调用算到这张卡；没有 Key 的默认实例才回退 host 级归因；
        - Kimi Code 本机 wire.jsonl 没有 Key 维度，仅默认 Key 实例可使用。
        """
        candidates = []
        api_key = str(((instance or {}).get("credentials") or {}).get("api_key") or "").strip()
        if is_primary_key_env(instance):
            session_at = kimi_wire_activity(contains=("kimi-code/",))
            if session_at:
                candidates.append((session_at, "Kimi Code 会话日志 usage.record"))
        try:
            if api_key:
                for at, label in subscription_key_activity(
                        api_key, host_patterns=("api.kimi.com", "api.kimi.ai"),
                        path_patterns=("/coding*",)):
                    candidates.append((at, label))
            elif is_primary_key_env(instance):
                for at, label in client_activity_for_host(
                        ("api.kimi.com", "api.kimi.ai"), path_patterns=("/coding*",)):
                    candidates.append((at, label))
        except Exception:  # noqa: BLE001 客户端日志不可读不影响额度查询
            pass
        try:
            gateway_at = gateway_key_activity("kimi", instance)
            if gateway_at:
                candidates.append((gateway_at,
                                   "LiteLLM Gateway SpendLogs（Kimi Coding 实际部署）"))
        except Exception:  # noqa: BLE001
            pass
        if not candidates:
            return {}
        at, source = max(candidates, key=lambda item: item[0])
        return attach_activity({}, at, source)

    def _fetch_api_usage(self, instance, api_key):
        opts = instance.get("options", {}) or {}
        region = opts.get("region") or "china"
        url = HOSTS.get(region, HOSTS["china"]) + "/coding/v1/usages"
        start = now_ms()
        try:
            data, raw = http_json("GET", url, headers={
                "Authorization": f"Bearer {api_key}", "Accept": "application/json",
                "User-Agent": "TokenMonitor/1.0"})
        except Exception as exc:  # noqa: BLE001
            # 带上 HTTP 状态码：401/403 是 Key 失效（账号状态），不是接口故障
            code = exc.code if isinstance(exc, urllib.error.HTTPError) else None
            return None, fmt_error(exc), raw if 'raw' in locals() else None, code
        return data, None, raw, None

    def _parse_api_usage(self, data, raw, start):
        ratio_windows = []
        ratios = data.get("usages") if isinstance(data, dict) else None
        for name, key, label in (("limit_5h", "five_hour", "5小时"),
                                 ("limit_7d", "weekly", "7天"),
                                 ("limit_month_total", "monthly_total", "每月")):
            item = ratios.get(name) if isinstance(ratios, dict) else None
            if not isinstance(item, dict):
                continue
            used_ratio = num_or_none(item.get("used_ratio"))
            if used_ratio is None:
                continue
            percent = used_ratio * 100.0
            ratio_windows.append(make_percent_window(
                key, label, percent,
                reset_at=epoch_ms(first_present(item, ["reset_time", "resetTime", "resetAt"])),
            ))

        member_windows = []
        usage = data.get("usage") if isinstance(data, dict) else None
        if isinstance(usage, dict) and usage.get("limit") is not None:
            member_windows.append(make_window(
                "member_cycle", "会员周期",
                used=first_present(usage, ["used", "currentValue"]),
                limit=first_present(usage, ["limit", "total", "quota"]),
                unit="配额",
                remaining=first_present(usage, ["remaining", "remainingQuota"]),
                reset_at=epoch_ms(first_present(usage, ["resetTime", "resetAt"])),
            ))
        short_windows = []
        limits = data.get("limits") if isinstance(data, dict) else None
        if isinstance(limits, list):
            for i, entry in enumerate(limits):
                if not isinstance(entry, dict):
                    continue
                detail = entry.get("detail") if isinstance(entry.get("detail"), dict) else entry
                win = entry.get("window") if isinstance(entry.get("window"), dict) else {}
                duration = first_present(win, ["duration", "durationMinutes"])
                unit_name = win.get("timeUnit", "TIME_UNIT_MINUTE")
                dur_min = num_or_none(duration)
                if dur_min is not None:
                    dur_min *= TIME_UNITS.get(unit_name, 1)
                if first_present(detail, ["limit", "total", "quota"]) is None:
                    continue
                short_windows.append(make_window(
                    f"short_{i}", window_label(dur_min, i),
                    used=first_present(detail, ["used", "currentValue"]),
                    limit=first_present(detail, ["limit", "total", "quota"]),
                    unit="配额",
                    remaining=first_present(detail, ["remaining", "remainingQuota"]),
                    reset_at=epoch_ms(first_present(detail, ["resetTime", "reset_time", "resetAt"])),
                ))
        windows = list(ratio_windows)
        for candidate in member_windows + short_windows:
            # 2026-12-24：上游 usages 已不返回 limit_7d，但 usage/limits 仍下发只有
            # limit+remaining、没有 used 的配额窗口；没有用量的窗口不能渲染成 0.0%
            # 和「已用 — / 共 100 配额」（原逻辑只看 resetAt+percent 去重，去不掉）。
            if candidate.get("percent") is None:
                continue
            duplicate = any(
                candidate.get("resetAt") and primary.get("resetAt")
                and abs(candidate["resetAt"] - primary["resetAt"]) <= 5000
                and abs((candidate.get("percent") or 0) - (primary.get("percent") or 0)) <= 1.0
                for primary in ratio_windows
            )
            if not duplicate:
                windows.append(candidate)

        extras = {
            "quotaSemantics": "比例窗口不是 token 余额",
            "monthlyTotalAvailable": any(w["key"] == "monthly_total" for w in ratio_windows),
        }
        monthly_code = ratios.get("limit_month_code") if isinstance(ratios, dict) else None
        if isinstance(monthly_code, dict) and num_or_none(monthly_code.get("used_ratio")) is not None:
            extras["monthlyCode"] = {
                "percent": num_or_none(monthly_code["used_ratio"]) * 100.0,
                "resetAt": epoch_ms(first_present(monthly_code, ["reset_time", "resetTime", "resetAt"])),
                "semantics": "Kimi Code 占月度共享额度池的子项，不是独立窗口",
            }
        if "monthlyCode" in extras:
            for window in ratio_windows:
                if window["key"] == "monthly_total":
                    window["codePercent"] = extras["monthlyCode"]["percent"]
        for key in ("planName", "plan", "plan_type", "packageName", "level", "memberName"):
            if data.get(key):
                extras["plan"] = data[key]
                break
        return Result(
            ok=bool(windows), error=None if windows else "Coding API 中没有可显示的用量窗口",
            windows=windows, extras=extras, raw=data, raw_text=raw,
            fetched_at=start, latency_ms=now_ms() - start,
            quality={"level": "official_api_exact", "confidence": "high",
                     "basis": "Kimi Coding usages API"},
        )

    @staticmethod
    def _free_port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _read_ready_line(process, timeout=12):
        queue = []
        thread = threading.Thread(target=lambda: queue.append(process.stdout.readline()), daemon=True)
        thread.start()
        thread.join(timeout)
        if not queue:
            raise RuntimeError("等待 Kimi Code CLI 服务就绪超时")
        line = queue[0].strip()
        try:
            return json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"Kimi Code CLI 服务就绪输出无法解析: {line[:120]}") from exc

    def _ensure_cli_server(self, opts):
        with _CLI_SERVER["lock"]:
            process = _CLI_SERVER.get("process")
            if process and process.poll() is None and _CLI_SERVER.get("token"):
                return _CLI_SERVER
            executable = (opts.get("cli_executable") or "").strip() or shutil.which("kimi")
            if not executable:
                raise RuntimeError("找不到 kimi 可执行文件")
            try:
                port = int((opts.get("cli_port") or "").strip())
                if not 1024 <= port <= 65535:
                    port = self._free_port()
            except ValueError:
                port = self._free_port()
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            process = subprocess.Popen(
                [executable, "web", "--port", str(port), "--host", "127.0.0.1",
                 "--json", "--log-level", "error"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=flags)
            try:
                ready = self._read_ready_line(process)
                token = str(ready.get("token") or "").strip()
                if not token:
                    raise RuntimeError("Kimi Code CLI 服务未返回本地访问令牌")
            except Exception:
                process.terminate()
                raise
            _CLI_SERVER.update({"process": process, "token": token, "port": port})
            return _CLI_SERVER

    def _fetch_cli_monthly(self, instance):
        opts = instance.get("options", {}) or {}
        if (opts.get("use_cli_usage") or "auto") == "off":
            return None, None
        try:
            server = self._ensure_cli_server(opts)
            data, _raw = http_json(
                "GET", f"http://127.0.0.1:{server['port']}/api/v1/oauth/usage",
                headers={"Authorization": f"Bearer {server['token']}", "Accept": "application/json"})
        except Exception as exc:  # noqa: BLE001
            return None, f"Kimi Code CLI 本地服务不可用: {exc}"
        if data.get("code") not in (0, None):
            return None, f"CLI 用量接口返回 {data.get('code')}: {data.get('msg')}"
        payload = data.get("data") or {}
        if payload.get("kind") == "error":
            return None, payload.get("message") or "CLI 用量接口返回错误"
        usages = ((payload.get("quota") or {}).get("usages") or {})
        total = usages.get("monthTotal") or usages.get("limit_month_total")
        code = usages.get("monthCode") or usages.get("limit_month_code")
        if not isinstance(total, dict) or num_or_none(total.get("usedRatio", total.get("used_ratio"))) is None:
            return None, "Kimi Code CLI 当前响应未下发 monthTotal"
        ratio = num_or_none(total.get("usedRatio", total.get("used_ratio")))
        code_ratio = num_or_none(code.get("usedRatio", code.get("used_ratio"))) if isinstance(code, dict) else None
        return {
            "percent": ratio * 100.0,
            "resetAt": epoch_ms(total.get("resetAt", total.get("reset_time"))),
            "codePercent": code_ratio * 100.0 if code_ratio is not None else None,
            "gifts": [],
            "source": "Kimi Code CLI 本地服务",
            "semantics": "官方 CLI /api/v1/oauth/usage；monthTotal 对应 limit_month_total",
        }, None

    def _fetch_web_monthly(self, instance, web_token):
        opts = instance.get("options", {}) or {}
        region = opts.get("region") or "china"
        host = WEB_HOSTS.get(region, WEB_HOSTS["china"])
        rotated = None
        try:
            access = web_access_token(web_token)
            rotated = _WEB_REFRESH_LATEST.get(web_token)
        except Exception as exc:  # noqa: BLE001
            return None, f"网页授权刷新失败: {exc}"
        headers = {
            "Authorization": f"Bearer {access}",
            "Origin": host,
            "Referer": f"{host}/settings/subscription",
            "Accept": "*/*",
            "Content-Type": "application/json",
            "connect-protocol-version": "1",
            "r-timezone": "Asia/Shanghai",
            "User-Agent": "Mozilla/5.0 TokenMonitor/1.0",
        }
        try:
            data, _raw = http_json("POST", host + WEB_STATS_URL, headers=headers, body={})
        except Exception as exc:  # noqa: BLE001
            return None, f"网页订阅接口请求失败: {fmt_error(exc)}"
        stats = data.get("subscriptionBalance") if isinstance(data, dict) else None
        if not isinstance(stats, dict):
            return None, "网页接口未返回 subscriptionBalance"
        ratio = num_or_none(stats.get("amountUsedRatio"))
        if ratio is None:
            return None, "网页接口未返回总使用量比例（amountUsedRatio）"
        code_ratio = num_or_none(stats.get("kimiCodeUsedRatio"))
        reset_at = epoch_ms(stats.get("expireTime"))
        gifts = []
        for item in data.get("giftBalances") or []:
            if not isinstance(item, dict):
                continue
            gift_ratio = num_or_none(item.get("amountUsedRatio"))
            if gift_ratio is None:
                continue
            gifts.append({
                "label": item.get("displayName") or item.get("feature") or item.get("type") or "赠送额度",
                "percent": gift_ratio * 100.0,
                "codePercent": (num_or_none(item.get("kimiCodeUsedRatio")) or 0) * 100.0,
                "expiresAt": epoch_ms(item.get("expireTime")),
            })
        upcoming = stats.get("upcomingExpiration")
        upcoming_at = epoch_ms(upcoming.get("timestamp")) if isinstance(upcoming, dict) else None
        monthly = {
            "percent": ratio * 100.0,
            "resetAt": reset_at,
            "codePercent": code_ratio * 100.0 if code_ratio is not None else None,
            "gifts": gifts[:3],
            "source": "Kimi 网页订阅页",
            "semantics": "网页订阅页「总使用量」；expireTime 即月度额度重置时间",
            "totalUsage": f"{ratio * 100.0:.2f}%",
            "upcomingResetAt": upcoming_at,
            "fetchedAt": now_ms(),
            "web": True,
            "rotatedRefreshToken": rotated,
        }
        return monthly, None

    def fetch(self, instance):
        start = now_ms()
        creds = instance.get("credentials", {}) or {}
        api_key = (creds.get("api_key") or "").strip()
        web_token = (creds.get("web_token") or "").strip()
        opts = instance.get("options", {}) or {}
        primary = is_primary_key_env(instance)
        if not api_key and not web_token and (
                not primary or (opts.get("use_cli_usage") or "auto") == "off"):
            result = Result(ok=False, status="unconfigured",
                            error=("第二把 Key 实例需要填写 Coding API Key 或网页授权"
                                   "（本机 CLI 登录态只归默认 Key 实例）")
                            if not primary else
                            "未配置 Kimi Code API Key、网页授权，且 CLI 登录态读取已关闭")
            result.extras.update(self._activity_extras(instance))
            return result
        api_result, api_error, api_raw = (None, None, None)
        api_status = None
        if api_key:
            data, api_error, api_raw, api_status = self._fetch_api_usage(instance, api_key)
            if api_error is None:
                api_result = self._parse_api_usage(data, api_raw, start)

        monthly, cli_error, web_error = (None, None, None)
        if api_result:
            api_month_window = next((w for w in api_result.windows if w.get("key") == "monthly_total"), None)
            if api_month_window and api_month_window.get("percent") is not None:
                monthly = {
                    "percent": api_month_window["percent"], "resetAt": api_month_window.get("resetAt"),
                    "codePercent": api_month_window.get("codePercent"), "gifts": [],
                    "source": "Kimi Coding API",
                    "semantics": "Coding API 返回的 limit_month_total",
                }
        if not monthly and web_token:
            monthly, web_error = self._fetch_web_monthly(instance, web_token)
        # 本机 Kimi Code CLI 登录态只有一份，只归默认 Key 实例；第二把 Key 不借用。
        if not monthly and primary:
            monthly, cli_error = self._fetch_cli_monthly(instance)

        windows = list(api_result.windows) if api_result and api_result.ok else []
        extras = dict(api_result.extras) if api_result else {}
        if monthly:
            window = make_percent_window(
                "monthly_total", "每月", monthly["percent"], reset_at=monthly["resetAt"],
            )
            if monthly["codePercent"] is not None:
                window["codePercent"] = monthly["codePercent"]
            windows = [w for w in windows if w.get("key") != "monthly_total"] + [window]
            extras["monthlyTotalAvailable"] = True
            extras["monthlyCode"] = {
                "percent": monthly["codePercent"], "resetAt": monthly["resetAt"],
                "semantics": "Kimi Code 占月度共享额度池的子项，不是独立窗口",
            } if monthly["codePercent"] is not None else extras.get("monthlyCode")
            extras["monthlyGifts"] = monthly["gifts"]
            extras["monthlySource"] = monthly.get("source", "Kimi 月度接口")
            if monthly.get("web"):
                extras["webMonthly"] = {
                    "totalUsage": monthly.get("totalUsage"),
                    "usedRatio": monthly["percent"],
                    "resetAt": monthly.get("resetAt"),
                    "upcomingResetAt": monthly.get("upcomingResetAt"),
                    "fetchedAt": monthly.get("fetchedAt"),
                    "source": monthly.get("source"),
                    "rotatedRefreshToken": monthly.get("rotatedRefreshToken"),
                }
        else:
            weekly = next((w for w in windows if w.get("key") == "weekly"), None)
            if weekly and weekly.get("percent") is not None:
                estimate = min(100.0, float(weekly["percent"]) * (30.4375 / 7.0))
                reset_at = None
                day_text = str((instance.get("options", {}) or {}).get("monthly_reset_day") or "").strip()
                if day_text.isdigit() and 1 <= int(day_text) <= 31:
                    day = int(day_text)
                    base_ms = weekly.get("resetAt") or now_ms()
                    base_dt = _dt.datetime.fromtimestamp(base_ms / 1000)
                    year, month = base_dt.year, base_dt.month
                    last_day = _calendar.monthrange(year, month)[1]
                    candidate = base_dt.replace(day=min(day, last_day))
                    while candidate <= base_dt:
                        month += 1
                        if month > 12:
                            year += 1
                            month = 1
                        last_day = _calendar.monthrange(year, month)[1]
                        candidate = base_dt.replace(year=year, month=month, day=min(day, last_day))
                    reset_at = int(candidate.timestamp() * 1000)
                window = make_percent_window(
                    "monthly_total", "每月(估)", estimate, reset_at=reset_at,
                )
                window.update({
                    "estimated": True, "alertable": False,
                    "quotaSemantics": "按7天窗口×月周数折算，仅作兜底估算；CLI OAuth/网页授权值优先",
                })
                windows.append(window)
                extras["monthlyTotalAvailable"] = False
                extras["monthlyEstimate"] = {
                    "percent": estimate, "weeklyPercent": weekly["percent"],
                    "weeksPerMonth": 30.4375 / 7.0,
                    "basis": "当前 Coding API 未返回月度字段；按周窗口粗略折算",
                }
                extras["monthlyNotice"] = "月度值为低置信度估算；自动读取 Kimi Code CLI 登录态或填写网页授权后显示精确值"
                extras["monthlySource"] = "周窗口折算估算"
        windows.sort(key=lambda w: (w.get("key") == "monthly_total",))   # 短周期在前，月度殿后
        notices = []
        if api_error:
            notices.append(f"Coding API：{api_error}")
        if not monthly and web_token and web_error:
            notices.append(web_error)
        if not monthly and cli_error:
            notices.append(cli_error)
        if notices:
            extras["warnings"] = notices
        extras.update(self._activity_extras(instance))
        ok = bool(windows)
        status = "ok" if ok else "error"
        if not ok and api_status in (401, 403):
            # Coding API 的 Key 失效，且网页授权/CLI 也没兜出数据：
            # 这是账号状态（终端态），不该被当成可重试故障反复重试并一直报红
            status = "unsubscribed"
        return Result(
            ok=ok, error=None if ok else "；".join(notices) or "没有可用数据", status=status,
            windows=windows, extras=extras,
            raw={"codingApi": api_raw, "monthlyAvailable": bool(monthly)},
            fetched_at=start, latency_ms=now_ms() - start,
            quality={"level": "official_api_exact" if monthly or api_result else "local_estimate",
                     "confidence": "high" if monthly else ("medium" if api_result else "low"),
                     "basis": "Kimi Coding API / CLI OAuth / 网页授权 / 周窗口估算"},
        )
