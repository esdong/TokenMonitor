"""HTTP 层：路由、配置读写、测试/探测接口与静态文件。"""
import copy
import json
import os
import shutil
import urllib.parse
from http.server import BaseHTTPRequestHandler

from sources import now_ms
from tm import config as cfgmod
from tm.quota import load_quota
from tm.quota_feed import build_feed
from tm.quota_scrape import scrape_on_refresh
from tm.qianwen_scrape import scrape_on_refresh as qianwen_scrape_on_refresh
from tm.scnet_scrape import scrape_on_refresh as scnet_scrape_on_refresh
from tm.registry import ADAPTERS
from tm.report import build_report, export_csv

WEB_DIR = os.path.join(cfgmod.BASE_DIR, "web")
# 允许对外发布的静态资源白名单：/static/ 前缀也必须落在这里，否则前缀等于没有限制
STATIC_ROUTES = ("app.js", "app.legacy.js", "boot.js", "style.css", "manifest.json", "icon.svg")

_SENSITIVE_TEST_KEYS = {"rotatedRefreshToken", "refresh_token", "refreshToken",
                        "access_token", "accessToken"}


def meta_source_defs():
    """给前端的来源定义：把空默认值换成运行时可用的真实默认（DB 路径、模型列表等）。"""
    defs = copy.deepcopy(cfgmod.SOURCE_DEFS)
    probe_defaults = {
        "db_path": cfgmod._default_db_path(),
        "log_dir": cfgmod._default_log_dir(),
        "models": cfgmod._default_models(),
        "free_model": cfgmod._default_free_model(),
    }
    for definition in defs.values():
        for option in definition.get("options", []):
            if not option.get("default"):
                option["default"] = probe_defaults.get(option["name"], "")
    return defs


def _sanitize_test_result(value):
    if isinstance(value, dict):
        return {key: _sanitize_test_result(item) for key, item in value.items()
                if key not in _SENSITIVE_TEST_KEYS}
    if isinstance(value, list):
        return [_sanitize_test_result(item) for item in value]
    return value


def validate_import_config(body):
    """导入文件的结构校验：只允许已知来源类型与合法字段范围，坏数据不允许写盘。"""
    if not isinstance(body, dict):
        raise ValueError("导入内容必须是 JSON 对象")
    if "instances" not in body:
        raise ValueError("导入内容缺少 instances")
    instances = body["instances"]
    if not isinstance(instances, list):
        raise ValueError("instances 必须是数组")
    for index, inst in enumerate(instances):
        if not isinstance(inst, dict):
            raise ValueError(f"instances[{index}] 必须是对象")
        itype = inst.get("type")
        if itype not in cfgmod.SOURCE_DEFS:
            raise ValueError(f"instances[{index}].type 未知: {itype!r}")
        if not isinstance(inst.get("id", ""), str) or not str(inst.get("id") or "").strip():
            raise ValueError(f"instances[{index}].id 不能为空")
        if "enabled" in inst and not isinstance(inst["enabled"], bool):
            raise ValueError(f"instances[{index}].enabled 必须是布尔值")
        if "interval" in inst:
            interval = inst["interval"]
            if not isinstance(interval, (int, float)) or not 30 <= interval <= 3600:
                raise ValueError(f"instances[{index}].interval 需在 30–3600 秒之间")
        for key in ("credentials", "options", "name", "group"):
            if key in inst and not isinstance(inst[key], (dict if key in ("credentials", "options") else str)):
                raise ValueError(f"instances[{index}].{key} 类型不正确")
    for key, kinds in (("alerts", dict), ("manual_order", list), ("theme", str),
                       ("ordering", str), ("port", (int, float)), ("bind", str),
                       ("eink_reload_minutes", (int, float))):
        if key in body and not isinstance(body[key], kinds):
            raise ValueError(f"{key} 类型不正确")
    if body.get("theme") not in (None, "dark", "light", "eink"):
        raise ValueError("theme 只能是 dark/light/eink")
    if body.get("ordering") not in (None, "activity", "manual"):
        raise ValueError("ordering 只能是 activity/manual")


