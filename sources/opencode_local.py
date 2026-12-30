"""OpenCode 免费池的本地观察与手动真实探测。

数据源有两个：
① opencode 自己的会话库 `~/.local/share/opencode/opencode.db`（权威、实时；
   cc-switch 只是它的同步副本，cc-switch 没运行时副本会停在旧数据）；
② cc-switch 的 `proxy_request_logs`（历史镜像，保留更早的会话）。
按消息 ID 去重合并，cc-switch 已有的一律保留、只补它还没同步到的消息。
"""
import datetime as dt
import json
import math
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import string
import subprocess
import time

from . import BaseAdapter, Result, epoch_ms, make_window, now_ms
from tm.key_env import is_primary_key_env

DEFAULT_DB_PATH = str(pathlib.Path.home() / ".cc-switch" / "cc-switch.db")
DEFAULT_OPENCODE_DB_PATH = pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"
PROBE_PROMPT = "Reply only: ok"
# 探测会话在各表中可能留下的关联列（v2 + 旧表 + 事件/指令状态等）。
_PROBE_SESSION_TABLES = (
    ("session_message", "session_id"),
    ("session_part", "session_id"),
    ("session_asset", "session_id"),
    ("blob_ref_v2", "session_id"),
    ("blob_ref", "session_id"),
    ("blob_v2", "session_id"),
    ("session_inbox", "session_id"),
    ("session_share", "session_id"),
    ("todo", "session_id"),
    ("message", "session_id"),
    ("part", "session_id"),
    ("artifact", "session_id"),
    ("automation", "session_id"),
    ("instruction_entry", "session_id"),
    ("instruction_state", "session_id"),
    ("job", "session_id"),
    ("job", "child_session_id"),
    ("codemode_repl_blob_ref", "session_id"),
    ("codemode_repl_session", "session_id"),
    ("event", "aggregate_id"),
    ("event_sequence", "aggregate_id"),
)
OPENCODE_FREE_PROVIDER = "opencode"
DEFAULT_FREE_MODEL = "deepseek-v4.1-flash-free"
EXHAUSTION_MARKERS = (
    "free usage limit reached",
    # 2026-12-22 实测：开通 OpenCode Go 后，免费池 429 的顶层文案变成
    # "OpenCode Go is active. Switch to an OpenCode Go model to keep going."，
    # 原始 "Free usage limit reached" 只出现在 error.response.body 里。
    "opencode go is active",
    "switch to an opencode go model",
    "freelimitgoactiveerror",
    "provider.go-active",
)
# 兼容旧记录/旧调用方的单数常量；新代码统一用 is_exhaustion_message。
EXHAUSTION_MARKER = EXHAUSTION_MARKERS[0]
# 本地数据源没有官方 reset 字段；按用户 2026-11-28 实测截图，暂以本地 08:34 划分额度日。
QUOTA_RESET_HOUR = 8
QUOTA_RESET_MINUTE = 34
QUOTA_RESET_LOCAL = f"{QUOTA_RESET_HOUR:02d}:{QUOTA_RESET_MINUTE:02d}"
QUOTA_DAY_SQL = ("DATE(created_at, 'unixepoch', 'localtime', "
                 f"'-{QUOTA_RESET_HOUR} hours', '-{QUOTA_RESET_MINUTE} minutes')")


def quota_day_for(value=None):
    """返回本地 08:34 额度日；凌晨到 08:33 仍属于前一额度日。"""
    value = value or dt.datetime.now()
    day = value.date()
    if value.hour * 60 + value.minute < QUOTA_RESET_HOUR * 60 + QUOTA_RESET_MINUTE:
        day -= dt.timedelta(days=1)
    return day.isoformat()


def quota_history_cutoff(days, now=None):
    """历史查询从最早额度日的 08:34 开始，而非自然日午夜。"""
    value = now or dt.datetime.now()
    first_day = dt.date.fromisoformat(quota_day_for(value)) - dt.timedelta(days=days - 1)
    start = value.replace(year=first_day.year, month=first_day.month, day=first_day.day,
                          hour=QUOTA_RESET_HOUR, minute=QUOTA_RESET_MINUTE,
                          second=0, microsecond=0)
    return int(start.timestamp())


def is_exhaustion_message(text):
    """错误文本是否明确表示免费池耗尽（兼容 OpenCode Go 开通后的 go-active 文案）。"""
    value = str(text or "").lower()
    return any(marker in value for marker in EXHAUSTION_MARKERS)


def is_go_active_exhaustion(text):
    """是否属于「OpenCode Go 已开通、免费池耗尽，需切换 Go 模型」这一种形态。"""
    value = str(text or "").lower()
    return any(marker in value for marker in (
        "opencode go is active", "switch to an opencode go model",
        "freelimitgoactiveerror", "provider.go-active"))


def is_confirmed_exhaustion(record):
    """只有明确额度耗尽文本或 confirmed 标记才算确认；普通 429 只是疑似限流。"""
    if not isinstance(record, dict):
        return False
    if "confirmed" in record:
        return record.get("confirmed") is True
    return is_exhaustion_message(record.get("source"))


def quota_day_for_epoch(seconds):
    """按本地时间把 epoch 秒归入 08:34 额度日（与 QUOTA_DAY_SQL 同口径）。"""
    local = time.localtime(int(seconds))
    day = dt.date(local.tm_year, local.tm_mon, local.tm_mday)
    if local.tm_hour * 60 + local.tm_min < QUOTA_RESET_HOUR * 60 + QUOTA_RESET_MINUTE:
        day -= dt.timedelta(days=1)
    return day.isoformat()


