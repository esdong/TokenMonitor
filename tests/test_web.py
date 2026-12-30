"""HTTP 层测试：路由状态码、导出脱敏、静态缓存头（不启动真实轮询）。"""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from tm import config as cfgmod  # noqa: E402
from tm import web as webmod  # noqa: E402

SECRET = "sk-live-secret-123456"
BARK = "https://api.day.app/SECRETBARKKEY/"


class FakeStore:
    def query(self, *_args, **_kwargs):
        return []


class FakeMonitor:
    def __init__(self, config):
        self.config = config
        self.states = {}
        self.lock = threading.RLock()
        self.store = FakeStore()
        self.refreshed = []

    def build_status(self):
        return {"now": 1, "version": "test", "instances": [], "settings": {},
                "alerts": [], "alertEvents": []}

    def invalidate_status(self):
        self.invalidated = getattr(self, "invalidated", 0) + 1

    def window_series(self, iid, hours=3.0):
        self.series_query = (iid, hours)
        return []

    def request_refresh(self, instance_id=None):
        self.refreshed.append(instance_id)

    def poll_instance(self, inst, probe=False):
        raise AssertionError("路由测试不应触发真实探测")


class WebRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = {
            "theme": "dark", "ordering": "activity", "manual_order": [],
            "eink_reload_minutes": 10,
            "alerts": {"enabled": True, "warn_pct": 80, "crit_pct": 95,
                       "balance_below": 0, "bark_url": BARK, "webhook_url": ""},
            "instances": [{
                "id": "kimi-demo", "type": "kimi", "name": "Kimi",
                "group": "plan", "enabled": True, "interval": 120,
                "credentials": {"api_key": SECRET, "web_token": ""},
                "options": {},
            }],
        }
        cls.monitor = FakeMonitor(cls.config)
        webmod.Handler.monitor = cls.monitor
        webmod.Handler.config = cls.config
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), webmod.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def request(self, path, method="GET", body=None, headers=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, dict(resp.headers), resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read().decode("utf-8")

    # ---- 基础路由 -----------------------------------------------------
    def test_status_ok(self):
        status, _headers, body = self.request("/api/status")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["version"], "test")

    def test_unknown_route_404(self):
        status, _headers, _body = self.request("/api/nope")
        self.assertEqual(status, 404)

    def test_config_masks_credentials(self):
        status, _headers, body = self.request("/api/config")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertNotIn(SECRET, body)
        self.assertIn("****", payload["instances"][0]["credentials"]["api_key"])
        # 设置页仍可看到完整的推送 URL（仅供本机编辑，导出时才脱敏）
        self.assertEqual(payload["alerts"]["bark_url"], BARK)

    # ---- 导出脱敏 -----------------------------------------------------
    def test_export_masks_by_default(self):
        status, _headers, body = self.request("/api/config/export")
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET, body)
        self.assertNotIn("SECRETBARKKEY", body)
        self.assertIn("****", body)

    def test_export_secrets_requires_confirmation(self):
        status, _headers, _body = self.request("/api/config/export?secrets=1")
        self.assertEqual(status, 403)

    def test_export_secrets_with_header(self):
        status, _headers, body = self.request(
            "/api/config/export?secrets=1", headers={"X-TokenMonitor-Confirm": "1"})
        self.assertEqual(status, 200)
        self.assertIn(SECRET, body)

    # ---- 导入校验 -----------------------------------------------------
    def test_import_rejects_unknown_type(self):
        status, _headers, body = self.request(
            "/api/config/import", method="POST",
            body={"instances": [{"id": "x", "type": "not-a-source"}]})
        self.assertEqual(status, 400)
        self.assertIn("未知", json.loads(body)["error"])

    def test_import_rejects_bad_interval(self):
        status, _headers, _body = self.request(
            "/api/config/import", method="POST",
            body={"instances": [{"id": "x", "type": "deepseek", "interval": 1}]})
        self.assertEqual(status, 400)

    def test_import_rejects_missing_instances(self):
        status, _headers, _body = self.request(
            "/api/config/import", method="POST", body={"theme": "dark"})
        self.assertEqual(status, 400)

    # ---- 来源目录 / 设置页 ---------------------------------------------
    def test_meta_lists_aliyun_provider(self):
        status, _headers, body = self.request("/api/meta")
        self.assertEqual(status, 200)
        source = json.loads(body)["sourceDefs"]["aliyun_coding"]
        self.assertEqual(source["name"], "千问 AI 平台 Token Plan")
        self.assertEqual([f["name"] for f in source["fields"]],
                         ["plan_key", "access_key", "secret_key"])
        help_urls = [h.get("url", "") for h in source["help"]]
        self.assertTrue(any("qianwenai.com" in url for url in help_urls))

    def test_settings_always_render_add_source_control(self):
        # 已有实例时也必须能切换到其它 provider；历史问题是添加控件只在空列表显示。
        with open(os.path.join(BASE, "web", "app.js"), encoding="utf-8") as fh:
            app_js = fh.read()
        self.assertIn('class="settings-actions add-source"', app_js)
        self.assertIn('id="empty-type"', app_js)
        self.assertIn('id="add-empty"', app_js)
        self.assertNotIn('add-first ${instCards ? "hidden" : ""}', app_js)

    # ---- 静态缓存 -----------------------------------------------------
    def test_versioned_asset_is_immutable(self):
        status, headers, _body = self.request("/app.js?v=202601010000")
        self.assertEqual(status, 200)
        self.assertIn("immutable", headers.get("Cache-Control", ""))

    def test_index_is_no_store(self):
        status, headers, _body = self.request("/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")

    # ---- quota：只读可查，写入关闭 -------------------------------------------
    def test_quota_read_is_public(self):
        status, _headers, body = self.request("/api/quota")
        self.assertEqual(status, 200)
        self.assertIn("quota", json.loads(body))

    def test_quota_write_endpoint_is_closed(self):
        # 局域网内任何客户端都能 POST 一个 amount 伪造余额，既污染卡片展示，
        # 又参与余额告警判定（伪造大额压掉告警、伪造小额制造假 crit）。
        status, _headers, body = self.request("/api/quota", method="POST",
                                              body={"amount": 999999})
        self.assertEqual(status, 405)
        self.assertIn("下线", body)

    # ---- 静态资源：白名单 + 目录穿越 -----------------------------------------
    def test_static_prefix_only_serves_whitelisted_assets(self):
        status, _headers, _body = self.request("/static/manifest.json")
        self.assertEqual(status, 200)

    def test_static_prefix_cannot_escape_web_dir(self):
        status, _headers, _body = self.request("/static/../config.json")
        self.assertEqual(status, 404)

    def test_static_path_cannot_escape_web_dir(self):
        status, _headers, _body = self.request("/static/..%5cconfig.json")
        self.assertIn(status, (400, 404))

    # ---- 查询参数必须校验 ---------------------------------------------------
    def test_history_rejects_non_numeric_hours(self):
        status, _headers, _body = self.request("/api/history?instance=kimi-demo&hours=abc")
        self.assertEqual(status, 400)

    def test_history_clamps_hours(self):
        status, _headers, body = self.request("/api/history?instance=kimi-demo&hours=100000")
        self.assertEqual(status, 200)
        self.assertLessEqual(json.loads(body)["hours"], 168)

    def test_activity_rejects_non_numeric_limit(self):
        status, _headers, _body = self.request("/api/activity?limit=abc")
        self.assertEqual(status, 400)

    # ---- 配置变更必须让状态缓存失效 -------------------------------------------
    def test_config_update_invalidates_status_cache(self):
        before = getattr(self.monitor, "invalidated", 0)
        # 必须把配置文件重定向到临时目录：这个接口会真的写 config.json，
        # 直接跑会把用户的实例与密钥覆盖成测试夹具。
        try:
            with tempfile.TemporaryDirectory() as tmp:
                with mock.patch.object(cfgmod, "CONFIG_PATH",
                                       os.path.join(tmp, "config.json")):
                    status, _headers, _body = self.request(
                        "/api/config", method="POST", body={"theme": "light"})
            self.assertEqual(status, 200)
            self.assertGreater(getattr(self.monitor, "invalidated", 0), before)
        finally:
            self.config["theme"] = "dark"


if __name__ == "__main__":
    unittest.main()
