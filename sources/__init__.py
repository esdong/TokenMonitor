"""来源适配器基类与公共工具。

统一数据模型（Result）：
    {
      "ok": bool,
      "error": str | None,          # 人类可读错误
      "fetchedAt": epoch_ms,
      "latencyMs": int,
      "windows": [                  # 额度窗口（plan 类）
        {"key": "five_hour", "label": "5小时", "used": 12.5, "limit": 50,
         "unit": "AFP", "percent": 25.0, "remaining": 37.5,
         "resetAt": epoch_ms|None, "subscribeAt": epoch_ms|None}
      ],
      "balances": [                 # 余额（API/钱包类）
        {"label": "余额", "amount": 100.0, "currency": "CNY",
         "detail": [{"label": "赠送", "amount": 5.0}]}
      ],
      "status": "ok",              # ok/partial/stale/blocked/error 等采集状态
      "quality": {},                # 数据级别、置信度与依据
      "usages": [],                 # 请求数、token 等观察用量（不是额度）
      "bills": [],                  # 官方账单（与余额、用量分域）
      "extras": {},                 # 套餐名/档位等附加信息
      "raw": {...},                 # 原始响应（诊断页展示）
    }
"""
import contextlib
import datetime as dt
import fnmatch
import json
import pathlib
import re
import sqlite3
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from tm.key_env import (credential_secret, instance_key_env, is_primary_key_env)

DEFAULT_TIMEOUT = 15
_SSL_CTX = ssl.create_default_context()
# cc-switch 本地库（只读）：各适配器用它把"最近一次真实调用"归因到具体来源
CCSWITCH_DB = pathlib.Path.home() / ".cc-switch" / "cc-switch.db"
# opencode（v2 存储）的会话库：assistant 消息带 providerID，可直接归因到供应商
OPENCODE_DB = pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"
# Codex 客户端：会话 rollout 记录每个 turn 的模型与时间，config.toml 指明当前上游
CODEX_CONFIG = pathlib.Path.home() / ".codex" / "config.toml"
CODEX_SESSIONS_DIR = pathlib.Path.home() / ".codex" / "sessions"
# Orca 编排器：agent_session_records.options.model 记录会话模型别名
# （如 deepseek/deepseek-flash），journal_provider_activity 记录 provider 最近活动时间。
ORCA_DB = (pathlib.Path.home() / "AppData" / "Roaming" / "Orca"
           / "agent-session-domain.db")


def now_ms() -> int:
    return int(time.time() * 1000)


def epoch_ms(value):
    if value in (None, ""):
        return None
    if isinstance(value, str) and not value.strip().replace(".", "", 1).isdigit():
        try:
            parsed = dt.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return int(parsed.timestamp() * 1000)
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return int(number if number > 1e12 else number * 1000)


def attach_activity(extras, at, source=None):
    """把"最近调用时间 + 归属来源"写进 extras（没有时间就什么都不写）。

    活动归因在 8 个适配器里是同一段样板，集中到这里，避免只写一半
    （有时间没来源，UI 就说不清这个时间是从哪来的）。返回同一个 extras，便于链式。
    """
    if not at:
        return extras
    extras["lastActivityAt"] = at
    if source:
        extras["activitySource"] = source
    return extras


def gateway_key_activity(source, instance=None, *, models=(), container=None):
    """该卡片 key_env 对应 LiteLLM 部署的最近一次调用（缺标签 fail-closed）。

    同一 source / 同一 api_base 可能挂了多把独立订阅 Key（规则 165）；网关部署在
    models.yaml 用 ``model_info.key_env`` 标注所用环境变量名。只统计本卡片
    ``options.key_env`` 对应的部署；没有标签时不回退全量查询，宁可暂时不归因，
    也不能把另一把 Key 的调用算到这张卡上。
    """
    from . import litellm_activity
    env = instance_key_env(instance, source=source)
    if not env:
        return None
    return litellm_activity.keyed_activity(source, env, models=models, container=container)


def _key_scoped_client_activity(secret, host_patterns, path_patterns=None):
    """按 Key 精确反查各客户端配置（不会混入另一把 Key 的 provider）。"""
    if not secret:
        return []
    return subscription_key_activity(
        secret, host_patterns=host_patterns, path_patterns=path_patterns)


def _client_activity_with_key(instance, host_patterns, path_patterns=None):
    """默认 Key 或没有精确 Key 时按 host 反查；第二把 Key 只认 Key 精确匹配。

    客户端配置往往同时配置了两把 Key，仅按 host 归因会把第二把 Key 的调用算到
    默认卡片上。实例带 api_key 时始终优先用 Key 值精确反查；没有 api_key 且
    是默认实例（例如 IAM 账号卡）才沿用 host 级归因做兼容兜底。
    """
    secret = credential_secret(instance)
    if secret:
        return _key_scoped_client_activity(secret, host_patterns, path_patterns)
    if not is_primary_key_env(instance):
        return []
    return client_activity_for_host(host_patterns, path_patterns=path_patterns)


KIMI_SESSIONS_DIR = pathlib.Path.home() / ".kimi-code" / "sessions"
WIRE_TAIL_BYTES = 400_000
# 「冒烟测试」判定（2026-12-04 用户指令）：agent 为验证某 provider 能否连通，
# 会用 `kimi -p "回复数字 N" -m <provider/model>` 跑一次性会话。这类调用是真实的
# 上游请求（计费），但不是人在用，不该把卡片的「上次调用」顶新。
# 判据必须是**会话级**而非单条：真实会话的最后一句也常只有几十 tokens，
# 只看 output 会误杀（实测 145 条真实调用 output<=64）。
# 组合条件：该会话全程没有工具活动 + 输出极短 → 冒烟；有工具活动的会话一律不判。
SMOKE_OUTPUT_MAX = 64
WIRE_TOOL_EVENTS = ("task.started", "task.terminated", "task.updated",
                    "interaction.request", "permission.record_approval_result",
                    "tools.update_store", "agent.turn.started")
_WIRE_CACHE = {}
_WIRE_CACHE_LOCK = threading.Lock()


