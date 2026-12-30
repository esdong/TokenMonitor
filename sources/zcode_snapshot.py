"""ZCode 官方额度：优先读官方接口，失败时回退客户端日志快照。"""
import datetime as dt
import json
import os
import pathlib
import platform
import re
import threading

from . import (BaseAdapter, Result, epoch_ms, fmt_error, http_json,
               make_window, now_ms)

MARKER = "[usage-stats] billing/balance 请求完成 "
DEFAULT_LOG_DIR = str(pathlib.Path.home() / ".zcode" / "v2" / "logs")
DAY_MS = 86_400_000
API_URL = "https://zcode.z.ai/api/v1/zcode-plan/billing/balance"
DEFAULT_APP_VERSION = "4.0.0"
API_TIMEOUT = 12
API_HISTORY_LIMIT = 60

_TOKEN_RE = re.compile(
    rb"zcodejwttoken[\x00-\xff]{0,16}?(eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)")
_DEVICE_RE = re.compile(
    rb"zcode:coding-plan:device-mid[\x00-\xff]{0,16}?"
    rb"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})")
_APP_VERSION_RE = re.compile(r"[?&]app_version=([^&]+)")

_CACHE = {}
_API_HISTORY = {}
_CACHE_LOCK = threading.RLock()


def iso_seconds(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return None
    return dt.datetime.fromtimestamp(value, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _observed_at(prefix):
    try:
        local_zone = dt.datetime.now().astimezone().tzinfo
        observed = dt.datetime.strptime(
            prefix.split("]", 1)[0].lstrip("["), "%Y-%m-%d %H:%M:%S.%f"
        ).replace(tzinfo=local_zone)
        return observed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, IndexError):
        return None


def _read_history(log_dir: pathlib.Path, days: int) -> list[dict]:
    files = sorted(log_dir.glob("*.log"))
    signature = tuple((path.name, path.stat().st_size, path.stat().st_mtime_ns) for path in files)
    cache_key = (str(log_dir), days)
    with _CACHE_LOCK:
        cached = _CACHE.get(cache_key)
        if cached and cached[0] == signature:
            return cached[1]
    cutoff = dt.datetime.now(dt.timezone.utc).timestamp() - days * 86400
    snapshots = []
    for path in files:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if MARKER not in line:
                    continue
                prefix, raw = line.split(MARKER, 1)
                try:
                    record = json.loads(raw)
                    data = (record.get("payload") or {}).get("data") or {}
                except json.JSONDecodeError:
                    continue
                server_epoch = data.get("server_time")
                if not isinstance(server_epoch, (int, float)) or server_epoch < cutoff:
                    continue
                snapshots.append({
                    "log_file": str(path), "observed_at": _observed_at(prefix),
                    "server_epoch": server_epoch, "payload": data,
                    "source": "log", "url": record.get("url"),
                })
    snapshots.sort(key=lambda item: item["server_epoch"])
    snapshots = snapshots[-500:]
    with _CACHE_LOCK:
        _CACHE[cache_key] = (signature, snapshots)
    return snapshots


def _partitions_root():
    appdata = os.environ.get("APPDATA")
    if appdata:
        return pathlib.Path(appdata) / "ZCode" / "session" / "Partitions"
    return pathlib.Path.home() / "AppData" / "Roaming" / "ZCode" / "session" / "Partitions"


def _state_dir():
    return pathlib.Path.home() / ".zcode" / "v2"


def _credential_token(partitions=None):
    """从 ZCode 编码计划页的 Local Storage 读取登录 JWT（只读，不落盘）。"""
    root = pathlib.Path(partitions) if partitions else _partitions_root()
    if not root.is_dir():
        return None
    found = []
    for path in root.glob("*/Local Storage/leveldb/*"):
        if path.suffix.lower() not in (".log", ".ldb"):
            continue
        try:
            data = path.read_bytes()
            mtime = path.stat().st_mtime_ns
        except OSError:
            continue
        for match in _TOKEN_RE.finditer(data):
            found.append((mtime, match.start(), match.group(1).decode("ascii")))
    if not found:
        return None
    found.sort()
    return found[-1][2]


def _device_mid(state_dir=None, partitions=None):
    root = pathlib.Path(state_dir) if state_dir else _state_dir()
    for name in ("telemetry-state.json", "onboarding-record.json"):
        try:
            data = json.loads((root / name).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        value = str(data.get("deviceMid") or "").strip()
        if value:
            return value
    leveldb_root = pathlib.Path(partitions) if partitions else _partitions_root()
    if leveldb_root.is_dir():
        for path in leveldb_root.glob("*/Local Storage/leveldb/*"):
            if path.suffix.lower() not in (".log", ".ldb"):
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            matches = list(_DEVICE_RE.finditer(data))
            if matches:
                return matches[-1].group(1).decode("ascii")
    return None


def _file_version(path):
    """读取 Windows PE 文件版本；失败返回 None。"""
    try:
        import ctypes
        from ctypes import wintypes

        version = ctypes.WinDLL("version", use_last_error=True)

        class VS_FIXEDFILEINFO(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
                ("dwFileFlagsMask", wintypes.DWORD),
                ("dwFileFlags", wintypes.DWORD),
                ("dwFileOS", wintypes.DWORD),
                ("dwFileType", wintypes.DWORD),
                ("dwFileSubtype", wintypes.DWORD),
                ("dwFileDateMS", wintypes.DWORD),
                ("dwFileDateLS", wintypes.DWORD),
            ]

        version.GetFileVersionInfoSizeW.argtypes = [
            wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
        version.GetFileVersionInfoW.restype = wintypes.BOOL
        version.VerQueryValueW.argtypes = [
            ctypes.c_void_p, wintypes.LPCWSTR,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.UINT)]
        version.VerQueryValueW.restype = wintypes.BOOL

        size = version.GetFileVersionInfoSizeW(str(path), None)
        if not size:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return None
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if not version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            return None
        info = ctypes.cast(pointer, ctypes.POINTER(VS_FIXEDFILEINFO)).contents
        major, minor = info.dwFileVersionMS >> 16, info.dwFileVersionMS & 0xFFFF
        build = info.dwFileVersionLS >> 16
        return f"{major}.{minor}.{build}"
    except Exception:  # noqa: BLE001  Windows 版本读取失败时退回默认版本
        return None


def _app_version(log_history=None):
    env = str(os.environ.get("ZCODE_APP_VERSION") or "").strip()
    if env:
        return env
    candidates = [
        pathlib.Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "ZCode" / "ZCode.exe",
        pathlib.Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "ZCode" / "ZCode.exe",
        pathlib.Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "ZCode" / "ZCode.exe",
    ]
    for path in candidates:
        if path.is_file():
            version = _file_version(path)
            if version:
                return version
    for item in reversed(log_history or []):
        match = _APP_VERSION_RE.search(str(item.get("url") or ""))
        if match:
            return match.group(1)
    return DEFAULT_APP_VERSION


def _platform_headers():
    system = platform.system().lower()
    os_category = {"windows": "windows", "darwin": "macos"}.get(system, "linux")
    os_name = {"windows": "win32", "darwin": "darwin"}.get(system, "linux")
    machine = platform.machine().lower()
    arch = {"amd64": "x64", "x86_64": "x64",
            "arm64": "arm64", "aarch64": "arm64"}.get(machine, machine or "x64")
    return f"{os_name}-{arch}", os_category


def _timezone_name():
    offset = dt.datetime.now().astimezone().utcoffset()
    if offset == dt.timedelta(hours=8):
        return "Asia/Shanghai"
    return "UTC"


def _fetch_api_snapshot(log_history=None):
    """调用 ZCode 官方 billing/balance；返回 (snapshot, error)。"""
    token = _credential_token()
    if not token:
        return None, "未找到 ZCode 登录凭据（Local Storage）"
    device_mid = _device_mid()
    if not device_mid:
        return None, "未找到 ZCode 设备标识（telemetry-state.json）"
    version = _app_version(log_history)
    platform_header, os_category = _platform_headers()
    url = f"{API_URL}?app_version={version}"
    headers = {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "User-Agent": f"ZCode/{version}",
        "HTTP-Referer": "https://zcode.z.ai",
        "X-Title": "Z Code@electron",
        "X-ZCode-App-Version": version,
        "X-Platform": platform_header,
        "X-Release-Channel": "production",
        "X-Client-Language": "zh-CN",
        "X-Client-Timezone": _timezone_name(),
        "X-Os-Category": os_category,
        "X-Os-Version": platform.version(),
        "X-Device-Mid": device_mid,
    }
    try:
        payload, _raw = http_json("GET", url, headers=headers, timeout=API_TIMEOUT)
    except Exception as exc:  # noqa: BLE001  统一转成可展示错误
        return None, fmt_error(exc)
    if not isinstance(payload, dict):
        return None, "官方接口返回非对象"
    code = payload.get("code")
    data = payload.get("data")
    if code not in (0, None) or not isinstance(data, dict):
        message = str(payload.get("msg") or "").strip()
        return None, f"官方接口错误 code={code} {message}".strip()
    server_epoch = data.get("server_time")
    if not isinstance(server_epoch, (int, float)) or server_epoch <= 0:
        server_epoch = dt.datetime.now(dt.timezone.utc).timestamp()
    return {
        "log_file": "zcode-api",
        "observed_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z"),
        "server_epoch": float(server_epoch),
        "payload": data,
        "source": "api",
        "url": url,
        "app_version": version,
    }, None


def _remember_api_snapshot(log_dir, snapshot):
    with _CACHE_LOCK:
        history = _API_HISTORY.setdefault(str(log_dir), [])
        history[:] = [item for item in history
                      if item.get("server_epoch") != snapshot.get("server_epoch")]
        history.append(snapshot)
        del history[:-API_HISTORY_LIMIT]


def _api_history(log_dir):
    with _CACHE_LOCK:
        return list(_API_HISTORY.get(str(log_dir), []))


def _merge_history(log_history, api_history):
    merged = list(log_history) + list(api_history)
    merged.sort(key=lambda item: (item.get("server_epoch") or 0,
                                  item.get("observed_at") or ""))
    return merged[-500:]


def _normalized_status(status, expires_epoch, server_epoch):
    text = str(status or "").strip().lower()
    if (text == "active" and isinstance(expires_epoch, (int, float))
            and expires_epoch > 0 and expires_epoch <= server_epoch):
        return "expired"
    return text or None


def _issues(snapshots: list[dict]) -> list[dict]:
    issues = {}
    for snapshot in snapshots:
        payload = snapshot.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        server_epoch = snapshot.get("server_epoch") or 0
        snapshot_ms = int(server_epoch * 1000)
        source = snapshot.get("source") or "log"
        plans = [plan for plan in payload.get("plans") or [] if isinstance(plan, dict)]
        plan_by_user = {plan.get("user_plan_id"): plan
                        for plan in plans if plan.get("user_plan_id")}
        plan_by_id = {plan.get("plan_id"): plan
                      for plan in plans if plan.get("plan_id")}
        plan_by_entitlement = {}
        for plan in plans:
            for entitlement in plan.get("entitlements") or []:
                if isinstance(entitlement, dict) and entitlement.get("entitlement_id"):
                    plan_by_entitlement[entitlement["entitlement_id"]] = (plan, entitlement)

        # 先按 plans[].entitlements[] 建窗口：balances 可能为空（周末额度刚发放时
        # 官方响应就是 plans 有 grant_units、balances=[]），只遍历 balances 会整条漏掉。
        for plan in plans:
            plan_name = plan.get("name") or "ZCode 免费额度"
            plan_start = plan.get("starts_at")
            plan_status = _normalized_status(plan.get("status"), plan.get("ends_at"), server_epoch)
            for entitlement in plan.get("entitlements") or []:
                if not isinstance(entitlement, dict):
                    continue
                entitlement_id = entitlement.get("entitlement_id")
                if not entitlement_id:
                    continue
                key = ("entitlement", entitlement_id)
                issue = issues.setdefault(key, {
                    "planName": plan_name, "planStatus": plan_status,
                    "issuedAt": epoch_ms(plan_start), "effectiveAt": None,
                    "expiresAt": epoch_ms(plan.get("ends_at")), "bucketId": None,
                    "model": entitlement.get("show_name") or "额度桶",
                    "unit": entitlement.get("unit_type") or "units",
                    "period": entitlement.get("period"),
                    "capabilities": entitlement.get("capabilities"),
                    "lastActivityAt": None, "total": None, "used": None,
                    "reserved": None, "remaining": None, "available": None,
                })
                total = issue.get("total")
                grant = entitlement.get("grant_units")
                if total is None:
                    total = grant
                issue.update({
                    "planName": plan_name, "planStatus": plan_status,
                    "issuedAt": epoch_ms(plan_start) or issue.get("issuedAt"),
                    "effectiveAt": epoch_ms(entitlement.get("effective_at")),
                    "expiresAt": epoch_ms(plan.get("ends_at")) or issue.get("expiresAt"),
                    "model": entitlement.get("show_name") or issue.get("model"),
                    "unit": entitlement.get("unit_type") or issue.get("unit"),
                    "period": entitlement.get("period") or issue.get("period"),
                    "capabilities": entitlement.get("capabilities") or issue.get("capabilities"),
                    "total": total,
                    "used": 0 if issue.get("bucketId") is None and total is not None else issue.get("used"),
                    "remaining": total if issue.get("bucketId") is None else issue.get("remaining"),
                    "observedAt": snapshot.get("observed_at"),
                    "serverTime": iso_seconds(server_epoch), "snapshotMs": snapshot_ms,
                    "source": source,
                })

        for item in payload.get("balances") or []:
            if not isinstance(item, dict):
                continue
            entitlement_id = item.get("entitlement_id")
            pair = plan_by_entitlement.get(entitlement_id) or ({}, {})
            plan = pair[0] or plan_by_user.get(item.get("user_plan_id")) \
                or plan_by_id.get(item.get("plan_id")) or {}
            entitlement = pair[1] or {}
            plan_name = plan.get("name") or item.get("show_name") or "ZCode 免费额度"
            key = (("entitlement", entitlement_id) if entitlement_id
                   else ("bucket", item.get("bucket_id") or item.get("show_name")))
            issue = issues.setdefault(key, {
                "planName": plan_name, "planStatus": None,
                "issuedAt": epoch_ms(plan.get("starts_at")), "effectiveAt": None,
                "expiresAt": None, "bucketId": None,
                "model": item.get("show_name") or entitlement.get("show_name") or "额度桶",
                "unit": item.get("unit_type") or entitlement.get("unit_type") or "units",
                "period": entitlement.get("period"),
                "capabilities": item.get("capabilities") or entitlement.get("capabilities"),
                "lastActivityAt": None, "total": None, "used": None,
                "reserved": None, "remaining": None, "available": None,
            })
            used = item.get("used_units")
            previous_used = issue.get("used")
            if (isinstance(previous_used, (int, float)) and isinstance(used, (int, float))
                    and used > previous_used):
                issue["lastActivityAt"] = snapshot_ms
            issue.update({
                "planName": plan_name,
                "planStatus": _normalized_status(plan.get("status"), plan.get("ends_at"), server_epoch),
                "issuedAt": epoch_ms(plan.get("starts_at")) or epoch_ms(entitlement.get("effective_at"))
                or issue.get("issuedAt"),
                "effectiveAt": epoch_ms(entitlement.get("effective_at")) or epoch_ms(item.get("period_start")),
                "expiresAt": epoch_ms(item.get("expires_at")) or epoch_ms(plan.get("ends_at"))
                or issue.get("expiresAt"),
                "bucketId": item.get("bucket_id") or issue.get("bucketId"),
                "model": item.get("show_name") or entitlement.get("show_name") or issue.get("model"),
                "unit": item.get("unit_type") or entitlement.get("unit_type") or issue.get("unit"),
                "period": entitlement.get("period") or issue.get("period"),
                "capabilities": item.get("capabilities") or entitlement.get("capabilities")
                or issue.get("capabilities"),
                "total": item.get("total_units") if item.get("total_units") is not None
                else (entitlement.get("grant_units") or issue.get("total")),
                "used": used, "reserved": item.get("reserved_units"),
                "remaining": item.get("remaining_units") if item.get("remaining_units") is not None
                else (issue.get("total") - used if isinstance(used, (int, float))
                      and isinstance(issue.get("total"), (int, float)) else None),
                "available": item.get("available_units"),
                "observedAt": snapshot.get("observed_at"),
                "serverTime": iso_seconds(server_epoch), "snapshotMs": snapshot_ms,
                "source": source,
            })

    result = list(issues.values())
    now = now_ms()
    for issue in result:
        total, used = issue.get("total"), issue.get("used")
        issue["usageRatio"] = used / total if isinstance(used, (int, float)) and total else None
        issue["dailyStart"] = "START" in str(issue.get("planName") or "").upper()
        issue["pending"] = bool(issue.get("effectiveAt") and issue["effectiveAt"] > now
                                and not issue.get("bucketId"))
        status = issue.get("planStatus") or ("active" if issue.get("bucketId") else None)
        if (status == "active" and isinstance(issue.get("expiresAt"), (int, float))
                and issue["expiresAt"] <= now):
            status = "expired"
        issue["planStatus"] = status
    result.sort(key=lambda item: (item.get("issuedAt") or 0, item.get("snapshotMs") or 0))
    return result


class ZcodeSnapshotAdapter(BaseAdapter):
    type_id = "zcode_snapshot"

    def fetch(self, instance):
        start = now_ms()
        opts = instance.get("options", {}) or {}
        log_dir = pathlib.Path(str(opts.get("log_dir") or DEFAULT_LOG_DIR)).expanduser()
        try:
            stale_minutes = max(1, int(opts.get("stale_minutes") or 15))
            history_days = min(30, max(2, int(opts.get("history_days") or 10)))
        except (TypeError, ValueError):
            stale_minutes, history_days = 15, 10
        try:
            log_history = _read_history(log_dir, history_days)
        except OSError as exc:
            return Result(error=f"读取 ZCode 日志失败: {exc}", fetched_at=start,
                          latency_ms=now_ms() - start, quality={"level": "unavailable"})

        api_snapshot, api_error = _fetch_api_snapshot(log_history)
        if api_snapshot:
            _remember_api_snapshot(log_dir, api_snapshot)
        history = _merge_history(log_history, _api_history(log_dir))
        if not history:
            message = f"未找到 ZCode 配额快照（目录：{log_dir}）"
            if api_error:
                message += f"；官方接口刷新失败：{api_error}"
            return Result(
                error=message, status="blocked", fetched_at=start,
                latency_ms=now_ms() - start,
                quality={"level": "unavailable", "confidence": "none"},
            )

        latest = history[-1]
        issues = _issues(history)
        now = now_ms()
        active = [issue for issue in issues
                  if issue.get("planStatus") == "active"
                  and (issue.get("expiresAt") or 0) > now]
        latest_issue = active[-1] if active else (issues[-1] if issues else None)
        active_keys = {(issue["planName"], issue["issuedAt"], issue["bucketId"]) for issue in active}
        previous_issue = next((issue for issue in reversed(issues)
                               if (issue["planName"], issue["issuedAt"], issue["bucketId"])
                               not in active_keys),
                              None if active else latest_issue)
        server_epoch = latest["server_epoch"]
        age_seconds = dt.datetime.now(dt.timezone.utc).timestamp() - server_epoch
        stale = age_seconds > stale_minutes * 60 or age_seconds < -300
        source = latest.get("source") or "log"

        windows = []
        for issue in active:
            label = "Start 免费额度" if issue["dailyStart"] else issue["model"]
            window = make_window(
                f"zcode_{issue.get('bucketId') or issue.get('planName')}", label,
                used=issue["used"], limit=issue["total"], unit=issue["unit"],
                remaining=issue["remaining"], reset_at=issue["expiresAt"],
                subscribe_at=issue["issuedAt"],
            )
            window.update({
                "model": issue["model"], "planName": issue["planName"],
                "issuedAt": issue["issuedAt"], "effectiveAt": issue.get("effectiveAt"),
                "available": issue["available"], "reserved": issue["reserved"],
                "lastActivityAt": issue["lastActivityAt"], "pending": issue.get("pending"),
                "source": "zcode_api" if issue.get("source") == "api" else "zcode_snapshot",
                "quotaSemantics": ("ZCode 官方接口当前有效额度" if issue.get("source") == "api"
                                   else "官方客户端当前有效额度"),
            })
            windows.append(window)

        next_issue_at = None
        if latest_issue and latest_issue["dailyStart"]:
            if active:
                next_issue_at = latest_issue["expiresAt"]
            elif latest_issue.get("issuedAt") and now - latest_issue["issuedAt"] < 2 * DAY_MS:
                elapsed = now - latest_issue["issuedAt"]
                next_issue_at = latest_issue["issuedAt"] + (elapsed // DAY_MS + 1) * DAY_MS

        if active:
            if latest_issue.get("pending"):
                notice = f"{latest_issue['planName']} 已发放，等待生效"
            elif latest_issue["dailyStart"]:
                notice = "Start 每日免费额度；下次派发时间为按有效期预计"
            else:
                notice = f"{latest_issue['planName']} 当前有效额度"
        elif latest_issue:
            notice = f"{latest_issue['planName']} 已结束；展示最近一次派发记录，不将过期余量计为可用"
        else:
            notice = "近期快照中没有额度记录"
        if stale:
            notice += "；快照更新时间较早"
        if api_error:
            notice += f"；官方接口刷新失败：{api_error}"
        last_activity = max((issue.get("lastActivityAt") or 0 for issue in issues), default=0) or None
        extras = {
            "plan": latest_issue["planName"] if latest_issue else None,
            "planKind": "daily_start" if latest_issue and latest_issue["dailyStart"] else "limited_time",
            "observedAt": latest["observed_at"], "serverTime": iso_seconds(server_epoch),
            "snapshotAgeSeconds": age_seconds, "snapshotStale": stale,
            "snapshotSource": source, "snapshotApiError": api_error,
            "apiVersion": latest.get("app_version") if source == "api" else None,
            "currentIssue": active[-1] if active else None, "latestIssue": latest_issue,
            "previousIssue": previous_issue, "issueHistory": issues[-5:],
            "nextIssueAt": next_issue_at, "nextIssueEstimated": bool(next_issue_at),
            "lastActivityAt": last_activity, "notice": notice[:400],
            "bucketTotalsMustNotBeMerged": True,
        }
        if source == "api":
            quality = {"level": "official_api_exact",
                       "confidence": "medium" if stale else "high",
                       "basis": "ZCode 官方 billing/balance 接口（本地客户端登录态）"}
            activity_source = "ZCode 官方额度接口（该额度最近一次消耗）"
        else:
            quality = {"level": "official_client_snapshot",
                       "confidence": "low" if stale else "high",
                       "basis": "ZCode 客户端官方 billing/balance 历史快照；按有效期区分当前与历史额度"}
            activity_source = "ZCode 客户端额度快照（该额度最近一次消耗）"
        if last_activity:
            extras["activitySource"] = activity_source
        error = None
        if api_error and (source != "api" or stale):
            suffix = "已回退客户端历史快照" if source != "api" else "显示最近一次成功数据"
            error = f"官方接口刷新失败：{api_error}；{suffix}"
        return Result(
            ok=True, status="ok" if active else "partial", error=error,
            windows=windows, extras=extras,
            raw={"latest": latest["payload"], "issues": issues[-5:],
                 "api": {"source": source, "version": latest.get("app_version"),
                         "error": api_error}},
            fetched_at=start, latency_ms=now_ms() - start, quality=quality,
        )
