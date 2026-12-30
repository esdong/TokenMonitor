"""火山方舟 Agent Plan 与 API 按量账户。"""
import datetime as _dt
import decimal
import hashlib
import hmac
import json
import pathlib
import threading
import time
import urllib.error
import urllib.parse

from . import (BaseAdapter, Result, TtlCache, attach_activity, client_activity_for_host,
               epoch_ms, gateway_key_activity, http_response, is_primary_key_env,
               make_balance, make_window, now_ms, num)

ARK_HOST = "open.volcengineapi.com"
BILLING_HOST = "billing.volcengineapi.com"
REGION = "cn-beijing"
EMPTY = object()
CALL_ATTEMPTS = 3
WINDOWS = (
    ("AFPFiveHour", "five_hour", "5小时"),
    ("AFPWeekly", "weekly", "7天"),
    ("AFPMonthly", "monthly", "每月"),
)

# 分层缓存：账单/订阅/用量接口都不便宜，按数据变化频率设置 TTL。
SUB_CACHE_TTL_MS = 6 * 3600_000
SPEND_WINDOW_TTL_MS = 10 * 60_000
USAGE_CACHE_TTL_MS = 30 * 60_000
BILL_MONTH_TTL_MS = 24 * 3600_000
BILL_CURRENT_TTL_MS = 3600_000
_CACHE = TtlCache(clock=lambda: now_ms())


def _cached(key, ttl_ms, producer):
    """带 TTL 的进程内缓存；producer 返回 None 时不缓存失败结果。"""
    return _CACHE.get_or_set(key, ttl_ms, producer)


def _sign(key: bytes, value: str) -> bytes:
    return hmac.new(key, value.encode("utf-8"), hashlib.sha256).digest()


def call(ak: str, sk: str, host: str, service: str, action: str, version: str,
         payload=EMPTY) -> dict:
    body = b"" if payload is EMPTY else json.dumps(payload, separators=(",", ":")).encode("utf-8")
    query = {"Action": action, "Version": version}
    if service == "ark":
        query["Region"] = REGION

    def enc(value: str) -> str:
        return urllib.parse.quote(str(value), safe="-_.~")

    canonical_query = "&".join(f"{enc(key)}={enc(query[key])}" for key in sorted(query))
    x_date = _dt.datetime.now(_dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    short_date = x_date[:8]
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {
        "content-type": "application/json",
        "host": host,
        "x-content-sha256": payload_hash,
        "x-date": x_date,
    }
    signed_names = sorted(headers)
    signed_headers = ";".join(signed_names)
    canonical_headers = "\n".join(f"{key}:{headers[key]}" for key in signed_names)
    canonical_request = "\n".join([
        "POST", "/", canonical_query, canonical_headers, "", signed_headers, payload_hash,
    ])
    scope = f"{short_date}/{REGION}/{service}/request"
    string_to_sign = "\n".join([
        "HMAC-SHA256", x_date, scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    k_date = _sign(sk.encode("utf-8"), short_date)
    k_region = _sign(k_date, REGION)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "request")
    signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"HMAC-SHA256 Credential={ak}/{scope}, "
        f"SignedHeaders={signed_headers}, Signature={signature}"
    )
    url = f"https://{host}/?{canonical_query}"
    request_headers = {key.title(): value for key, value in headers.items()}
    for attempt in range(CALL_ATTEMPTS):
        try:
            with http_response("POST", url, headers=request_headers, body=body, timeout=30) as response:
                result = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:1000]
            raise RuntimeError(f"{action}: HTTP {exc.code}: {detail}") from None
        except urllib.error.URLError:
            if attempt == CALL_ATTEMPTS - 1:
                raise
            time.sleep(0.5 * (attempt + 1))
    error = (result.get("ResponseMetadata") or {}).get("Error")
    if error:
        raise RuntimeError(f"{action}: {json.dumps(error, ensure_ascii=False)}")
    return result