def apply_config_update(monitor, cfg, patch, *, backup=False):
    """合并前端提交的配置。密钥为 MASK 占位时保留旧值。"""
    if backup:
        try:
            shutil.copyfile(cfgmod.CONFIG_PATH, cfgmod.CONFIG_PATH + ".bak")
        except OSError:
            pass
    for key in ("theme", "ordering", "eink_reload_minutes", "bind", "port"):
        if key in patch:
            cfg[key] = patch[key]
    if "alerts" in patch:
        for key, value in patch["alerts"].items():
            if cfgmod.is_masked_secret(value):
                continue
            cfg["alerts"][key] = value
    if "manual_order" in patch:
        cfg["manual_order"] = patch["manual_order"]
    if "ordering" in patch and patch["ordering"] == "manual" and not cfg["manual_order"]:
        cfg["manual_order"] = [inst["id"] for inst in cfg["instances"]]
    if "instances" in patch:
        old_by_id = {inst["id"]: inst for inst in cfg["instances"]}
        new_instances = []
        for inst in patch["instances"]:
            itype = inst.get("type")
            if itype not in cfgmod.SOURCE_DEFS:
                raise ValueError(f"未知来源类型: {itype!r}")
            iid = inst.get("id") or f"{itype}-{now_ms()}"
            base = old_by_id.get(iid) or cfgmod.default_instance(iid, itype)
            for key in ("name", "group", "enabled", "interval", "options"):
                if key in inst:
                    base[key] = inst[key]
            for fk, fv in (inst.get("credentials") or {}).items():
                if cfgmod.is_masked_secret(fv):
                    continue
                base.setdefault("credentials", {})[fk] = str(fv).strip()
            new_instances.append(base)
        cfg["instances"] = new_instances
        if monitor is not None:
            monitor.sync_instances(new_instances)
    cfgmod.save_config(cfg)
    if monitor is not None:
        # 设置与告警阈值也进了 /api/status 缓存（settings、health），
        # 改完必须让缓存立刻失效，否则面板最长 20s 还在用旧阈值算健康度。
        monitor.invalidate_status()
    return cfg


def run_test(config, inst_type=None, instance_id=None, credentials=None, options=None):
    """执行一次适配器调用并返回 Result 字典（不落库）。"""
    inst = None
    if instance_id:
        base = next((i for i in config["instances"] if i["id"] == instance_id), None)
        if base:
            inst = copy.deepcopy(base)
            inst.setdefault("credentials", {})
            inst.setdefault("options", {})
    if inst is None and inst_type:
        inst = {"id": "test", "type": inst_type, "name": "test", "group": "paid",
                "enabled": True, "interval": 300,
                "credentials": dict(credentials or {}),
                "options": dict(options or {})}
        saved = next((i for i in config["instances"] if i.get("type") == inst_type), None)
        if saved:
            for key, value in saved.get("credentials", {}).items():
                inst["credentials"].setdefault(key, value)
            for key, value in saved.get("options", {}).items():
                inst["options"].setdefault(key, value)
    if inst is None:
        return {"ok": False, "error": "找不到要测试的实例"}
    for key, value in (credentials or {}).items():
        if str(value).strip():
            inst.setdefault("credentials", {})[key] = str(value).strip()
    for key, value in (options or {}).items():
        if value not in (None, ""):
            inst.setdefault("options", {})[key] = value
    adapter = ADAPTERS.get(inst["type"])
    if adapter is None:
        return {"ok": False, "error": f"未知类型 {inst['type']}"}
    result = adapter.fetch(inst)
    return _sanitize_test_result(result.to_dict())