def _safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def opencode_db_path(instance):
    """opencode 会话库路径；选项留空时用默认位置，显式不存在的路径等于禁用。"""
    raw = str((instance.get("options") or {}).get("opencode_db") or "").strip()
    return pathlib.Path(raw).expanduser() if raw else DEFAULT_OPENCODE_DB_PATH


def credential_ids_for_instance(instance):
    """实例绑定的 OpenCode credential 表 ID 列表（逗号/空白分隔，保持顺序去重）。"""
    raw = (instance.get("options") or {}).get("credential_ids")
    if isinstance(raw, (list, tuple, set)):
        parts = [str(item or "") for item in raw]
    else:
        parts = re.split(r"[\s,;]+", str(raw or ""))
    out = []
    for part in parts:
        value = part.strip()
        if value and value not in out:
            out.append(value)
    return out


def _credential_scope(instance, db_path=None):
    """返回 (生效凭证 ID 元组, 是否默认 Key 实例)；第二实例缺绑定 = fail-closed。"""
    ids = tuple(resolve_credential_ids(instance, db_path))
    return ids, is_primary_key_env(instance)


def _scope_allows(ids, primary, credential_id):
    """记录归属规则：显式 ID 命中；默认（第一把 Key）实例额外兜底无凭证/未映射历史。"""
    if credential_id in ids:
        return True
    if credential_id is None and primary:
        return True
    return primary and not ids


def _read_credential_map(path):
    """读取 opencode 会话库里 assistant 消息的凭证归属映射（消息 ID / 会话 ID 兜底）。"""
    path = pathlib.Path(path)
    if not path.exists():
        return {}, {}
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return {}, {}
    try:
        try:
            rows = connection.execute("""
                SELECT id, session_id, type,
                       CASE WHEN json_valid(data)
                            THEN json_extract(data, '$.credentialID') END
                FROM session_message
                WHERE type = 'assistant'
                   OR CASE WHEN json_valid(data)
                           THEN json_extract(data, '$.credentialID') END IS NOT NULL
            """).fetchall()
        except sqlite3.Error:
            try:
                raw_rows = connection.execute(
                    "SELECT id, session_id, type, data FROM session_message"
                ).fetchall()
            except sqlite3.Error:
                return {}, {}
            rows = []
            for mid, sid, mtype, data in raw_rows:
                try:
                    cid = (json.loads(data) or {}).get("credentialID")
                except (TypeError, ValueError):
                    cid = None
                rows.append((mid, sid, mtype, cid))
    finally:
        connection.close()
    message_cred = {}
    session_creds = {}
    for mid, sid, mtype, cid in rows:
        value = str(cid).strip() if cid not in (None, "") else None
        if mtype == "assistant":
            if mid:
                message_cred[str(mid)] = value
            if sid:
                session_creds.setdefault(str(sid), set()).add(value)
        elif value is not None:
            # 非 assistant（如 compaction）同样带 credentialID：直接按消息 ID 归属，
            # 也作为会话归属证据，避免同会话混用两把 Key 时被错误按会话兜底。
            if mid:
                message_cred[str(mid)] = value
            if sid:
                session_creds.setdefault(str(sid), set()).add(value)
    return message_cred, session_creds


def _resolve_cc_credential(record, message_cred, session_creds):
    """cc-switch 镜像没有凭证列：先按消息 ID 回查，再按会话内唯一凭证兜底。"""
    mid = str(record.get("id") or "")
    if mid and mid in message_cred:
        return message_cred[mid]
    sid = str(record.get("session_id") or "")
    values = session_creds.get(sid) if sid else None
    if values and len(values) == 1:
        return next(iter(values))
    return None


def _read_cc_switch_records(path, cutoff):
    """cc-switch 里 opencode 免费池的镜像记录（逐条返回，便于与 opencode 去重）。"""
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(proxy_request_logs)")}
        if "model" not in columns:
            raise sqlite3.OperationalError("缺少 proxy_request_logs 表")
        request_col = "request_id" if "request_id" in columns else "NULL"
        session_col = "session_id" if "session_id" in columns else "NULL"
        rows = connection.execute(f"""
            SELECT {request_col} request_id, {session_col} session_id, model, created_at,
                   status_code, error_message,
                   COALESCE(input_tokens, 0), COALESCE(output_tokens, 0),
                   COALESCE(cache_read_tokens, 0), COALESCE(cache_creation_tokens, 0),
                   total_cost_usd
            FROM proxy_request_logs
            WHERE data_source = 'opencode_session' AND model LIKE '%-free'
              AND created_at >= ?
        """, (int(cutoff),)).fetchall()
    finally:
        connection.close()
    records = []
    for (rid, session, model, created, status, error, inp, out,
         cache_read, cache_write, cost) in rows:
        message_id = str(rid or "").rsplit(":", 1)[-1] if rid else ""
        session_id = str(session or "")
        if not session_id and rid:
            parts = str(rid).split(":")
            if len(parts) >= 3:
                session_id = parts[1]
        try:
            cost_value = float(cost or 0)
        except (TypeError, ValueError):
            cost_value = 0.0
        records.append({
            "id": message_id, "session_id": session_id, "source": "cc-switch",
            "model": str(model or ""),
            "created_at": _safe_int(created), "status_code": _safe_int(status),
            "error_message": str(error or ""),
            "input_tokens": _safe_int(inp), "output_tokens": _safe_int(out),
            "cache_read_tokens": _safe_int(cache_read),
            "cache_creation_tokens": _safe_int(cache_write),
            "cost_usd": cost_value,
        })
    return records