def clean_window(window: dict | None) -> dict | None:
    if not isinstance(window, dict):
        return None
    result = {key: window.get(key) for key in ("Quota", "Used", "SubscribeTime", "ResetTime")}
    quota, used = window.get("Quota"), window.get("Used")
    result["Remaining"] = quota - used if isinstance(quota, (int, float)) and isinstance(used, (int, float)) else None
    reset = window.get("ResetTime")
    result["ResetTimeISO"] = (
        _dt.datetime.fromtimestamp(reset / 1000, _dt.timezone.utc).isoformat()
        if isinstance(reset, (int, float)) and reset > 0 else None
    )
    return result


def fetch_subscription(ak: str, sk: str, plan_type: str | None) -> dict | None:
    """订阅有效期（6 小时缓存）：AFP 月窗的 ResetTime 只是额度重置日，不是套餐到期日。

    控制台同款 ListSubscribeTrade 返回 StartTime/EndTime；取当前 Running 的套餐。
    """
    return _cached(("subscription", ak, plan_type), SUB_CACHE_TTL_MS,
                   lambda: _fetch_subscription(ak, sk, plan_type))


def _fetch_subscription(ak: str, sk: str, plan_type: str | None) -> dict | None:
    payload = {
        "ResourceTypes": ["AgentPlan"],
        "ResourceNames": ["RealAgentPlanPersonal"],
        "BizInfos": ["small", "medium", "large", "max"],
    }
    result = call(ak, sk, ARK_HOST, "ark", "ListSubscribeTrade", "2024-01-01", payload)
    infos = (result.get("Result") or {}).get("InfoList") or []
    running = [item for item in infos if item.get("Status") == "Running"] or infos
    match = next((item for item in running if plan_type and item.get("BizInfo") == plan_type),
                 running[0] if running else None)
    if not match:
        return None
    return {
        "startsAt": epoch_ms(match.get("StartTime")),
        "endsAt": epoch_ms(match.get("EndTime")),
        "status": match.get("Status"),
        "autoRenew": bool(match.get("EnableAutoRenew")),
        "period": match.get("Period"),
        "instanceId": match.get("InstanceID"),
        "source": "ListSubscribeTrade",
        "semantics": "订阅套餐有效期（开放 API ListSubscribeTrade；与 AFP 月额度重置日不同）",
    }


def clean_plan(result: dict) -> dict:
    source = result.get("Result") or {}
    return {
        "PlanType": source.get("PlanType"),
        **{name: clean_window(source.get(name)) for name, _key, _label in WINDOWS},
    }


def clean_team_plan(result: dict) -> dict:
    items = (result.get("Result") or {}).get("SeatAFPUsages") or []
    return {"SeatAFPUsages": [
        {"SeatID": item.get("SeatID"), **clean_plan({"Result": item})} for item in items
    ]}


def clean_balance(result: dict) -> dict:
    source = result.get("Result") or {}
    return {key: source.get(key) for key in (
        "AvailableBalance", "CashBalance", "ArrearsBalance", "FreezeAmount", "CreditLimit", "Currency",
    )}


def bill_total(rows: list[dict]) -> str:
    total = sum((decimal.Decimal(str(row.get("PayableAmount") or 0)) for row in rows),
                decimal.Decimal(0))
    return format(total, "f")


def list_bill_detail(ak: str, sk: str, period: str, *, date: str | None = None,
                     product: tuple[str, ...] | None = None,
                     billing_modes: tuple[str, ...] = ("2",),
                     page_limit: int = 100, max_pages: int = 10) -> dict:
    rows: list[dict] = []
    total: int | None = None
    offset = 0
    complete = False
    for _ in range(max_pages):
        payload = {"BillPeriod": period, "Limit": page_limit, "Offset": offset,
                   "NeedRecordNum": 1, "GroupPeriod": 2}
        if billing_modes:
            payload["BillingMode"] = list(billing_modes)
        if product:
            payload["Product"] = list(product)
        if date:
            payload["ExpenseDate"] = date
        source = call(ak, sk, BILLING_HOST, "billing", "ListBillDetail",
                      "2022-01-01", payload).get("Result") or {}
        page = source.get("List") or []
        rows.extend(page)
        if isinstance(source.get("Total"), int):
            total = source["Total"]
        offset += len(page)
        if not page or (total is not None and offset >= total):
            complete = True
            break
    return {"rows": rows, "total": total if total is not None else len(rows), "complete": complete}