class Handler(BaseHTTPRequestHandler):
    monitor = None  # type: ignore
    config = None  # type: ignore

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8",
              cache_control="no-store"):
        data = body if isinstance(body, bytes) else json.dumps(
            body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def _static(self, rel, cache_control="no-store"):
        path = os.path.normpath(os.path.join(WEB_DIR, rel))
        # startswith 会把 "../webevil/x.js" 误判成在 web 目录内（缺路径分隔符），
        # 必须用 commonpath 逐段比较。
        try:
            inside = os.path.commonpath([path, WEB_DIR]) == WEB_DIR
        except ValueError:      # 不同盘符
            inside = False
        if not inside or not os.path.isfile(path):
            self._send(404, {"error": "not found"})
            return
        ctype = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".json": "application/json",
                 ".svg": "image/svg+xml", ".png": "image/png"}.get(
            os.path.splitext(path)[1], "application/octet-stream")
        with open(path, "rb") as fh:
            self._send(200, fh.read(), ctype, cache_control=cache_control)

    # ---- 路由 ------------------------------------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        monitor = self.monitor
        try:
            if route in ("/", "/index.html"):
                self._static("index.html")
            elif route.startswith("/static/") or route.lstrip("/") in STATIC_ROUTES:
                # 带 ?v= 的静态资源可长期缓存（改文件必须 bump 版本号）；页面本身保持 no-store
                cache = ("public, max-age=31536000, immutable"
                         if query.get("v") else "no-store")
                rel = route[len("/static/"):] if route.startswith("/static/") else route.lstrip("/")
                if rel not in STATIC_ROUTES:
                    self._send(404, {"error": "not found"})
                    return
                self._static(rel, cache_control=cache)
            elif route == "/api/status":
                self._send(200, monitor.build_status())
            elif route == "/api/history":
                iid = (query.get("instance") or [""])[0]
                try:
                    hours = float((query.get("hours") or ["6"])[0])
                except (TypeError, ValueError):
                    self._send(400, {"error": "hours 必须是数字"})
                    return
                hours = min(max(hours, 1.0), 168.0)   # 快照只保留 7 天，超出无意义
                series = monitor.window_series(iid, hours=hours)
                points = []
                for ts, payload in series:
                    win = {w.get("key"): {"used": w.get("used"), "percent": w.get("percent"),
                                          "remaining": w.get("remaining")}
                           for w in payload.get("windows", [])}
                    bal = {b.get("label"): b.get("amount")
                           for b in payload.get("balances", [])}
                    points.append({"ts": ts, "windows": win, "balances": bal})
                self._send(200, {"instance": iid, "hours": hours, "points": points})
            elif route == "/api/report":
                days = int((query.get("days") or ["14"])[0])
                self._send(200, build_report(monitor.store, self.config, days))
            elif route == "/api/activity":
                try:
                    limit = int((query.get("limit") or ["100"])[0])
                except (TypeError, ValueError):
                    self._send(400, {"error": "limit 必须是整数"})
                    return
                limit = min(max(limit, 1), 500)
                rows = monitor.store.query(
                    "SELECT ts, instance_id, kind, detail FROM activity ORDER BY ts DESC LIMIT ?",
                    (limit,))
                names = {i["id"]: i["name"] for i in self.config["instances"]}
                self._send(200, {"events": [
                    {"ts": r["ts"], "instanceId": r["instance_id"],
                     "instanceName": names.get(r["instance_id"], r["instance_id"]),
                     "kind": r["kind"], "detail": r["detail"]} for r in rows]})
            elif route == "/api/quota":
                # 只读：quota 只能由控制台抓取写入（tm/quota_scrape.py）
                self._send(200, {"ok": True, "quota": load_quota()})
            elif route == "/api/quota-feed":
                # 只读：导出给 LiteLLM 网关消费的结构化配额快照。
                # 与 /api/status 同源（monitor.states），但只含额度窗口、不含凭据。
                self._send(200, build_feed(monitor, self.config))
            elif route == "/api/raw":
                iid = (query.get("instance") or [""])[0]
                with monitor.lock:
                    state = monitor.states.get(iid)
                self._send(200, {"instance": iid, "state": state})
            elif route == "/api/meta":
                self._send(200, {"sourceDefs": meta_source_defs(), "masked": cfgmod.MASK})
            elif route == "/api/config":
                self._send(200, self._masked_config())
            elif route == "/api/config/export":
                if query.get("secrets") == ["1"]:
                    if self.headers.get("X-TokenMonitor-Confirm") != "1":
                        self._send(403, {"error": "导出密钥需要显式确认"})
                        return
                    payload = self.config
                else:
                    payload = self._masked_config(mask_alerts=True)
                data = json.dumps(payload, ensure_ascii=False, indent=2)
                self._send(200, data.encode("utf-8"), "application/json; charset=utf-8")
            elif route == "/api/export/csv":
                csv_text = export_csv(monitor.store, self.config)
                self._send(200, csv_text.encode("utf-8-sig"), "text/csv; charset=utf-8")
            else:
                self._send(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": str(exc)})

    def do_POST(self):
        route = urllib.parse.urlparse(self.path).path
        monitor = self.monitor
        try:
            if route == "/api/quota":
                # 写入入口已下线：quota 只能由控制台抓取（tm/quota_scrape.py）写入。
                # 原先任何客户端都能 POST 一个 amount 伪造余额——它既进卡片展示，
                # 又参与余额告警判定（伪造大额可压掉告警，伪造小额可制造假 crit）。
                self._send(405, {"error": "quota 写入入口已下线，请用刷新按钮触发控制台抓取"})
                return
            elif route == "/api/refresh":
                body = self._json_body()
                monitor.request_refresh(body.get("instance"))
                # volc-api 的「可用余额」来自控制台抓取，刷新时要一并重抓（后台线程）
                scrape_on_refresh(body.get("instance"))
                # 千问平台 Token Plan 同理：刷新触发一次平台抓取（后台线程）
                qianwen_scrape_on_refresh(body.get("instance"), self.config)
                # SCNet 控制台抓取同理（tokenplan/list + 免费额度 statistics）
                scnet_scrape_on_refresh(body.get("instance"), self.config,
                                        monitor=monitor)
                self._send(200, {"ok": True})
            elif route == "/api/config":
                patch = self._json_body()
                apply_config_update(monitor, self.config, patch)
                self._send(200, {"ok": True})
            elif route == "/api/config/import":
                body = self._json_body()
                try:
                    validate_import_config(body)
                except ValueError as exc:
                    self._send(400, {"error": str(exc)})
                    return
                apply_config_update(monitor, self.config, body, backup=True)
                self._send(200, {"ok": True, "backup": "config.json.bak"})
            elif route.startswith("/api/probe/"):
                iid = urllib.parse.unquote(route.split("/api/probe/", 1)[1])
                inst = next((item for item in self.config["instances"]
                             if item["id"] == iid), None)
                if inst is None:
                    self._send(404, {"error": "找不到实例"})
                    return
                result = monitor.poll_instance(inst, probe=True)
                self._send(200, result.to_dict())
            elif route.startswith("/api/test/"):
                iid = urllib.parse.unquote(route.split("/api/test/", 1)[1])
                body = self._json_body()
                result = run_test(self.config, instance_id=iid,
                                  credentials=body.get("credentials"),
                                  options=body.get("options"))
                self._send(200, result)
            elif route == "/api/test":
                body = self._json_body()
                result = run_test(self.config, inst_type=body.get("type"),
                                  credentials=body.get("credentials"),
                                  options=body.get("options"))
                self._send(200, result)
            else:
                self._send(404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": str(exc)})

    def _masked_config(self, *, mask_alerts=False):
        """脱敏视图：凭证始终替换为 mask_secret() 占位；导出时连推送 URL 一起脱敏。"""
        cfg = copy.deepcopy(self.config)
        for inst in cfg.get("instances", []):
            for key, value in (inst.get("credentials") or {}).items():
                inst["credentials"][key] = cfgmod.mask_secret(value) if value else ""
        if mask_alerts:
            alerts = cfg.get("alerts") or {}
            for key in ("bark_url", "webhook_url"):
                if alerts.get(key):
                    alerts[key] = cfgmod.mask_secret(alerts[key])
        return cfg