def kimi_wire_records(*, contains=(), days=None, tail_bytes=WIRE_TAIL_BYTES):
    """读 Kimi Code 会话日志的 `usage.record`，返回带「是否冒烟」判定的记录。

    每条记录：{ts, output, model, smoke, tools, session}
    - smoke=True 表示这是一次连通性自检（会话无工具活动 + 输出 <= SMOKE_OUTPUT_MAX）；
    - tools 是该会话在读取范围内的工具事件数，供诊断与阈值调整时核对。

    只读文件尾部，按 (path, hints) + (mtime, size) 缓存。会话级判定需要同时看到
    工具事件和 usage，所以两者在同一次解析里收集。
    """
    hints = tuple(str(h) for h in (contains or ()) if str(h))
    try:
        files = sorted(KIMI_SESSIONS_DIR.glob("**/wire.jsonl"),
                       key=lambda p: p.stat().st_mtime, reverse=True)[:12]
    except OSError:
        return []
    cutoff = now_ms() - days * 86400_000 if days else None
    out = []
    for path in files:
        try:
            stat = path.stat()
        except OSError:
            continue
        key = (stat.st_mtime_ns, stat.st_size)
        name = (str(path), hints, tail_bytes)
        with _WIRE_CACHE_LOCK:
            hit = _WIRE_CACHE.get(name)
        if hit and hit["key"] == key:
            records, tools = hit["records"], hit["tools"]
        else:
            try:
                with path.open("rb") as fh:
                    fh.seek(max(0, stat.st_size - tail_bytes))
                    tail = fh.read().decode("utf-8", "replace")
            except OSError:
                continue
            records, tools = [], 0
            for line in tail.splitlines():
                if '"usage.record"' not in line:
                    # 工具事件只在非 usage 行里，代价很低地顺带统计
                    if any(f'"{event}"' in line for event in WIRE_TOOL_EVENTS):
                        tools += 1
                    continue
                if hints and not any(h in line for h in hints):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                ts = row.get("time")
                if not isinstance(ts, (int, float)):
                    continue
                usage = row.get("usage") or {}
                records.append({"ts": int(ts),
                                "output": usage.get("output"),
                                "model": str(row.get("model") or "")})
            with _WIRE_CACHE_LOCK:
                _WIRE_CACHE[name] = {"key": key, "records": records, "tools": tools}
        for record in records:
            output = record.get("output")
            smoke = (tools == 0 and isinstance(output, (int, float))
                     and output <= SMOKE_OUTPUT_MAX)
            if cutoff is not None and record["ts"] < cutoff:
                continue
            out.append({**record, "smoke": smoke, "tools": tools,
                        "session": path.parent.parent.name})
    return out


def kimi_wire_activity(*, contains=(), days=7):
    """Kimi Code 会话日志里最近一次真实调用的 epoch ms（读不到返回 None）。

    Kimi Code 直连上游、不经过 LiteLLM 网关，也常常不经 cc-switch 代理，
    所以"上次调用"只能从客户端自己写的 `~/.kimi-code/sessions/**/wire.jsonl` 取：
    每次模型调用写一条 `{"type":"usage.record","model":"kimi-code/...","time":<ms>}`。

    contains 用于按模型名子串筛选（如 `kimi-code/` 表示 Kimi Code 自身发出的调用，
    `cc-switch-volc-api/` 表示经 cc-switch 转到火山的调用），语义与
    `ccswitch_last_activity` 的 contains 一致。

    冒烟测试（agent 自检 `-p "回复数字 N"`）不计入「上次调用」：判定见
    `kimi_wire_records`；它们仍是真实付费调用，只是不代表人在用。
    """
    newest = 0
    for record in kimi_wire_records(contains=contains, days=days):
        if record["smoke"]:
            continue
        if record["ts"] > newest:
            newest = record["ts"]
    return newest or None


def ccswitch_last_activity(db_path=None, *, models=(), contains=(), provider_ids=()):
    """cc-switch 请求日志里最近一次真实调用的 epoch ms（只读，失败返回 None）。

    models      精确模型 ID（SQL IN）：只有"该来源独有"的模型才能这么归因；
    contains    模型名子串（SQL LIKE '%x%'）：只能按模型名片段归因时使用；
    provider_ids 精确 provider_id（SQL IN）：代理/会话日志里的来源标识，比模型名更硬。

    三套语义并列、按 OR 取"任一可归因证据"——调用方只传该来源独有的值。
    LIKE 会命中同名的其它厂商模型（glm-5.3 同时属于火山 Agent Plan 与 WorkBuddy），
    所以绝不能把 contains 当成 models 用。
    """
    model_ids = [str(m).strip() for m in (models or ()) if str(m).strip()]
    hints = [str(h).strip() for h in (contains or ()) if str(h).strip()]
    providers = [str(p).strip() for p in (provider_ids or ()) if str(p).strip()]
    if not model_ids and not hints and not providers:
        return None
    path = pathlib.Path(db_path or CCSWITCH_DB).expanduser()
    if not path.exists():
        return None
    clauses, params = [], []
    if model_ids:
        clauses.append("model IN (%s)" % ",".join("?" for _ in model_ids))
        params.extend(model_ids)
    if hints:
        clauses.append(" OR ".join(["model LIKE ?"] * len(hints)))
        params.extend("%" + h + "%" for h in hints)
    if providers:
        clauses.append("provider_id IN (%s)" % ",".join("?" for _ in providers))
        params.extend(providers)
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            row = connection.execute(
                "SELECT MAX(created_at) FROM proxy_request_logs WHERE "
                + " OR ".join(clauses), tuple(params)).fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return None
    return epoch_ms(row[0] if row else None)