def bill_total_for_period(ak: str, sk: str, period: str, *, current: bool = False) -> float:
    """某月按量账单合计：历史月缓存 24h，当月缓存 1h（仍在出账）。"""
    ttl = BILL_CURRENT_TTL_MS if current else BILL_MONTH_TTL_MS

    def produce():
        scan = list_bill_detail(ak, sk, period, billing_modes=("2",), max_pages=3)
        return float(bill_total(scan["rows"]) or 0)

    return _cached(("bill_total", ak, period), ttl, produce)


BILL_TIME_FMT = "%Y-%m-%d %H:%M:%S"


def bill_segment_ms(value) -> int | None:
    """账单明细里的 ExpenseBeginTime/ExpenseEndTime（形如 2026-11-26 12:40:00，本地时间）。"""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return int(_dt.datetime.strptime(value.strip(), BILL_TIME_FMT).timestamp() * 1000)
    except ValueError:
        return None


def sum_bill_window(rows: list[dict], since_ms: int) -> dict:
    """把"计费使用时间落在 since_ms 之后"的明细行求和（纯函数，便于单测）。

    每行是 5 分钟一段的按量扣费，因此按段起点过滤就能得到真正的滚动窗口，
    与"今日/昨日"这种自然日口径无关。
    """
    total = 0.0
    used = 0
    buckets = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        begin = bill_segment_ms(row.get("ExpenseBeginTime")) or bill_segment_ms(row.get("TradeTime"))
        if begin is None or begin < since_ms:
            continue
        try:
            amount = float(row.get("PayableAmount") or 0)
        except (TypeError, ValueError):
            continue
        total += amount
        used += 1
        buckets.add(begin // 3_600_000)
    return {"amount": round(total, 2), "rows": used, "hours": len(buckets)}


def bill_spend_window(ak: str, sk: str, hours: int = 24) -> dict | None:
    """官方按量计费账单里"最近 N 小时"的实付金额（滚动窗口，5 分钟粒度，缓存 10 分钟）。"""
    now = _dt.datetime.now()
    since_ms = int((now - _dt.timedelta(hours=hours)).timestamp() * 1000)
    return _cached(("spend_window", ak, hours), SPEND_WINDOW_TTL_MS,
                   lambda: _fetch_spend_window(ak, sk, hours, since_ms))


def _fetch_spend_window(ak: str, sk: str, hours: int, since_ms: int) -> dict | None:
    """拉取窗口跨越的自然日账单并求和；ListBillDetail 只取按量计费（BillingMode=2）。"""
    now = _dt.datetime.now()
    rows: list[dict] = []
    for day in sorted({_dt.datetime.fromtimestamp(since_ms / 1000).date(), now.date()}):
        try:
            detail = list_bill_detail(ak, sk, day.strftime("%Y-%m"), date=day.isoformat(),
                                      billing_modes=("2",), max_pages=6)
        except (RuntimeError, urllib.error.URLError, ValueError):
            return None
        rows.extend(detail["rows"])
    summed = sum_bill_window(rows, since_ms)
    return {
        **summed,
        "windowHours": hours,
        "since": since_ms,
        "fetchedAt": now_ms(),
        "basis": f"官方按量计费账单明细（近 {hours} 小时滚动窗口，实付金额）",
        "quality": {"level": "official_bill", "confidence": "high"},
    }


KIMI_SESSIONS_DIR = pathlib.Path.home() / ".kimi-code" / "sessions"
VOLC_WIRE_HINTS = ("cc-switch-volc-api/",)
# 火山方舟同一个 host 承载两套计费：Agent Plan（/api/plan*）与 API 按量
# （/api/v3*、/api/compatible*）。两张卡的「上次调用」必须按路径区分，不能只按
# host 合并，否则 Agent Plan 调用会算到按量卡（或反过来）。
VOLC_HOSTS = ("ark.cn-beijing.volces.com", "ark.*.volces.com")
VOLC_PLAN_PATHS = ("/api/plan*",)
VOLC_API_PATHS = ("/api/v3*", "/api/compatible*")
WIRE_TAIL_BYTES = 400_000
_WIRE_FILE_CACHE = {}
_WIRE_CACHE_LOCK = threading.Lock()
# 冒烟测试阈值（与 sources.kimi_wire_records 同一口径，改动要两边同步）
SMOKE_OUTPUT_MAX = 64
WIRE_TOOL_EVENTS = ("task.started", "task.terminated", "task.updated",
                    "interaction.request", "permission.record_approval_result",
                    "tools.update_store", "agent.turn.started")


def _wire_file_records(path):
    """按 (path, mtime, size) 缓存每个 wire.jsonl 的 usage.record 与工具事件数。

    返回 [(ts, total_tokens)] 与 tools 计数；tools 用于冒烟测试判定
    （会话全程无工具活动 + 输出极短 → 连通性自检，不算「上次调用」）。
    """
    try:
        stat = path.stat()
    except OSError:
        return None, 0
    key = (stat.st_mtime_ns, stat.st_size)
    name = str(path)
    with _WIRE_CACHE_LOCK:
        hit = _WIRE_FILE_CACHE.get(name)
    if hit and hit["key"] == key:
        return hit["records"], hit["tools"]
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, stat.st_size - WIRE_TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace")
    except OSError:
        return None, 0
    records = []
    tools = 0
    for line in tail.splitlines():
        if '"usage.record"' not in line:
            if any(f'"{event}"' in line for event in WIRE_TOOL_EVENTS):
                tools += 1
            continue
        if not any(h in line for h in VOLC_WIRE_HINTS):
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        ts = row.get("time")
        if not isinstance(ts, (int, float)):
            continue
        usage = row.get("usage") or {}
        tok = sum(float(usage.get(k) or 0) for k in (
            "inputOther", "output", "inputCacheRead", "inputCacheCreation"))
        output = usage.get("output")
        records.append((int(ts), tok, output))
    with _WIRE_CACHE_LOCK:
        _WIRE_FILE_CACHE[name] = {"key": key, "records": records, "tools": tools}
    return records, tools


def _kimi_wire_stats(days=7):
    """一次扫描 Kimi Code 会话日志：最近调用时间 + 活跃小时 + token。

    Kimi Code 直连火山不经过 cc-switch 代理，proxy_request_logs 里没有记录；
    每次模型调用都会在会话 wire.jsonl 写一条 usage.record，这里只读尾部。
    文件级缓存按 (mtime, size) 失效，同一轮只解析一遍，空闲时不重复读盘。

    「最近调用」排除冒烟测试（agent 自检 `-p "回复数字 N"`）：会话无工具活动
    且输出极短时不算人在使用（规则见 sources.__init__.kimi_wire_records）。
    """
    try:
        files = sorted(KIMI_SESSIONS_DIR.glob("**/wire.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:12]
    except OSError:
        return None
    now = now_ms()
    cutoff = now - days * 86400_000
    cutoff24 = now - 86400_000
    buckets = set()
    buckets24 = set()
    tokens24 = 0.0
    tokens7 = 0.0
    newest = 0
    newest_any = 0
    for path in files:
        records, tools = _wire_file_records(path)
        if not records:
            continue
        for ts, tok, output in records:
            newest_any = max(newest_any, ts)
            smoke = (tools == 0 and isinstance(output, (int, float))
                     and output <= SMOKE_OUTPUT_MAX)
            # 活跃小时与 token 也排除冒烟：自检会把"活跃期"凭空顶出来，
            # 让"最近 N 天活跃"看着像有人天天用。
            if not smoke:
                newest = max(newest, ts)
            if ts >= cutoff:
                if not smoke:
                    buckets.add(ts // 3600_000)
                    tokens7 += tok
            if ts >= cutoff24:
                if not smoke:
                    buckets24.add(ts // 3600_000)
                    tokens24 += tok
    if not newest:
        # 只找到冒烟调用：不把这些自检当成"人在用"，但仍保留 latestAny 供诊断
        return {"hours": 0, "hours24": 0, "days": days, "latest": None,
                "latestAny": newest_any or None, "smokeOnly": True,
                "perDay": 0.0, "tokens24": 0, "tokens7": 0}
    return {"hours": len(buckets), "hours24": len(buckets24),
            "days": days, "latest": newest, "latestAny": newest_any or newest,
            "perDay": round(len(buckets) / days, 1),
            "tokens24": round(tokens24), "tokens7": round(tokens7)}

def _direct_activity(card, instance=None):
    """客户端直连/经代理调用火山对应端点的最近一次（按 host + 路径区分两卡）。

    客户端日志没有 Key 维度，只归默认 Key 实例；第二把 Key 只认网关部署标签
    （或未来接入的 Key 精确反查），不能借用默认卡的本机痕迹。
    """
    if not is_primary_key_env(instance):
        return None, None
    if card == "volc":
        paths, label = VOLC_PLAN_PATHS, "火山 Agent Plan 端点"
    else:
        paths, label = VOLC_API_PATHS, "火山 API 按量端点"
    try:
        found = client_activity_for_host(VOLC_HOSTS, path_patterns=paths)
    except Exception:  # noqa: BLE001 客户端日志不可读不影响额度查询
        return None, None
    if not found:
        return None, None
    at, source = max(found, key=lambda item: item[0])
    return at, f"{source}（{label}直连归因）"


def _activity_pair(card, extra_candidates=(), instance=None):
    """网关与直连客户端两路的「上次调用」取最新，返回 (epoch_ms, 来源说明)。

    网关按实例 key_env 对应的部署标签过滤（缺标签 fail-closed）。
    """
    gateway_label = ("LiteLLM Gateway SpendLogs（火山 Agent Plan 实际部署）"
                     if card == "volc"
                     else "LiteLLM Gateway SpendLogs（火山 API 实际部署）")
    candidates = list(extra_candidates)
    try:
        gateway = gateway_key_activity(card, instance)
        if gateway:
            candidates.append((gateway, gateway_label))
    except Exception:  # noqa: BLE001
        pass
    direct, direct_source = _direct_activity(card, instance)
    if direct:
        candidates.append((direct, direct_source))
    if not candidates:
        return None, None
    return max(candidates, key=lambda item: item[0])


def _attach_card_activity(extras, card, extra_candidates=(), instance=None):
    at, source = _activity_pair(card, extra_candidates, instance)
    return attach_activity(extras, at, source)


def _credentials(instance):
    creds = instance.get("credentials", {})
    return (creds.get("access_key") or "").strip(), (creds.get("secret_key") or "").strip()


def _usage_report(ak: str, sk: str, days: int) -> dict | None:
    today = _dt.date.today()
    start_date = today - _dt.timedelta(days=days - 1)
    body = {
        "QueryInterval": "Day",
        "Filter": {"StartTime": start_date.isoformat(), "EndTime": today.isoformat()},
    }
    try:
        data = call(ak, sk, ARK_HOST, "ark", "GetUsageDetails", "2024-01-01", body)
    except (RuntimeError, urllib.error.URLError, ValueError):
        return None
    result = data.get("Result") if isinstance(data, dict) else None
    details = result.get("Details") if isinstance(result, dict) else None
    if not isinstance(details, list):
        return None
    report = {}
    for item in details:
        if not isinstance(item, dict) or not item.get("Time"):
            continue
        date_str = _dt.datetime.fromtimestamp(item["Time"] / 1000).strftime("%Y-%m-%d")
        model = item.get("ObjectName") or "未知"
        usage = num(item.get("Usage"), 0.0)
        report.setdefault(date_str, {})
        report[date_str][model] = report[date_str].get(model, 0.0) + usage
    return report


def _usage_report_cached(ak: str, sk: str, days: int) -> dict | None:
    return _cached(("usage", ak, days), USAGE_CACHE_TTL_MS,
                   lambda: _usage_report(ak, sk, days))


class VolcAdapter(BaseAdapter):
    """Agent Plan 套餐额度，不包含 API 钱包扣款。"""

    type_id = "volc"

    def fetch(self, instance):
        ak, sk = _credentials(instance)
        if not ak or not sk:
            return Result(error="未配置 IAM AccessKey / SecretKey（注意不是方舟 API Key）",
                          status="unconfigured",
                          extras=_attach_card_activity({}, "volc", instance=instance))
        seat_id = str((instance.get("options", {}) or {}).get("seat_id") or "").strip()
        start = now_ms()
        action = "GetSeatAFPUsage" if seat_id else "GetAFPUsage"
        try:
            if seat_id:
                raw = call(ak, sk, ARK_HOST, "ark", action, "2024-01-01", {"SeatIDs": [seat_id]})
                cleaned = clean_team_plan(raw)
            else:
                raw = call(ak, sk, ARK_HOST, "ark", action, "2024-01-01")
                cleaned = clean_plan(raw)
        except (RuntimeError, urllib.error.URLError, ValueError) as exc:
            return Result(error=f"AFP {action}: {exc}", status="blocked",
                          extras=_attach_card_activity({}, "volc", instance=instance),
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none"})
        seats = cleaned.get("SeatAFPUsages") if isinstance(cleaned.get("SeatAFPUsages"), list) else [cleaned]
        windows = []
        for seat in seats:
            prefix = f"seat_{seat.get('SeatID')}_" if seat.get("SeatID") else ""
            label_prefix = f"{seat.get('SeatID')} · " if seat.get("SeatID") else ""
            for field, key, label in WINDOWS:
                win = seat.get(field)
                if not isinstance(win, dict):
                    continue
                windows.append(make_window(
                    prefix + key, label_prefix + label,
                    used=win.get("Used"), limit=win.get("Quota"), unit="AFP",
                    remaining=win.get("Remaining"), reset_at=win.get("ResetTime"),
                    subscribe_at=win.get("SubscribeTime"),
                ))
        monthly = (seats[-1].get("AFPMonthly") if seats else None) or {}
        plan_type = cleaned.get("PlanType") or (seats[-1].get("PlanType") if seats else None)
        subscription = None
        try:
            subscription = fetch_subscription(ak, sk, plan_type)
        except (RuntimeError, urllib.error.URLError, ValueError):
            # 订阅接口无权限/不可用时保留月窗信息，不让整卡失败
            subscription = None
        plan_period = subscription or {
            "startsAt": monthly.get("SubscribeTime"),
            "endsAt": monthly.get("ResetTime"),
            "semantics": "以 Agent Plan 月窗的订阅/重置时间表示套餐周期",
        }
        extras = {
            "seatId": seat_id or None,
            "planType": plan_type,
            "planPeriod": plan_period,
            "planSubscription": subscription,
            "quotaSemantics": "AFP 套餐额度独立于火山 API 钱包，余额不用于抵扣 Agent Plan",
        }
        attach_activity(extras, *_activity_pair("volc", instance=instance))
        return Result(ok=bool(windows), status="ok" if windows else "blocked",
                      error=None if windows else "未返回 Agent Plan 额度窗口",
                      windows=windows, extras=extras, raw={"quota": raw},
                      fetched_at=start, latency_ms=now_ms() - start,
                      quality={"level": "official_api_exact", "confidence": "high",
                               "basis": f"{action} Agent Plan quota"})

    def fetch_report(self, instance, days=14):
        ak, sk = _credentials(instance)
        if not ak or not sk:
            return None
        return _usage_report_cached(ak, sk, days)


class VolcApiAdapter(BaseAdapter):
    """火山 API 按量账户余额与近期用量。"""

    type_id = "volc_api"

    def fetch(self, instance):
        ak, sk = _credentials(instance)
        if not ak or not sk:
            return Result(error="未配置 IAM AccessKey / SecretKey", status="unconfigured",
                          extras=_attach_card_activity({}, "volc_api", instance=instance))
        start = now_ms()
        balances, errors = [], []
        # 方舟"按模型日聚合"属于 Agent Plan 套餐用量，不属于按量 API 账户，故不在此卡展示
        try:
            balance_raw = call(ak, sk, BILLING_HOST, "billing", "QueryBalanceAcct", "2022-01-01", {})
            balance = clean_balance(balance_raw)
            details = []
            for field, label in (("CashBalance", "现金"), ("ArrearsBalance", "欠费"),
                                 ("FreezeAmount", "冻结")):
                amount = num(balance.get(field))
                if amount is not None:
                    details.append({"label": label, "amount": amount})
            if balance.get("AvailableBalance") is not None:
                balances.append(make_balance(
                    "API 可用余额", balance.get("AvailableBalance"),
                    balance.get("Currency") or "CNY", details))
        except (RuntimeError, urllib.error.URLError, ValueError) as exc:
            errors.append(f"账户余额: {exc}")
        ok = bool(balances)
        extras = {
            "balanceSemantics": "扣费优先使用 quota，再扣现金（quota 与现金 1:1）",
        }
        primary = is_primary_key_env(instance)
        hours = _kimi_wire_stats() if primary else None
        # 只有真实使用（有工具活动 / 非自检）才把活跃期写进卡片；只测过连通性的
        # 会话不应让"最近 N 天活跃"看起来像有人在用。本机会话日志只归默认 Key。
        if hours and not hours.get("smokeOnly"):
            extras["sessionActiveHours"] = hours
        # 本月方舟 tokens（与月度账单同口径，用来折算每百万 tokens 成本与活跃时速率）
        try:
            report = _usage_report_cached(ak, sk, 31) or {}
            month_prefix = _dt.date.today().strftime("%Y-%m")
            monthly_tokens = sum(
                sum(models.values()) for day, models in report.items()
                if day.startswith(month_prefix))
            if monthly_tokens:
                extras["monthlyUsageTokens"] = round(monthly_tokens)
        except Exception as exc:  # noqa: BLE001 估算用数据，失败不影响主流程
            extras.setdefault("warnings", []).append(f"用量统计: {exc}")
        extra_candidates = []
        if (hours or {}).get("latest"):
            extra_candidates.append(((hours or {})["latest"],
                                     "Kimi Code 会话日志 usage.record（火山 API 直连）"))
        attach_activity(extras, *_activity_pair("volc_api", extra_candidates, instance))
        if errors:
            extras["warnings"] = errors
        bills = []
        try:
            today = _dt.date.today()
            for back in (0, 1, 2):
                month = today.month - back
                year = today.year
                while month <= 0:
                    month += 12
                    year -= 1
                period = f"{year:04d}-{month:02d}"
                total = bill_total_for_period(ak, sk, period, current=back == 0)
                bills.append({
                    "period": period, "label": "按量账单", "amount": total,
                    "currency": "CNY", "estimated": back == 0,
                    "semantics": "费用中心按量计费账单（不含包年包月订阅费）；当期可能仍在出账",
                    "quality": {"level": "official_bill", "confidence": "high"},
                })
        except Exception as exc:  # noqa: BLE001 —— 账单是附加信息，失败不影响主体
            extras.setdefault("warnings", []).append(f"账单查询: {exc}")
        # 近 24 小时的真实按量消耗：账单明细是 5 分钟一段，可按段起点做滚动窗口求和
        try:
            window = bill_spend_window(ak, sk)
            if window:
                extras["billSpend24h"] = window
            else:
                extras.setdefault("warnings", []).append("近 24h 按量账单: 查询失败，回退估算")
        except Exception as exc:  # noqa: BLE001 —— 估算用数据，失败不影响主流程
            extras.setdefault("warnings", []).append(f"近 24h 按量账单: {exc}")
        return Result(
            ok=ok, error="；".join(errors) or None,
            status="partial" if errors and ok else ("ok" if ok else "error"),
            balances=balances, usages=[], bills=bills, extras=extras,
            raw={"balanceOk": bool(balances)},
            fetched_at=start, latency_ms=now_ms() - start,
            quality={"level": "official_api_exact", "confidence": "high" if ok else "none",
                     "basis": "QueryBalanceAcct + ListBillDetail（按量 API）"},
        )