def _error_text(error):
    """把 opencode 错误对象里的 message/type/response.body 拼成可检索文本。

    OpenCode Go 开通后，顶层 `message` 变成 "OpenCode Go is active..."，
    真正的 "Free usage limit reached" 只在 `response.body` 的 JSON 里；只读
    `message` 会漏掉耗尽确认，卡片继续拿旧的历史分母显示 100%+。
    """
    if not isinstance(error, dict) or not error:
        return ""
    parts = []
    message = str(error.get("message") or "").strip()
    if message:
        parts.append(message)
    response = error.get("response") or {}
    body = response.get("body") if isinstance(response, dict) else None
    if body:
        parts.append(body if isinstance(body, str)
                     else json.dumps(body, ensure_ascii=False))
    error_type = str(error.get("type") or "").strip()
    if error_type:
        parts.append(error_type)
    return " | ".join(parts)


def _read_opencode_records(path, cutoff):
    """从 opencode 自己的会话库读免费模型 assistant 消息。

    token 字段换算已与 cc-switch 镜像逐条核对（4830 条完全一致）：
    input=input；output=output+reasoning；cache_read=cache.read；
    cache_creation=cache.write；created_at=floor(time_created/1000)。
    """
    connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        rows = connection.execute("""
            SELECT id, time_created, data FROM session_message
            WHERE type = 'assistant' AND time_created >= ? AND data LIKE '%-free%'
            ORDER BY time_created
        """, (int(cutoff) * 1000,)).fetchall()
    finally:
        connection.close()
    records = []
    for message_id, created_ms, data in rows:
        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            continue
        model_obj = message.get("model") or {}
        model = str(model_obj.get("id") or "")
        if str(model_obj.get("providerID") or "") != OPENCODE_FREE_PROVIDER:
            continue
        if not model.endswith("-free"):
            continue
        tokens = message.get("tokens") or {}
        cache = tokens.get("cache") or {}
        error = message.get("error") or {}
        status, error_text = 200, ""
        if isinstance(error, dict) and error:
            status = _safe_int(error.get("status"), 500) or 500
            error_text = _error_text(error)
        elif str(message.get("finish") or "") == "error":
            status, error_text = 500, "opencode 记录到未分类失败（finish=error）"
        try:
            cost_value = float(message.get("cost") or 0)
        except (TypeError, ValueError):
            cost_value = 0.0
        credential_id = message.get("credentialID")
        credential_id = str(credential_id).strip() if credential_id not in (None, "") else None
        records.append({
            "id": str(message_id or ""), "source": "opencode", "model": model,
            "created_at": int(created_ms // 1000),
            "credential_id": credential_id,
            "status_code": status, "error_message": error_text,
            "input_tokens": _safe_int(tokens.get("input")),
            "output_tokens": (_safe_int(tokens.get("output"))
                              + _safe_int(tokens.get("reasoning"))),
            "cache_read_tokens": _safe_int(cache.get("read")),
            "cache_creation_tokens": _safe_int(cache.get("write")),
            "cost_usd": cost_value,
        })
    return records


def _positive_tokens(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return int(number) if number.is_integer() else number


def build_observed_window(current_tokens, daily_totals, history_days=7, exhaustion=None, today=None):
    """计算免费池参考分母；调度层与适配器共用，避免刷新后恢复旧算法。

    优先级：当前额度日明确耗尽（当日总量直接为 100%）→ 最近确认耗尽量 →
    上一额度日总量 → 最近更早非零观察日。当前额度日永远不作为自己的历史参考分母。
    """
    today = today or quota_day_for()
    daily_totals = daily_totals if isinstance(daily_totals, dict) else {}
    try:
        current = max(0.0, float(current_tokens or 0))
    except (TypeError, ValueError):
        current = 0.0
    if not math.isfinite(current):
        current = 0.0
    current = int(current) if current.is_integer() else current
    try:
        yesterday = (dt.date.fromisoformat(today) - dt.timedelta(days=1)).isoformat()
    except ValueError:
        yesterday = None
    previous_tokens = _positive_tokens(daily_totals.get(yesterday)) if yesterday else None

    confirmed = is_confirmed_exhaustion(exhaustion)
    event_day = str((exhaustion or {}).get("day") or "") if isinstance(exhaustion, dict) else ""
    event_tokens = _positive_tokens((exhaustion or {}).get("dayTokens")) if confirmed else None
    current_day_exhausted = confirmed and event_day == today
    reference_day = None
    if current_day_exhausted:
        limit, percent = current, 100.0
        source = "current_day_exhausted"
        label = "今日已确认耗尽"
        semantics = "自动或手动探测明确确认今日免费额度已耗尽；以当前本地观察到的今日 token 总量为 100%"
    elif confirmed and event_day < today and event_tokens is not None:
        limit = event_tokens
        percent = round(current / limit * 100.0, 2)
        source, reference_day = "confirmed_exhaustion", event_day
        label = "今日 / 最近确认耗尽量"
        semantics = "今日 token 相对最近一次明确确认耗尽时的当日 token；不是官方精确总额度"
    elif previous_tokens is not None:
        limit = previous_tokens
        percent = round(current / limit * 100.0, 2)
        source, reference_day = "previous_day", yesterday
        label = "今日 / 昨日用量"
        semantics = "今日 token 相对上一额度日免费 token 总量；不是官方剩余额度"
    else:
        earlier = []
        for day, value in daily_totals.items():
            tokens = _positive_tokens(value)
            if isinstance(day, str) and day < today and tokens is not None:
                earlier.append((day, tokens))
        if earlier:
            reference_day, limit = max(earlier, key=lambda item: item[0])
            percent = round(current / limit * 100.0, 2)
            source = "recent_observed"
            label = "今日 / 最近非零观察日"
            semantics = f"昨日无有效记录，回退到最近非零观察日 {reference_day}；不是官方剩余额度"
        else:
            limit, percent, source = None, None, "none"
            label = "今日免费用量"
            semantics = "暂无确认耗尽量或历史非零观察日，不伪造参考百分比"

    window = make_window(
        "observed_peak", label, used=current, limit=limit, unit="tokens",
        percent=percent, remaining=None,
    )
    window.update({
        "remaining": None, "estimated": True, "alertable": False,
        "referenceDays": history_days, "currentDayTokens": current,
        "previousDayTokens": previous_tokens, "referenceSource": source,
        "referenceDay": reference_day, "currentDayExhausted": current_day_exhausted,
        "quotaDayResetLocal": QUOTA_RESET_LOCAL, "quotaDayResetEstimated": True,
        "quotaSemantics": (semantics + f"；额度日按本地 {QUOTA_RESET_LOCAL} 划分"
                           "（用户实测回退，非官方精确重置时间）；仅覆盖 cc-switch 已同步会话"),
    })
    return window


def find_opencode(configured=None):
    if configured:
        return configured
    for name in ("opencode.exe", "opencode.cmd", "opencode.bat"):
        found = shutil.which(name)
        if found:
            return found
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidate = pathlib.Path(appdata) / "npm/node_modules/@opencode/cli/bin/opencode.exe"
        if candidate.exists():
            return str(candidate)
    return None


def new_probe_session_id():
    """生成 opencode 形态的会话 ID，让探测结束后能精确删除刚创建的会话。"""
    suffix = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(14))
    return f"ses_{secrets.token_hex(6)}{suffix}"


def _table_columns(connection, table):
    try:
        return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _probe_session_exists(session_id, db_path=None):
    """探测会话是否仍留下任何关联行（含 instruction_state / event_sequence 等）。"""
    path = pathlib.Path(db_path or DEFAULT_OPENCODE_DB_PATH)
    if not path.exists():
        return False
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return False
    columns_cache = {}

    def columns(table):
        if table not in columns_cache:
            columns_cache[table] = _table_columns(connection, table)
        return columns_cache[table]

    try:
        for table, column in (("session_v2", "id"), ("session", "id"), *_PROBE_SESSION_TABLES):
            if column not in columns(table):
                continue
            try:
                if connection.execute(
                        f"SELECT 1 FROM {table} WHERE {column}=? LIMIT 1", (session_id,)).fetchone():
                    return True
            except sqlite3.Error:
                continue
        return False
    finally:
        connection.close()


def _delete_probe_session_rows(session_id, db_path=None):
    """直接清理 opencode SQLite 里的探测会话（CLI 删除失败时的兜底）。"""
    path = pathlib.Path(db_path or DEFAULT_OPENCODE_DB_PATH)
    if not path.exists():
        return False
    try:
        connection = sqlite3.connect(str(path), timeout=5)
    except sqlite3.Error:
        return False
    columns_cache = {}

    def columns(table):
        if table not in columns_cache:
            columns_cache[table] = _table_columns(connection, table)
        return columns_cache[table]

    removed = False
    try:
        ids = [session_id]
        seen = {session_id}
        if "parent_id" in columns("session_v2"):
            for _ in range(5):
                marks = ",".join("?" for _ in seen)
                try:
                    rows = connection.execute(
                        f"SELECT id FROM session_v2 WHERE parent_id IN ({marks})",
                        tuple(seen)).fetchall()
                except sqlite3.Error:
                    break
                added = [row[0] for row in rows if row[0] and row[0] not in seen]
                if not added:
                    break
                seen.update(added)
                ids.extend(added)
        marks = ",".join("?" for _ in ids)
        for table, column in _PROBE_SESSION_TABLES:
            if column not in columns(table):
                continue
            try:
                connection.execute(
                    f"DELETE FROM {table} WHERE {column} IN ({marks})", ids)
            except sqlite3.Error:
                continue
        for table in ("session_v2", "session"):
            if "id" not in columns(table):
                continue
            try:
                connection.execute(f"DELETE FROM {table} WHERE id IN ({marks})", ids)
            except sqlite3.Error:
                continue
        connection.commit()
        removed = True
    except sqlite3.Error:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
    finally:
        connection.close()
    return removed and not _probe_session_exists(session_id, path)


def _delete_cc_switch_probe_records(session_id, db_path=None):
    """cc-switch 会把 opencode 会话镜像进 proxy_request_logs；探测会话一并清掉。"""
    path = pathlib.Path(db_path or DEFAULT_DB_PATH)
    if not path.exists():
        return
    try:
        connection = sqlite3.connect(str(path), timeout=3)
    except sqlite3.Error:
        return
    try:
        pattern = f"%{session_id}%"
        columns = _table_columns(connection, "proxy_request_logs")
        clauses, params = [], []
        if "session_id" in columns:
            clauses.append("session_id = ?")
            params.append(session_id)
        if "request_id" in columns:
            clauses.append("request_id LIKE ?")
            params.append(pattern)
        if clauses:
            connection.execute(
                f"DELETE FROM proxy_request_logs WHERE {' OR '.join(clauses)}", params)
        columns = _table_columns(connection, "session_usage_dedup")
        clauses, params = [], []
        for column in ("request_id", "semantic_id"):
            if column in columns:
                clauses.append(f"{column} LIKE ?")
                params.append(pattern)
        if clauses:
            connection.execute(
                f"DELETE FROM session_usage_dedup WHERE {' OR '.join(clauses)}", params)
        columns = _table_columns(connection, "session_log_sync")
        if "file_path" in columns:
            connection.execute("DELETE FROM session_log_sync WHERE file_path LIKE ?", (pattern,))
        connection.commit()
    except sqlite3.Error:
        try:
            connection.rollback()
        except sqlite3.Error:
            pass
    finally:
        connection.close()


def discard_probe_session(executable, session_id, *, opencode_db=None, cc_db_path=None):
    """探测拿到结果后删除它创建的会话记录（含 cc-switch 镜像），失败不影响探测结果。"""
    if not session_id:
        return
    if executable:
        try:
            subprocess.run(
                [executable, "session", "delete", session_id],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass
    if _probe_session_exists(session_id, opencode_db):
        _delete_probe_session_rows(session_id, opencode_db)
    _delete_cc_switch_probe_records(session_id, cc_db_path)


def _read_opencode_credentials(db_path=None):
    """只读 opencode credential 表的非敏感身份字段，用于额度归属与探测目标选择。"""
    path = pathlib.Path(db_path or DEFAULT_OPENCODE_DB_PATH)
    if not path.exists():
        return []
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return []
    try:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(credential)")}
        if "value" in columns:
            rows = connection.execute("""
                SELECT id, active,
                       CASE WHEN json_valid(value)
                            THEN json_extract(value, '$.type') END,
                       CASE WHEN json_valid(value)
                            THEN json_extract(value, '$.metadata.accountID') END,
                       CASE WHEN json_valid(value)
                            THEN json_extract(value, '$.metadata.email') END
                FROM credential WHERE integration_id = 'opencode'
            """).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, active, NULL, NULL, NULL FROM credential "
                "WHERE integration_id = 'opencode'"
            ).fetchall()
    except sqlite3.Error:
        return []
    finally:
        connection.close()
    return [
        {"id": str(row[0]), "active": bool(row[1]),
         "type": str(row[2] or "").lower(),
         "account_id": str(row[3] or "").strip(),
         "email": str(row[4] or "").strip().lower()}
        for row in rows if row[0]
    ]


def _credential_identity(row):
    """OAuth 凭证按账号身份识别（重登/token 刷新会生成新 ID，旧行保留但 active=0）。

    API Key 等无账号身份的凭证不能用身份扩散，只保留精确 ID。
    """
    if str(row.get("type") or "").lower() != "oauth":
        return None
    account_id = str(row.get("account_id") or "").strip()
    if account_id:
        return "oauth:" + account_id
    email = str(row.get("email") or "").strip().lower()
    if email:
        return "email:" + email
    return None


def resolve_credential_ids(instance, db_path=None):
    """把实例绑定的 credential_ids 展开到同一 OAuth 账号的全部凭证 ID。

    2026-12-24 实测：同一 OAuth 账号重新登录/刷新后会新增 credential 行，而
    配置里绑定的仍是旧 ID，导致当日用量全部落到另一张卡或完全漏算。这里按
    accountID（缺失时 email）识别同账号新旧凭证；读不到 credential 表时退回
    原绑定列表（fail-closed，不引入别的账号/Key）。
    """
    configured = credential_ids_for_instance(instance)
    if not configured:
        return []
    rows = _read_opencode_credentials(db_path or opencode_db_path(instance))
    if not rows:
        return configured
    by_id = {row["id"]: row for row in rows if row.get("id")}
    identities = set()
    for cid in configured:
        row = by_id.get(cid)
        if row:
            ident = _credential_identity(row)
            if ident:
                identities.add(ident)
    if not identities:
        return configured
    resolved = list(configured)
    matched = []
    for row in rows:
        cid = row.get("id")
        if not cid or cid in resolved:
            continue
        ident = _credential_identity(row)
        if ident and ident in identities:
            matched.append(cid)
    resolved.extend(sorted(matched))
    return resolved


def _probe_credential_plan(instance, db_path):
    """决定手动探测应使用哪张 OpenCode 凭证，以及是否需要临时切换 CLI 活跃凭证。"""
    ids = resolve_credential_ids(instance, db_path)
    if not ids:
        return {"target": None, "switch_from": None, "needs_switch": False}
    credentials = _read_opencode_credentials(db_path)
    if not credentials:
        raise ValueError("找不到 OpenCode credential 表或凭证记录")
    by_id = {item["id"]: item for item in credentials}
    active = [item["id"] for item in credentials if item.get("active")]
    target = next((cid for cid in ids if cid in active), None)
    if target is None:
        target = next((cid for cid in ids if cid in by_id), None)
    if target is None:
        raise ValueError(f"绑定的 OpenCode 凭证 ID 不存在：{', '.join(ids)}")
    if target in active:
        return {"target": target, "switch_from": None, "needs_switch": False}
    return {"target": target,
            "switch_from": active[0] if active else None,
            "needs_switch": True}


class OpencodeLocalAdapter(BaseAdapter):
    type_id = "opencode"

    @staticmethod
    def _path(instance):
        return pathlib.Path(str((instance.get("options", {}) or {}).get("db_path")
                                or DEFAULT_DB_PATH)).expanduser()

    @staticmethod
    def _sources(instance):
        return OpencodeLocalAdapter._path(instance), opencode_db_path(instance)

    def _collect_records(self, instance, cutoff):
        """合并两个来源并按消息 ID 去重：cc-switch 镜像优先，补 opencode 未同步的消息。

        凭证过滤在此统一执行（fetch / _daily_totals / fetch_report / probe 共用）：
        - 显式 credential_ids 命中即归该实例；
        - 默认 Key 实例（主卡）额外兜底无 credentialID 的早期历史与未映射镜像；
        - 非默认第二实例缺绑定或未命中一律丢弃（fail-closed，不借用别人的数据）。
        """
        cc_path, oc_path = self._sources(instance)
        ids, primary = _credential_scope(instance, oc_path)
        meta = {"cc_ok": False, "oc_ok": False, "errors": [],
                "cc_path": cc_path, "oc_path": oc_path,
                "credential_ids": list(ids), "credential_primary": primary}
        cc_records = []
        if cc_path.exists():
            try:
                cc_records = _read_cc_switch_records(cc_path, cutoff)
                meta["cc_ok"] = True
            except sqlite3.Error as exc:
                meta["errors"].append(f"cc-switch 查询失败: {exc}")
        else:
            meta["errors"].append(f"cc-switch 数据库不存在：{cc_path}")
        oc_records = []
        oc_usable = oc_path.exists() and oc_path.resolve() != cc_path.resolve()
        if oc_usable:
            try:
                oc_records = _read_opencode_records(oc_path, cutoff)
                meta["oc_ok"] = True
            except sqlite3.Error as exc:
                meta["errors"].append(f"opencode 会话库查询失败: {exc}")
        message_cred, session_creds = ({}, {})
        if oc_path.exists():
            message_cred, session_creds = _read_credential_map(oc_path)
        merged = []
        seen = set()
        for record in cc_records:
            record["credential_id"] = _resolve_cc_credential(
                record, message_cred, session_creds)
            if not _scope_allows(ids, primary, record["credential_id"]):
                continue
            if record["id"]:
                seen.add(record["id"])
            merged.append(record)
        for record in oc_records:
            if not _scope_allows(ids, primary, record.get("credential_id")):
                continue
            if record["id"] and record["id"] in seen:
                continue
            if record["id"]:
                seen.add(record["id"])
            merged.append(record)
        return merged, meta

    @staticmethod
    def _record_tokens(record):
        return sum(record[field] for field in (
            "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"))

    def _daily_totals(self, instance, history_days=7):
        """汇总两个来源的免费模型逐日 token，失败返回 {}。"""
        opts = instance.get("options", {}) or {}
        try:
            days = min(14, max(2, int(opts.get("history_days") or history_days)))
        except (TypeError, ValueError):
            days = history_days
        cutoff = quota_history_cutoff(days)
        records, meta = self._collect_records(instance, cutoff)
        if not meta["cc_ok"] and not meta["oc_ok"]:
            return {}
        totals = {}
        for record in records:
            day = quota_day_for_epoch(record["created_at"])
            totals[day] = totals.get(day, 0) + self._record_tokens(record)
        return totals

    def fetch(self, instance):
        start = now_ms()
        cc_path, oc_path = self._sources(instance)
        opts = instance.get("options", {}) or {}
        try:
            history_days = min(14, max(2, int(opts.get("history_days") or 7)))
        except (TypeError, ValueError):
            history_days = 7
        if not cc_path.exists() and not oc_path.exists():
            return Result(error=f"cc-switch 数据库不存在：{cc_path}", status="unconfigured",
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none"})
        cutoff = quota_history_cutoff(history_days)
        records, meta = self._collect_records(instance, cutoff)
        if not meta["cc_ok"] and not meta["oc_ok"]:
            return Result(error=f"只读查询失败: {'; '.join(meta['errors'])}", fetched_at=start,
                          latency_ms=now_ms() - start,
                          quality={"level": "local_observation", "confidence": "none"})

        models = {}
        daily_by_model = {}
        daily_totals = {}
        daily_rate_limit = {}
        daily_confirmed_exhaustion = {}
        daily_exhaustion_source = {}
        daily_exhaustion_go_active = {}
        daily_last_at = {}
        daily_last_source = {}
        for item in records:
            model = item["model"]
            day = quota_day_for_epoch(item["created_at"])
            created = item["created_at"]
            status = item["status_code"]
            tokens = self._record_tokens(item)
            daily_totals[day] = daily_totals.get(day, 0) + tokens
            model_days = daily_by_model.setdefault(model, {})
            model_days[day] = model_days.get(day, 0) + tokens
            if status == 429:
                daily_rate_limit[day] = daily_rate_limit.get(day, 0) + 1
            if is_exhaustion_message(item["error_message"]) and created >= daily_confirmed_exhaustion.get(day, 0):
                daily_confirmed_exhaustion[day] = created
                daily_exhaustion_source[day] = item["source"]
                daily_exhaustion_go_active[day] = is_go_active_exhaustion(item["error_message"])
            if created >= daily_last_at.get(day, 0):
                daily_last_at[day] = created
                daily_last_source[day] = item["source"]
            aggregate = models.setdefault(model, {
                "requests": 0, "successfulRequests": 0, "rateLimitedRequests": 0, "failedRequests": 0,
                "inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheCreationTokens": 0,
                "firstObservedAt": created, "lastObservedAt": created,
                "equivalentCost": 0.0,
            })
            aggregate["requests"] += 1
            if 200 <= status <= 299:
                aggregate["successfulRequests"] += 1
            elif status:
                aggregate["failedRequests"] += 1
            if status == 429:
                aggregate["rateLimitedRequests"] += 1
            for field in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"):
                aggregate_key = {"input_tokens": "inputTokens", "output_tokens": "outputTokens",
                                 "cache_read_tokens": "cacheReadTokens",
                                 "cache_creation_tokens": "cacheCreationTokens"}[field]
                aggregate[aggregate_key] += item[field] or 0
            aggregate["firstObservedAt"] = min(aggregate["firstObservedAt"], created)
            aggregate["lastObservedAt"] = max(aggregate["lastObservedAt"], created)
            aggregate["equivalentCost"] += item["cost_usd"] or 0

        today = quota_day_for()
        current_tokens = daily_totals.get(today, 0)
        peak_tokens = max(daily_totals.values(), default=0)
        peak_day = max(daily_totals, key=lambda d: daily_totals[d]) if daily_totals else None
        rate_limit_days = sorted((d for d, n in daily_rate_limit.items() if n), reverse=True)
        exhaustion = None
        if daily_confirmed_exhaustion:
            day = max(daily_confirmed_exhaustion)
            origin = daily_exhaustion_source.get(day)
            source = ("opencode 会话日志确认 Free usage limit reached" if origin == "opencode"
                      else "cc-switch 错误信息确认 Free usage limit reached")
            if daily_exhaustion_go_active.get(day):
                source += "（OpenCode Go 已开通：免费模型需切换 Go 模型）"
            exhaustion = {
                "at": int(daily_confirmed_exhaustion[day] * 1000),
                "day": day, "dayTokens": daily_totals.get(day, 0),
                "peakTokens": peak_tokens, "peakDay": peak_day, "confirmed": True,
                "source": source,
            }
        elif rate_limit_days:
            day = rate_limit_days[0]
            origin = daily_last_source.get(day) or "cc-switch"
            exhaustion = {
                "at": int(daily_last_at.get(day, 0) * 1000) or now_ms(),
                "day": day, "dayTokens": daily_totals.get(day, 0),
                "peakTokens": peak_tokens, "peakDay": peak_day, "confirmed": False,
                "source": f"{origin} 记录到 429（疑似限流/耗尽）",
            }
        usages = []
        for model, aggregate in sorted(models.items()):
            model_days = daily_by_model[model]
            usages.append({
                "model": model, **{key: value for key, value in aggregate.items() if key != "equivalentCost"},
                "firstObservedAt": epoch_ms(aggregate["firstObservedAt"]),
                "lastObservedAt": epoch_ms(aggregate["lastObservedAt"]),
                "currentDayTokens": model_days.get(today, 0),
                "peakDailyTokens": max(model_days.values(), default=0),
                "peakDay": max(model_days, key=lambda d: model_days[d]) if model_days else None,
                "equivalentCostUsd": round(float(aggregate["equivalentCost"]), 4),
                "costSemantics": f"近 {history_days} 天 opencode 会话日志 + cc-switch 镜像观察；刊例等价成本非实际账单",
            })
        window = build_observed_window(
            current_tokens, daily_totals, history_days, exhaustion=exhaustion, today=today)
        window.update({"peakDailyTokens": peak_tokens, "peakDay": peak_day})
        windows = [window]
        last_activity = max((usage["lastObservedAt"] or 0 for usage in usages), default=0) or None
        sources = []
        if meta["oc_ok"]:
            sources.append(f"opencode 会话日志（{meta['oc_path']}）")
        if meta["cc_ok"]:
            sources.append("cc-switch 请求日志（opencode 免费池会话，模型名以 -free 结尾）")
        credential_ids = meta.get("credential_ids") or []
        if credential_ids:
            scope_text = "凭证 " + ", ".join(credential_ids)
            if meta.get("credential_primary"):
                scope_text += " + 无凭证/未映射历史"
        elif meta.get("credential_primary"):
            scope_text = "默认 Key（未绑定凭证 ID，包含全部免费池记录）"
        else:
            scope_text = "第二把 Key 未绑定凭证（无记录）"
        extras = {
            "officialTotalUnits": None, "officialRemainingUnits": None, "officialResetTime": None,
            "quotaDayResetLocal": QUOTA_RESET_LOCAL, "quotaDayResetEstimated": True,
            "historyDays": history_days, "dailyTotals": daily_totals, "currentDay": today,
            "currentDayTokens": current_tokens, "peakDailyTokens": peak_tokens,
            "peakDay": peak_day, "previousDayTokens": window["previousDayTokens"],
            "referenceSource": window["referenceSource"], "referenceDay": window["referenceDay"],
            "currentDayExhausted": window["currentDayExhausted"],
            "credentialIds": list(credential_ids),
            "credentialScope": scope_text,
            "rateLimitedDays": [{"day": d, "count": daily_rate_limit[d],
                                 "tokens": daily_totals.get(d, 0)} for d in rate_limit_days],
            "lastActivityAt": last_activity,
            "activitySource": " + ".join(sources + [scope_text]),
            "coverageLimit": "覆盖本机 opencode 会话日志与 cc-switch 镜像里的免费模型会话"
                             f"（{scope_text}）；参考分母不是官方精确额度",
        }
        if meta["errors"]:
            extras["sourceWarnings"] = meta["errors"]
        if exhaustion:
            extras["exhaustion"] = exhaustion
        return Result(
            ok=True, windows=windows, usages=usages, extras=extras,
            raw={"models": usages, "dailyTotals": daily_totals},
            fetched_at=start, latency_ms=now_ms() - start,
            quality={"level": "local_observation", "confidence": "medium",
                     "basis": f"opencode 会话日志 + cc-switch 近 {history_days} 天记录"
                              f"（{scope_text}）；{window['quotaSemantics']}"},
        )

    def fetch_report(self, instance, days=14):
        cutoff = quota_history_cutoff(days)
        records, meta = self._collect_records(instance, cutoff)
        if not meta["cc_ok"] and not meta["oc_ok"]:
            return None
        report = {}
        for record in records:
            day = quota_day_for_epoch(record["created_at"])
            bucket = report.setdefault(day, {})
            model = record["model"]
            bucket[model] = bucket.get(model, 0) + self._record_tokens(record)
        return report

    def probe(self, instance):
        start = now_ms()
        opts = instance.get("options", {}) or {}
        executable = find_opencode(opts.get("opencode_bin"))
        model = str(opts.get("free_model") or DEFAULT_FREE_MODEL)
        if not executable:
            return Result(error="找不到 opencode 可执行文件", status="blocked",
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none"})
        try:
            plan = _probe_credential_plan(instance, opencode_db_path(instance))
        except (OSError, sqlite3.Error, ValueError) as exc:
            return Result(error=f"探测凭证不可用: {exc}", status="blocked",
                          fetched_at=start, latency_ms=now_ms() - start,
                          quality={"level": "unavailable", "confidence": "none"})
        session_id = new_probe_session_id()
        switched_from = None
        try:
            if plan.get("needs_switch"):
                try:
                    switched = subprocess.run(
                        [executable, "auth", "switch", "opencode", plan["target"]],
                        cwd=str(pathlib.Path.home()), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30, check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    return Result(error=f"切换 OpenCode 凭证失败: {exc}", status="blocked",
                                  fetched_at=start, latency_ms=now_ms() - start,
                                  quality={"level": "unavailable", "confidence": "none"})
                if switched.returncode != 0:
                    detail = (switched.stderr or switched.stdout or "").strip()[:200]
                    return Result(
                        error=f"切换 OpenCode 凭证失败（exit {switched.returncode}）: {detail}",
                        status="blocked", fetched_at=start, latency_ms=now_ms() - start,
                        quality={"level": "unavailable", "confidence": "none"})
                switched_from = plan.get("switch_from")
            try:
                # --session 固定本次探测会话 ID，--archived 避免探测期间出现在会话列表
                completed = subprocess.run(
                    [executable, "--log-level", "none", "run", "--archived",
                     "--session", session_id, "-m", f"opencode/{model}", PROBE_PROMPT],
                    cwd=str(pathlib.Path.home()), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=120, check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return Result(error=f"OpenCode CLI 探测失败: {exc}", fetched_at=start,
                              latency_ms=now_ms() - start,
                              quality={"level": "real_inference_probe", "confidence": "none"})
            output = f"{completed.stdout}\n{completed.stderr}".lower()
            if completed.returncode == 0:
                status, http_status = "ok", 200
                estimate = {"status": "available", "remainingRatio": None, "confidence": "high"}
            elif is_exhaustion_message(output):
                status, http_status = "exhausted", 429
                estimate = {"status": "exhausted", "remainingRatio": 0.0, "confidence": "high",
                            "basis": ("真实 CLI 返回免费额度耗尽（Free usage limit reached / "
                                      "OpenCode Go active）；绝对额度与重置时间未知")}
            elif "rate limit" in output or "too many requests" in output:
                status, http_status = "rate_limited", 429
                estimate = {"status": "temporarily_rate_limited", "remainingRatio": None,
                            "confidence": "medium"}
            elif "unauthorized" in output or "401" in output:
                status, http_status = "auth_error", 401
                estimate = {"status": "unknown", "remainingRatio": None, "confidence": "none"}
            else:
                status, http_status = "error", None
                estimate = {"status": "unknown", "remainingRatio": None, "confidence": "none"}
            extras = {"reachability": [{"model": model, "reachable": completed.returncode == 0,
                                        "httpStatus": http_status, "remainingEstimate": estimate,
                                        "officialResetTime": None,
                                        "probeScope": "一次手动真实推理；不是官方余额"}]}
            probe_ids = resolve_credential_ids(instance, opencode_db_path(instance))
            if probe_ids:
                extras["credentialIds"] = probe_ids
            if plan.get("target"):
                extras["probeCredentialId"] = plan["target"]
            if status == "exhausted":
                daily = self._daily_totals(instance)
                today = quota_day_for()
                peak_tokens = max(daily.values(), default=0)
                source = "真实 CLI 探测返回 Free usage limit reached"
                if is_go_active_exhaustion(output):
                    source += "（OpenCode Go 已开通：免费模型需切换 Go 模型）"
                if plan.get("target"):
                    source += f"（OpenCode 凭证 {plan['target']}）"
                extras["exhaustion"] = {
                    "at": now_ms(), "day": today, "dayTokens": daily.get(today, 0),
                    "peakTokens": peak_tokens,
                    "peakDay": max(daily, key=lambda d: daily[d]) if daily else None,
                    "confirmed": True,
                    "source": source,
                }
            return Result(
                ok=status != "error", error=None if status != "error" else "CLI 返回无法识别的错误",
                status=status,
                extras=extras,
                raw={"model": model, "exitCode": completed.returncode, "httpStatus": http_status,
                     "probeCredentialId": plan.get("target")},
                fetched_at=start, latency_ms=now_ms() - start,
                quality={"level": "real_inference_probe", "confidence": estimate["confidence"],
                         "basis": "用户手动触发的一次最小 OpenCode CLI 推理"},
            )
        finally:
            if switched_from:
                try:
                    subprocess.run(
                        [executable, "auth", "switch", "opencode", switched_from],
                        cwd=str(pathlib.Path.home()), capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=30, check=False,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            try:
                discard_probe_session(
                    executable, session_id,
                    opencode_db=opencode_db_path(instance),
                    cc_db_path=self._path(instance),
                )
            except Exception:  # noqa: BLE001 - 清理探测会话失败不能影响探测结果
                pass