def opencode_session_activity(db_path=None, *, provider_ids=(), models=(), contains=(),
                             days=None):
    """opencode 会话日志里最近一次真实 assistant 调用的 epoch ms（失败返回 None）。

    opencode v2 把每条 assistant 消息的 `model.providerID` / `model.id` 落进
    `session_message.data`，这是 agent 直连上游时唯一能精确归因到供应商的本地证据。
    cc-switch 的 `_opencode_session` 只是这份数据的同步副本，且 provider_id 是
    会话占位符（看不到上游），所以按来源判断时必须优先读这里。

    provider_ids 精确匹配 providerID；models 精确匹配模型 ID；contains 按模型 ID
    子串匹配（如 `-free` 区分免费池）。三者同时给出时按 AND 收窄。
    days 只限定回看窗口（None = 全量），超过窗口的记录返回 None。
    """
    path = pathlib.Path(db_path or OPENCODE_DB).expanduser()
    if not path.exists():
        return None
    providers = {str(p) for p in (provider_ids or ()) if str(p)}
    model_ids = {str(m) for m in (models or ()) if str(m)}
    hints = tuple(str(h) for h in (contains or ()) if str(h))
    if not providers and not model_ids and not hints:
        return None
    cutoff = now_ms() - days * 86400_000 if days else None
    clauses = ["type='assistant'", "data LIKE '%\"providerID\"%'"]
    params = []
    if cutoff:
        clauses.append("time_created >= ?")
        params.append(cutoff)
    if providers:
        clauses.append("(" + " OR ".join("data LIKE ?" for _ in providers) + ")")
        params.extend(f'%"{provider}"%' for provider in sorted(providers))
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT time_created, data FROM session_message WHERE "
                + " AND ".join(clauses) + " ORDER BY time_created DESC",
                tuple(params)).fetchall()
        finally:
            connection.close()
    except (sqlite3.Error, OSError):
        return None
    for created, data in rows:
        try:
            message = json.loads(data)
        except (TypeError, ValueError):
            continue
        model = message.get("model") or {}
        provider = str(model.get("providerID") or "")
        model_id = str(model.get("id") or "")
        if providers and provider not in providers:
            continue
        if model_ids and model_id not in model_ids:
            continue
        if hints and not any(hint in model_id for hint in hints):
            continue
        stamp = epoch_ms(created) or epoch_ms((message.get("time") or {}).get("created"))
        if stamp:
            return stamp
        continue
    return None


OPENCODE_CONFIG = pathlib.Path.home() / ".config" / "opencode" / "opencode.json"
PI_CONFIG = pathlib.Path.home() / ".pi" / "agent" / "models.json"
PI_SESSIONS_DIR = pathlib.Path.home() / ".pi" / "agent" / "sessions"
KIMI_CONFIG = pathlib.Path.home() / ".kimi-code" / "config.toml"
ZCODE_CONFIG = pathlib.Path.home() / ".zcode" / "v2" / "provider_config.json"
# ZCode 内置 provider 模板：rule 未显式写 api.baseUrl 时，真实端点由 templateId
# 对应的模板决定（实测 minimax → api.minimaxi.com/anthropic，
# minimax-m-plan-cn → api.minimax.cn/anthropic）。按 Key 归因时必须能解析模板默认值，
# 否则无法判断"这笔调用消耗的是套餐还是按量账户"。
ZCODE_BUILTIN_TEMPLATES = pathlib.Path(
    r"C:\Program Files\ZCode\resources\config\provider\zcode-builtin.json")

_PI_TAIL_BYTES = 800_000
_ZCODE_TEMPLATE_CACHE = {}
_ZCODE_TEMPLATE_LOCK = threading.Lock()


def url_host(value):
    """从 baseURL 里取小写 host；不是 URL 返回 None。"""
    text = str(value or "").strip()
    if "://" not in text:
        return None
    try:
        return (urllib.parse.urlparse(text).hostname or "").lower() or None
    except ValueError:
        return None


def host_matches(host, patterns):
    """host 是否命中任一通配模式（大小写不敏感，`*.x.com` 由 fnmatch 处理）。"""
    if not host:
        return False
    return any(fnmatch.fnmatchcase(host, str(pattern).lower())
               for pattern in (patterns or ()) if str(pattern))


def _path_matches(url, path_patterns):
    """URL 的 path 是否命中任一通配模式（空 = 不限制）。"""
    patterns = tuple(str(p) for p in (path_patterns or ()) if str(p))
    if not patterns:
        return True
    try:
        path = urllib.parse.urlparse(str(url or "")).path or "/"
    except ValueError:
        return False
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _url_matches(url, host_patterns, path_patterns=None):
    """URL 同时命中 host_patterns 与 path_patterns（用于区分共用同一 host 的来源）。"""
    if not host_matches(url_host(url), host_patterns):
        return False
    return _path_matches(url, path_patterns)


def _name_matches(name, name_patterns):
    """provider 名/id 是否命中模式（空 = 不限制，由调用方决定）。"""
    patterns = tuple(str(p) for p in (name_patterns or ()) if str(p))
    if not patterns:
        return False
    text = str(name or "")
    return any(fnmatch.fnmatchcase(text, pattern) for pattern in patterns)


def _config_mentions_models(node, models):
    """配置里是否声明了指定模型（用于同一 host/同一厂商的多张卡按模型区分）。

    SCNet 同一账号下 Token Plan（模型 `Auto`）与免费额度包（`SCNet-Max` 等）
    是两个独立数据域：只看 provider 名不可靠（cc-switch 的 UUID 行名是随机 id、
    ZCode 的规则名也各不相同），模型清单才由各客户端配置稳定携带。
    匹配：完整值、`Model[1m]` 写法、`provider/Model` 键写法。
    """
    wanted = {str(m).strip() for m in (models or ()) if str(m).strip()}
    if not wanted:
        return False
    for value in _config_model_tokens(node):
        text = value.strip()
        if text in wanted:
            return True
        for model in wanted:
            if text.startswith(model + "[") or text.endswith("/" + model):
                return True
    return False


def _config_model_tokens(node, depth=0):
    """配置里的模型标识：值 + dict 键（`provider/Model` 作为模型表键时只在键里）。"""
    if depth > 6:
        return
    if isinstance(node, str):
        yield node
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _config_model_tokens(value, depth + 1)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _config_model_tokens(value, depth + 1)


def _provider_selected(config, name, models=(), name_patterns=()):
    """多卡共用同一端点时，provider 归属按模型清单或 provider 名判定。

    没有提供任何过滤条件时全部命中（保持旧行为）。cc-switch 的代理镜像行可能
    只存 baseURL + apiKey（没有模型清单），因此名字模式必须作为并列判据，
    不能用模型缺失把真实 provider 过滤掉。
    """
    if not models and not name_patterns:
        return True
    return (_name_matches(name, name_patterns)
            or _config_mentions_models(config, models))


def zcode_provider_ids_for_host(host_patterns, config_path=None, path_patterns=None,
                                models=(), name_patterns=(), templates=None):
    """ZCode 配置里端点命中该 host/path 的 providerId 集合。

    ZCode 的 provider 多为"新建/模板"型，不一定出现在 cc-switch 的 `providers`
    表里（实测 `new-provider-2` 只在 proxy_request_logs 有记录），但调用日志的
    provider_id 就是这里的 providerId——必须读 ZCode 自己的配置才能反查。
    省略 `config.api.baseUrl` 时端点取 templateId 的模板默认值（必须解析，
    否则按 host 反查会漏掉模板 provider）。
    """
    data = _read_json(pathlib.Path(config_path or ZCODE_CONFIG))
    if not isinstance(data, dict):
        return set()
    rules = (((data.get("config") or {}).get("providerConfigRules") or {})
             .get("providerRules") or [])
    resolved_templates = (templates if templates is not None
                          else zcode_template_base_urls())
    ids = set()
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        provider_id = str(rule.get("providerId") or "").strip()
        if not provider_id:
            continue
        config = rule.get("config") or {}
        if not _provider_selected(config, provider_id, models, name_patterns):
            # providerName 里也常带"SCNet Token Plan"等可辨认信息
            if not _name_matches(rule.get("providerName"), name_patterns):
                continue
        for url in _zcode_rule_urls(rule, resolved_templates):
            if _url_matches(url, host_patterns, path_patterns):
                ids.add(provider_id)
                break
    return ids


def zcode_template_base_urls(path=None):
    """ZCode 内置模板的 {templateId: baseUrl}（按文件 mtime/size 缓存）。

    provider rule 的 `config.api.baseUrl` 可以省略，此时端点取 templateId 的默认值。
    判断"这个 provider 走的是套餐端点还是按量端点"必须解析到真实 URL
    （实测 `minimax` 模板 = api.minimaxi.com/anthropic 按量，
    `minimax-m-plan-cn` 模板 = api.minimax.cn/anthropic 套餐）。
    模板文件不存在时返回空字典——调用方按"端点未知"处理。
    """
    path = pathlib.Path(path or ZCODE_BUILTIN_TEMPLATES)
    try:
        stat = path.stat()
    except OSError:
        return {}
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _ZCODE_TEMPLATE_LOCK:
        cached = _ZCODE_TEMPLATE_CACHE.get(key)
    if cached is not None:
        return cached
    data = _read_json(path)
    mapping = {}
    if isinstance(data, dict):
        rules = (((data.get("config") or {}).get("providerConfigRules") or {})
                 .get("templateRules") or [])
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            template_id = str(rule.get("templateId") or "").strip()
            base = ((rule.get("config") or {}).get("api") or {}).get("baseUrl")
            if template_id and base:
                mapping[template_id] = str(base)
    with _ZCODE_TEMPLATE_LOCK:
        _ZCODE_TEMPLATE_CACHE.clear()
        _ZCODE_TEMPLATE_CACHE[key] = mapping
    return mapping


def _endpoint_in_hosts(node, host_patterns, path_patterns=None):
    """配置里声明的 URL 是否命中指定 host/path（为空表示不限制）。

    找不到任何 URL 时返回 False：不能证明端点属于套餐主机，就不计入套餐消耗。
    """
    if not host_patterns:
        return True
    return any(_url_matches(url, host_patterns, path_patterns)
               for url in _collect_urls(node))


def _zcode_rule_urls(rule, templates):
    """ZCode rule 的实际端点：显式 api.baseUrl 优先，否则回退 templateId 模板默认值。"""
    config = rule.get("config") or {}
    urls = list(_collect_urls(config))
    if urls:
        return urls
    template_id = str(rule.get("templateId") or "").strip()
    base = templates.get(template_id) if template_id else None
    return [base] if base else []


_URL_IN_TEXT = re.compile(r"https?://[^\s\"'<>\\]+", re.I)


def _collect_urls(node, depth=0):
    """递归收集配置里的 URL 字符串（各客户端字段名不统一，只认值里的 `://`）。

    字符串里可能嵌着整段 TOML（cc-switch 的 Codex provider 把 config.toml 全文
    存进 settings_config.config）：整串交给 urlparse 取不到 hostname，必须把
    其中每个 URL 单独抽出来，否则 Codex 的代理镜像行永远查不到端点。
    """
    if depth > 6:
        return
    if isinstance(node, str):
        if "://" not in node:
            return
        found = _URL_IN_TEXT.findall(node)
        if found:
            for url in found:
                yield url
        else:
            yield node
        return
    if isinstance(node, dict):
        for value in node.values():
            yield from _collect_urls(value, depth + 1)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _collect_urls(value, depth + 1)


def _collect_strings(node, depth=0):
    """递归收集配置里的所有字符串值（用于按 Key/Token 精确定位 provider）。"""
    if depth > 6:
        return
    if isinstance(node, str):
        yield node
        return
    if isinstance(node, dict):
        for value in node.values():
            yield from _collect_strings(value, depth + 1)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _collect_strings(value, depth + 1)


def _read_json(path):
    try:
        return json.loads(pathlib.Path(path).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ccswitch_provider_ids_for_host(host_patterns, db_path=None, path_patterns=None,
                                   models=(), name_patterns=()):
    """cc-switch `providers` 表里端点命中该 host/path 的 provider_id 集合。

    ZCode/opencode/pi 等客户端经 cc-switch 代理时，proxy_request_logs.provider_id
    就是这里的 id（例如 ZCode 的 `new-provider-2` 指向 NVIDIA NIM）。按配置里的
    baseURL 反查，比按模型名猜测更硬：`glm-5.3-flash` 同时存在于 NVIDIA 与火山。
    """
    if not host_patterns:
        return set()
    path = pathlib.Path(db_path or CCSWITCH_DB).expanduser()
    if not path.exists():
        return set()
    ids = set()
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    except (sqlite3.Error, OSError):
        return set()
    try:
        rows = connection.execute("SELECT id, settings_config FROM providers").fetchall()
    except sqlite3.Error:
        return set()
    finally:
        connection.close()
    for provider_id, raw in rows:
        try:
            config = json.loads(raw or "{}")
        except ValueError:
            continue
        if not _provider_selected(config, provider_id, models, name_patterns):
            continue
        for url in _collect_urls(config):
            if _url_matches(url, host_patterns, path_patterns):
                ids.add(str(provider_id))
                break
    return ids


def _client_provider_ids(path, key_path, host_patterns, path_patterns=None,
                         models=(), name_patterns=()):
    """opencode/pi 风格配置：`providers.<name>.options.baseURL` → provider 名集合。"""
    data = _read_json(path)
    if not isinstance(data, dict):
        return set()
    providers = data.get(key_path) or {}
    if not isinstance(providers, dict):
        return set()
    ids = set()
    for name, config in providers.items():
        if not _provider_selected(config, name, models, name_patterns):
            continue
        for url in _collect_urls(config):
            if _url_matches(url, host_patterns, path_patterns):
                ids.add(str(name))
                break
    return ids


def kimi_provider_prefixes_for_host(host_patterns, config_path=None, path_patterns=None,
                                    name_patterns=()):
    """Kimi Code `[providers.<name>] base_url` 命中该 host/path 时，返回 `name/` 前缀集合。

    Kimi Code 的会话日志用 `provider/model` 作为 model 字段（例如
    `cc-switch-deep-seek/deepseek-v4-pro`），前缀就是这里的 provider 名。
    """
    path = pathlib.Path(config_path or KIMI_CONFIG).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return set()
    prefixes = set()
    for match in re.finditer(r'^\s*\[providers\.(?:"([^"]+)"|([^\]]+))\]\s*$'
                             r'(.*?)(?=^\s*\[|\Z)', text, re.M | re.S):
        name = (match.group(1) or match.group(2) or "").strip()
        block = match.group(3)
        base = re.search(r'^\s*base_url\s*=\s*["\']([^"\']+)["\']', block, re.M)
        if not name or not base:
            continue
        if name_patterns and not _name_matches(name, name_patterns):
            continue
        if _url_matches(base.group(1), host_patterns, path_patterns):
            prefixes.add(name + "/")
    return prefixes


def pi_session_activity(provider_ids=(), *, days=30, sessions_dir=None,
                        tail_bytes=_PI_TAIL_BYTES):
    """pi 客户端会话日志里最近一次 assistant 调用的 epoch ms（读不到返回 None）。

    `~/.pi/agent/sessions/**/*.jsonl` 的每条 assistant 消息带
    `message.provider` / `message.model` / `message.timestamp`，是该客户端
    唯一能精确到供应商的调用证据（pi 的默认供应商常是 LiteLLM，会掩盖真实上游）。
    """
    wanted = {str(p) for p in (provider_ids or ()) if str(p)}
    if not wanted:
        return None
    root = pathlib.Path(sessions_dir or PI_SESSIONS_DIR).expanduser()
    cutoff = now_ms() - days * 86400_000
    cutoff_s = time.time() - days * 86400
    candidates = []
    try:
        for path in root.glob("**/*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff_s:
                candidates.append((mtime, path))
    except OSError:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    newest = 0
    for mtime, path in candidates:
        # 候选按 mtime 降序；消息时间不会晚于其所在文件 mtime。
        # 一旦某文件比已找到的调用更旧，后面的文件不可能刷新它，可以提前停止。
        if newest and mtime * 1000 <= newest:
            break
        try:
            stat = path.stat()
            with path.open("rb") as handle:
                handle.seek(max(0, stat.st_size - tail_bytes))
                tail = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in tail.splitlines():
            if '"role":"assistant"' not in line.replace(" ", ""):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            message = row.get("message") or {}
            if message.get("role") != "assistant":
                continue
            if str(message.get("provider") or "") not in wanted:
                continue
            stamp = epoch_ms(message.get("timestamp")) or epoch_ms(row.get("timestamp"))
            if stamp and stamp >= cutoff and stamp > newest:
                newest = stamp
    return newest or None


def orca_session_activity(provider_ids=(), *, days=30, db_path=None):
    """Orca 编排器里最近一次由指定 provider 承接的会话活动 epoch ms。

    Orca 的 `agent_session_records.options.model` 是 `provider/model` 形式的别名，
    `journal_provider_activity.last_activity_at` 只在真实 provider 活动时前进。
    这里只接受**前缀精确匹配**给定 provider 的会话：Orca 中常见的
    `litellm/plan/deepseek-v4.1-flash` 前缀是 `litellm`（真实上游由 LiteLLM
    SpendLogs 归因），不能因为模型名含 deepseek 就算到 DeepSeek 官方 API。
    """
    wanted = {str(p).strip().rstrip("/") for p in (provider_ids or ()) if str(p).strip()}
    if not wanted:
        return None
    path = pathlib.Path(db_path or ORCA_DB).expanduser()
    if not path.exists():
        return None
    cutoff = now_ms() - days * 86400_000
    connection = None
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
        activity = dict(connection.execute(
            "SELECT session_id, MAX(last_activity_at) FROM journal_provider_activity "
            "WHERE last_activity_at >= ? GROUP BY session_id", (cutoff,)).fetchall())
        if not activity:
            return None
        newest = 0
        for session_id, raw in connection.execute(
                "SELECT session_id, record_json FROM agent_session_records"):
            at = activity.get(session_id)
            if not at:
                continue
            try:
                record = json.loads(raw)
            except (TypeError, ValueError):
                continue
            model = str((record.get("options") or {}).get("model") or "").strip()
            prefix = model.split("/", 1)[0] if "/" in model else ""
            if prefix not in wanted:
                continue
            stamp = epoch_ms(at)
            if stamp and stamp >= cutoff and stamp > newest:
                newest = stamp
    except sqlite3.Error:
        return None
    finally:
        if connection is not None:
            connection.close()
    return newest or None


def client_provider_keys_for_secret(secret, *, opencode_config=None, pi_config=None,
                                    kimi_config=None, zcode_config=None,
                                    ccswitch_db=None, host_patterns=None,
                                    zcode_templates=None, path_patterns=None):
    """在各客户端配置里找"用了这把 Key/Token 的 provider 键"，返回 {客户端: 集合}。

    用途：同一把订阅 Key 会被多个客户端配置使用（实测 MiniMax `sk-cp-` 订阅 Key
    同时出现在 opencode / pi / Kimi Code / ZCode），而额度只有一份。要判断"这次
    消耗的是不是这份订阅"，必须按 Key 定位 provider 键，而不是按 host——同一供应商
    的按量账户是另一把 Key、另一张卡（规则 138/139）。

    只匹配完整值相等（去空白后），不做子串匹配，避免误把别的 Key 算进来。

    host_patterns 非空时再加一道端点校验：只有实际 baseURL 命中这些 host 的
    provider 才算数。原因：同一把订阅 Key 被误配到按量端点时，请求要么失败、
    要么走另一套计费，绝不能计进套餐消耗。ZCode 的端点可能来自 templateId 的
    模板默认值，解析不到时按"未知端点"处理（不计入）。
    """
    wanted = str(secret or "").strip()
    found = {}
    if not wanted:
        return found

    def scan_json(path, section, label):
        data = _read_json(path)
        if not isinstance(data, dict):
            return
        providers = data.get(section) or {}
        if not isinstance(providers, dict):
            return
        keys = set()
        for name, config in providers.items():
            if not any(value.strip() == wanted for value in _collect_strings(config)):
                continue
            if not _endpoint_in_hosts(config, host_patterns, path_patterns):
                continue
            keys.add(str(name))
        if keys:
            found[label] = keys

    scan_json(opencode_config or OPENCODE_CONFIG, "provider", "opencode")
    scan_json(pi_config or PI_CONFIG, "providers", "pi")

    zcode = _read_json(pathlib.Path(zcode_config or ZCODE_CONFIG))
    if isinstance(zcode, dict):
        rules = (((zcode.get("config") or {}).get("providerConfigRules") or {})
                 .get("providerRules") or [])
        templates = {}
        if host_patterns:
            templates = (zcode_templates if zcode_templates is not None
                         else zcode_template_base_urls())
        keys = set()
        for rule in rules:
            if not isinstance(rule, dict):
                continue
            config = rule.get("config") or {}
            if not any(value.strip() == wanted for value in _collect_strings(config)):
                continue
            if host_patterns and not any(
                    _url_matches(url, host_patterns, path_patterns)
                    for url in _zcode_rule_urls(rule, templates)):
                continue
            provider_id = str(rule.get("providerId") or "").strip()
            if provider_id:
                keys.add(provider_id)
        if keys:
            found["zcode"] = keys

    try:
        text = pathlib.Path(kimi_config or KIMI_CONFIG).expanduser().read_text(encoding="utf-8")
    except OSError:
        text = ""
    if text:
        keys = set()
        for match in re.finditer(r'^\s*\[providers\.(?:"([^"]+)"|([^\]]+))\]\s*$'
                                 r'(.*?)(?=^\s*\[|\Z)', text, re.M | re.S):
            name = (match.group(1) or match.group(2) or "").strip()
            block = match.group(3)
            if not name:
                continue
            values = re.findall(r'=\s*["\']([^"\']+)["\']', block)
            if not any(value.strip() == wanted for value in values):
                continue
            if host_patterns:
                base = re.search(r'^\s*base_url\s*=\s*["\']([^"\']+)["\']', block, re.M)
                if not base or not _url_matches(base.group(1), host_patterns, path_patterns):
                    continue
            keys.add(name)
        if keys:
            found["kimi"] = keys

    if ccswitch_db is not False:
        path = pathlib.Path(ccswitch_db or CCSWITCH_DB).expanduser()
        if path.exists():
            try:
                connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
                rows = connection.execute(
                    "SELECT id, settings_config FROM providers").fetchall()
                connection.close()
            except sqlite3.Error:
                rows = []
            keys = set()
            for provider_id, raw in rows:
                try:
                    config = json.loads(raw or "{}")
                except ValueError:
                    continue
                if not any(value.strip() == wanted for value in _collect_strings(config)):
                    continue
                if not _endpoint_in_hosts(config, host_patterns, path_patterns):
                    continue
                keys.add(str(provider_id))
            if keys:
                found["ccswitch"] = keys
    return found


def subscription_key_activity(secret, *, days=30, opencode_db=None, pi_sessions=None,
                              kimi_sessions=None, ccswitch_db=None,
                              host_patterns=None, zcode_templates=None,
                              path_patterns=None):
    """按订阅 Key 定位的各客户端最近调用时间，返回 [(epoch_ms, 来源说明)]。"""
    found = []
    mapping = client_provider_keys_for_secret(
        secret, ccswitch_db=ccswitch_db, host_patterns=host_patterns,
        zcode_templates=zcode_templates, path_patterns=path_patterns)
    if not mapping:
        return found

    def add(value, label):
        if value:
            found.append((int(value), label))

    if mapping.get("opencode"):
        add(opencode_session_activity(
            opencode_db, provider_ids=tuple(sorted(mapping["opencode"])), days=days),
            "opencode 会话日志（按订阅 Key 反查 providerID）")
    if mapping.get("pi"):
        add(pi_session_activity(tuple(sorted(mapping["pi"])), days=days,
                                sessions_dir=pi_sessions),
            "pi 客户端会话日志（按订阅 Key 反查 provider）")
    if mapping.get("kimi"):
        add(kimi_wire_activity(
            contains=tuple(sorted(name + "/" for name in mapping["kimi"])), days=days),
            "Kimi Code 会话日志 usage.record（按订阅 Key 反查 provider 前缀）")
    # cc-switch 代理日志里这些 provider 的调用（ZCode 经代理时 provider_id 就是配置里的 id）
    proxy_ids = set(mapping.get("ccswitch") or ()) | set(mapping.get("zcode") or ())
    if proxy_ids:
        add(ccswitch_last_activity(ccswitch_db, provider_ids=tuple(sorted(proxy_ids))),
            "cc-switch 请求日志（按订阅 Key 反查 provider_id）")
    return found


def client_activity_for_host(host_patterns, *, days=30, ccswitch_db=None,
                             opencode_config=None, opencode_db=None,
                             pi_config=None, pi_sessions=None,
                             kimi_config=None, kimi_sessions=None,
                             codex_config=None, codex_sessions=None,
                             zcode_config=None, orca_db=None,
                             path_patterns=None, models=(), name_patterns=()):
    """按各客户端**自己的配置**归因到该上游端点（host + 可选 path）的最近调用。

    规则 138：不同客户端的调用落在不同日志里，必须先读它的配置确认"这个 provider
    键指向哪个 host"，再去读它自己的日志；只按模型名匹配会把别家的同名模型算进来
    （`glm-5.3-flash` 同时属于 NVIDIA 与火山，`deepseek-v4-pro` 也同时存在于
    阿里云 / 火山 / DeepSeek 官方）。

    同一 host 承载多个来源时（火山 `/api/plan` vs `/api/v3`、SCNet 同一账号的
    Token Plan vs 免费额度包、MiniMax 套餐 vs 按量），必须再传 path_patterns
    或 models/name_patterns 做卡片边界，不能只按 host 合并（规则 154/157）。
    """
    if not host_patterns:
        return []
    found = []

    def add(value, label):
        if value:
            found.append((int(value), label))

    proxies = ccswitch_provider_ids_for_host(
        host_patterns, ccswitch_db, path_patterns=path_patterns,
        models=models, name_patterns=name_patterns)
    proxies |= zcode_provider_ids_for_host(
        host_patterns, zcode_config, path_patterns=path_patterns,
        models=models, name_patterns=name_patterns)
    if proxies:
        add(ccswitch_last_activity(ccswitch_db, provider_ids=tuple(sorted(proxies))),
            "cc-switch 请求日志（客户端经代理直连该上游）")

    opened = _client_provider_ids(opencode_config or OPENCODE_CONFIG, "provider",
                                  host_patterns, path_patterns=path_patterns,
                                  models=models, name_patterns=name_patterns)
    if opened:
        add(opencode_session_activity(opencode_db, provider_ids=tuple(sorted(opened)),
                                      days=days),
            "opencode 会话日志（providerID 精确匹配）")

    pids = _client_provider_ids(pi_config or PI_CONFIG, "providers", host_patterns,
                                path_patterns=path_patterns, models=models,
                                name_patterns=name_patterns)
    if pids:
        add(pi_session_activity(tuple(sorted(pids)), days=days, sessions_dir=pi_sessions),
            "pi 客户端会话日志（provider 精确匹配）")

    prefixes = kimi_provider_prefixes_for_host(host_patterns, kimi_config,
                                               path_patterns=path_patterns,
                                               name_patterns=name_patterns)
    if prefixes:
        add(kimi_wire_activity(contains=tuple(sorted(prefixes)), days=days),
            "Kimi Code 会话日志 usage.record（provider 前缀匹配）")

    orca_prefixes = set(proxies) | set(opened) | set(pids)
    orca_prefixes |= {str(prefix).rstrip("/") for prefix in prefixes}
    if orca_prefixes:
        add(orca_session_activity(tuple(sorted(orca_prefixes)), days=days,
                                  db_path=orca_db),
            "Orca 会话活动（模型前缀指向该上游）")

    add(codex_session_activity(host_patterns=tuple(host_patterns), config_path=codex_config,
                               sessions_dir=codex_sessions, days=days,
                               path_patterns=path_patterns),
        "Codex 会话 rollout（base_url + session_meta 双重校验）")
    return found


def _codex_provider(config_path=None):
    """读 Codex 当前 `model_provider` 及其 base_url，返回 (provider, base_url)。

    不用 tomllib：项目 ruff target 是 py310，需兼容 3.10 运行时。
    """
    path = pathlib.Path(config_path or CODEX_CONFIG).expanduser()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None, None
    provider = re.search(r'^\s*model_provider\s*=\s*["\']([^"\']+)["\']', text, re.M)
    if not provider:
        return None, None
    block = re.search(
        r'^\s*\[model_providers\.' + re.escape(provider.group(1)) + r'\]\s*$'
        r'(.*?)(?=^\s*\[|\Z)', text, re.M | re.S)
    if not block:
        return provider.group(1), None
    base = re.search(r'^\s*base_url\s*=\s*["\']([^"\']+)["\']', block.group(1), re.M)
    return provider.group(1), (base.group(1) if base else None)


def _codex_base_url(config_path=None):
    """Codex 当前 `model_provider` 对应的 base_url（结构未知时返回 None）。"""
    return _codex_provider(config_path)[1]


def _codex_session_provider(path):
    """rollout 首行 session_meta 里记录的 model_provider（缺失/不可读返回 None）。"""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = handle.readline()
    except OSError:
        return None
    try:
        row = json.loads(first)
    except ValueError:
        return None
    if row.get("type") != "session_meta":
        return None
    return (row.get("payload") or {}).get("model_provider")


def codex_session_activity(*, host_patterns=(), config_path=None, sessions_dir=None,
                           days=30, path_patterns=None):
    """Codex 直连上游时，最近一次会话活动的 epoch ms（无匹配/无记录返回 None）。

    Codex 的 base_url 由 `~/.codex/config.toml` 的 `model_provider` 决定；只有当前
    上游端点命中 host_patterns（及可选 path_patterns，如千问 Token Plan）时才归因，
    避免把切到别家供应商的 Codex 调用算到这张卡上。

    除了当前配置，还要核对每个 rollout 首行 `session_meta.payload.model_provider`
    与当前 provider 一致：用户切换过供应商后，旧会话不能算到新来源（反之亦然）。
    旧版客户端不写该字段时无法判定，按当前配置归因。
    """
    if not host_patterns:
        return None
    provider, base_url = _codex_provider(config_path)
    if not base_url or not _url_matches(base_url, host_patterns, path_patterns):
        return None
    host = (urllib.parse.urlparse(base_url).hostname or "").lower()
    if not host:
        return None
    root = pathlib.Path(sessions_dir or CODEX_SESSIONS_DIR).expanduser()
    cutoff_ms = now_ms() - days * 86400_000
    cutoff_s = time.time() - days * 86400
    candidates = []
    try:
        for path in root.glob("**/rollout-*.jsonl"):
            try:
                mtime = path.stat().st_mtime
            except OSError:
                continue
            if mtime >= cutoff_s:
                candidates.append((mtime, path))
    except OSError:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    for _, path in candidates[:20]:
        session_provider = _codex_session_provider(path)
        if session_provider and provider and session_provider != provider:
            continue
        try:
            stat = path.stat()
            with path.open("rb") as handle:
                handle.seek(max(0, stat.st_size - 256_000))
                tail = handle.read().decode("utf-8", "replace")
        except OSError:
            continue
        for line in reversed(tail.splitlines()):
            if '"timestamp"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            stamp = epoch_ms(row.get("timestamp"))
            if stamp:
                return stamp if stamp >= cutoff_ms else None
        stamp = int(stat.st_mtime * 1000)
        return stamp if stamp >= cutoff_ms else None
    return None


@contextlib.contextmanager
def http_response(method, url, *, headers=None, body=None, timeout=DEFAULT_TIMEOUT):
    """统一 HTTP 入口；流式响应与签名请求也可复用同一套 UA/SSL/超时设置。"""
    data = None
    hdrs = {"User-Agent": "TokenMonitor/1.0"}
    if headers:
        hdrs.update(headers)
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
        yield resp


def http_raw(method, url, *, headers=None, body=None, timeout=DEFAULT_TIMEOUT):
    """发起 HTTP 请求并返回文本（不要求 JSON）。失败抛 HTTPError/URLError。"""
    with http_response(method, url, headers=headers, body=body, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def http_json(method, url, *, headers=None, body=None, timeout=DEFAULT_TIMEOUT):
    """发起 HTTP 请求并解析 JSON 响应。失败抛 HTTPError/URLError/ValueError。"""
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    raw = http_raw(method, url, headers=hdrs, body=body, timeout=timeout)
    try:
        return json.loads(raw), raw
    except json.JSONDecodeError:
        raise ValueError(f"响应不是 JSON: {raw[:200]}")


def fmt_error(exc, limit=500, *, detail=None):
    """统一的错误整形；调用方已读取响应时可传入 detail，避免重复消费异常流。"""
    if isinstance(exc, urllib.error.HTTPError):
        if detail is None:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:limit]
            except Exception:  # noqa: BLE001
                pass
        return f"HTTP {exc.code}: {exc.reason} {detail}".strip()
    return f"请求失败: {exc}"


def num(value, default=None):
    """宽松地把各种数值表示转成 float（字符串/数字/None）。"""
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "")
    try:
        return float(s)
    except ValueError:
        return default


def first_present(mapping, keys, default=None):
    for k in keys:
        if k in mapping and mapping[k] not in (None, ""):
            return mapping[k]
    return default


def trunc_raw(raw, limit=4000):
    if not raw:
        return None
    return raw if len(raw) <= limit else raw[:limit] + " …(截断)"


class Result:
    """适配器统一返回结构。"""

    def __init__(self, ok=False, error=None, windows=None, balances=None,
                 extras=None, raw=None, raw_text=None, fetched_at=None, latency_ms=0,
                 status=None, quality=None, usages=None, bills=None):
        self.ok = ok
        self.error = error
        self.windows = windows or []
        self.balances = balances or []
        self.extras = extras or {}
        self.raw = raw if isinstance(raw, (dict, list)) else None
        self.raw_text = trunc_raw(raw_text)
        self.fetched_at = fetched_at or now_ms()
        self.latency_ms = latency_ms
        self.status = status or ("ok" if ok else "error")
        self.quality = quality or {}
        self.usages = usages or []
        self.bills = bills or []

    def to_dict(self):
        return {
            "ok": self.ok, "error": self.error, "fetchedAt": self.fetched_at,
            "latencyMs": self.latency_ms, "windows": self.windows,
            "balances": self.balances, "extras": self.extras,
            "raw": self.raw, "rawText": self.raw_text,
            "status": self.status, "quality": self.quality,
            "usages": self.usages, "bills": self.bills,
        }


def make_window(key, label, *, used, limit, unit, percent=None,
                remaining=None, reset_at=None, subscribe_at=None):
    used = num(used)
    limit = num(limit)
    remaining = num(remaining)
    if remaining is None and used is not None and limit is not None:
        remaining = limit - used
    if percent is None and used is not None and limit:
        percent = used / limit * 100.0
    percent = num(percent)
    return {
        "key": key, "label": label,
        "used": used, "limit": limit, "unit": unit,
        "percent": round(percent, 2) if percent is not None else None,
        "remaining": remaining,
        "resetAt": epoch_ms(reset_at), "subscribeAt": epoch_ms(subscribe_at),
    }


def make_percent_window(key, label, percent, *, reset_at=None, subscribe_at=None,
                        unit="%", clamp=True):
    """百分比口径的额度窗口（used 与 limit 同为百分数）。

    clamp=True 时剩余百分比不小于 0：官方偶尔给出超过 100% 的用量，
    不夹取就会出现"剩余 -5%"这种自相矛盾的展示。
    """
    value = num(percent)
    remaining = None
    if value is not None:
        remaining = 100.0 - value
        if clamp:
            remaining = max(0.0, remaining)
    return make_window(key, label, used=value, limit=100, unit=unit, percent=value,
                       remaining=remaining, reset_at=reset_at, subscribe_at=subscribe_at)


def percent_pool(windows):
    """消耗百分比口径的窗口池：已耗尽的套餐包不再参与。

    适配器在"无余量"的资源包窗口上标记 packageExhausted（目前是 SCNet
    的 Token Plan / 免费额度）。只要还有别的包有余量，历史包保留的 100%
    就不能继续把整卡"已用%"顶死（用户口径 2026-12-14：分母只算当前
    有余量的套餐包）。全部包都耗尽时退回全部窗口，让"已用 100%"仍然成立。

    前端 web/app.js 的 aggregateWindowStates 有同口径实现（卡片环图/条形图），
    改这个规则时两边必须一起改。
    """
    windows = list(windows or [])
    active = [window for window in windows if not window.get("packageExhausted")]
    return active or windows


def make_balance(label, amount, currency=None, detail=None):
    return {"label": label, "amount": num(amount), "currency": currency,
            "detail": detail or []}


class TtlCache:
    """进程内 TTL 缓存（线程安全）。

    ttl_ms 可以是毫秒数，也可以是 callable(结果) -> 毫秒数——用于"成功缓存久、
    失败缓存短"（失败结果也缓存，免得每轮都打一个已经坏掉的接口）。
    producer 返回 None 默认不缓存；cache_none=True 时把 None 也存下来。
    clock 可注入，测试用它控制时间。
    """

    def __init__(self, clock=None):
        self._lock = threading.Lock()
        self._entries = {}
        self._clock = clock or now_ms

    def _now(self):
        return self._clock()

    def get(self, key):
        """命中未过期的值；缺失或已过期返回 None。"""
        with self._lock:
            entry = self._entries.get(key)
        if not entry:
            return None
        if self._now() - entry["at"] < entry["ttl"]:
            return entry["value"]
        return None

    def set(self, key, value, ttl_ms):
        with self._lock:
            self._entries[key] = {"at": self._now(), "value": value, "ttl": ttl_ms}
        return value

    def get_or_set(self, key, ttl_ms, producer, *, cache_none=False):
        """命中就返回旧值；否则调用 producer 并按 TTL 存回。"""
        with self._lock:
            entry = self._entries.get(key)
            if entry and self._now() - entry["at"] < entry["ttl"]:
                return entry["value"]
        value = producer()
        ttl = ttl_ms(value) if callable(ttl_ms) else ttl_ms
        if value is not None or cache_none:
            with self._lock:
                self._entries[key] = {"at": self._now(), "value": value, "ttl": ttl}
        return value

    def clear(self):
        with self._lock:
            self._entries.clear()


class BaseAdapter:
    """所有来源适配器的接口：fetch(instance) -> Result。"""

    type_id = "base"

    def fetch(self, instance):
        raise NotImplementedError
