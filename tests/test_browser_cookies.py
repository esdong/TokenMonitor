# -*- coding: utf-8 -*-
"""浏览器登录态：DPAPI 存储、采集标签生命周期、失败冷却。"""
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import tm.browser_cookies as bc  # noqa: E402


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "browser_cookies.json")
        self.patcher = mock.patch.object(bc, "STORE_PATH", self.path)
        self.patcher.start()
        bc._last_fail_ms.clear()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_roundtrip_and_no_plaintext_on_disk(self):
        bc.put("k", "sessionid=secret-value; uid=7", ua="UA", browser="Edge",
               expires_at=bc.now_ms() + 1000)
        entry = bc.get("k")
        self.assertEqual(entry["cookie"], "sessionid=secret-value; uid=7")
        self.assertEqual(entry["browser"], "Edge")
        self.assertEqual(entry["names"], ["sessionid", "uid"])
        with open(self.path, encoding="utf-8") as fh:
            raw = fh.read()
        self.assertNotIn("secret-value", raw, "Cookie 值必须加密落盘")
        status = bc.status()
        self.assertNotIn("cookie", status["k"])
        self.assertNotIn("secret", status["k"])

    def test_missing_and_expired_entries(self):
        self.assertIsNone(bc.get("nope"))
        bc.put("k", "a=1", expires_at=1)
        self.assertTrue(bc.is_expired(bc.get("k")))
        bc.put("k", "a=1", expires_at=bc.now_ms() + 3600_000)
        self.assertFalse(bc.is_expired(bc.get("k")))
        bc.put("k", "a=1")           # 平台没给到期时间：交给 401 兜底
        self.assertFalse(bc.is_expired(bc.get("k")))

    def test_remove(self):
        bc.put("k", "a=1")
        bc.remove("k")
        self.assertIsNone(bc.get("k"))


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "browser_cookies.json")
        self.patcher = mock.patch.object(bc, "STORE_PATH", self.path)
        self.patcher.start()
        bc._last_fail_ms.clear()
        self.cmd_result = {
            "network": None,
        }

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def _run(self, ready=True, force=False, validate=None):
        def fake_command(session, action, args=None, timeout=None):
            if action == "network":
                cmd = (args or {}).get("cmd")
                if cmd == "list":
                    return {"requests": [{"requestId": 11}]}
                if cmd == "detail":
                    return {"requestHeaders": {"cookie": "sid=abc; uid=1",
                                               "user-agent": "UA"}}
                return {}
            return {}

        with mock.patch.object(bc.silent_browser, "list_tabs", return_value=[]), \
                mock.patch.object(bc.silent_browser, "open_tab", return_value=77) as open_tab, \
                mock.patch.object(bc.silent_browser, "wait_ready", return_value=ready), \
                mock.patch.object(bc.silent_browser, "command", side_effect=fake_command) as cmd, \
                mock.patch.object(bc.silent_browser, "eval_js", return_value="Mozilla/5.0 Edg/143"), \
                mock.patch.object(bc.silent_browser, "close_tab") as close_tab, \
                mock.patch.object(bc.silent_browser, "close_leaked_tabs"), \
                mock.patch.object(bc.time, "sleep", return_value=None):
            result = bc.capture(
                "k", url="https://console.example/x", expect_host="console.example",
                trigger=lambda session, tab: None, filter_substr="GetQuota",
                title="[TokenMonitor] probe", url_part="example.com", force=force,
                validate=validate)
        return result, open_tab, cmd, close_tab

    def test_capture_opens_background_tab_and_closes_it(self):
        result, open_tab, cmd, close_tab = self._run()
        self.assertEqual(result["cookie"], "sid=abc; uid=1")
        self.assertEqual(result["browser"], "Edge")
        open_tab.assert_called_once()
        close_tab.assert_called_once_with("cookie-capture-k", 77)
        actions = [call.args[1] for call in cmd.call_args_list]
        self.assertNotIn("activate_tab", actions)
        self.assertIn("network", actions)

    def test_not_logged_in_records_failure_and_cools_down(self):
        with self.assertRaises(bc.LoginRequiredError):
            self._run(ready=False)
        with self.assertRaises(bc.CaptureCoolingDownError):
            self._run(ready=False)
        # 手动刷新可以跳过冷却
        result, *_ = self._run(ready=True, force=True)
        self.assertTrue(result["cookie"])

    def test_validate_result_is_returned(self):
        seen = {}

        def validate(cookie, ua):
            seen["cookie"] = cookie
            seen["ua"] = ua
            return {"stats": {"records": []}}

        result, *_ = self._run(validate=validate)
        self.assertEqual(seen, {"cookie": "sid=abc; uid=1",
                                "ua": "Mozilla/5.0 Edg/143"})
        self.assertEqual(result["validated"], {"stats": {"records": []}})

    def test_validate_rejection_marks_failure_and_cools_down(self):
        def reject(cookie, ua):
            raise bc.LoginRequiredError("当前浏览器登录的不是账号 A")

        with self.assertRaises(bc.LoginRequiredError) as ctx:
            self._run(validate=reject)
        self.assertIn("不是账号 A", str(ctx.exception))
        with self.assertRaises(bc.CaptureCoolingDownError):
            self._run(validate=reject)
        # 手动刷新（force）可以跳过冷却重新校验
        result, *_ = self._run(validate=lambda cookie, ua: {"ok": True}, force=True)
        self.assertEqual(result["validated"], {"ok": True})

    def test_before_snapshot_failure_passes_none_to_leak_cleanup(self):
        def fake_command(session, action, args=None, timeout=None):
            if action == "network":
                cmd = (args or {}).get("cmd")
                if cmd == "list":
                    return {"requests": [{"requestId": 11}]}
                if cmd == "detail":
                    return {"requestHeaders": {"cookie": "sid=abc"}}
                return {}
            return {}

        with mock.patch.object(bc.silent_browser, "list_tabs", return_value=None), \
                mock.patch.object(bc.silent_browser, "open_tab", return_value=77), \
                mock.patch.object(bc.silent_browser, "wait_ready", return_value=True), \
                mock.patch.object(bc.silent_browser, "command", side_effect=fake_command), \
                mock.patch.object(bc.silent_browser, "eval_js", return_value="Mozilla/5.0 Edg/143"), \
                mock.patch.object(bc.silent_browser, "close_tab"), \
                mock.patch.object(bc.silent_browser, "close_session_tabs", return_value=0), \
                mock.patch.object(bc.silent_browser, "close_duplicate_tabs", return_value=0), \
                mock.patch.object(bc.silent_browser, "close_leaked_tabs") as leak, \
                mock.patch.object(bc.time, "sleep", return_value=None):
            bc.capture("k", url="https://console.example/x", expect_host="console.example",
                       trigger=lambda session, tab: None, filter_substr="GetQuota",
                       title="[TokenMonitor] probe", url_part="example.com")
        args, _kwargs = leak.call_args
        self.assertIsNone(args[1], "取数前列不到标签时不能把空集合当快照去误关")

    def test_missing_cookie_header_is_login_required(self):
        def fake_command(session, action, args=None, timeout=None):
            if action == "network" and (args or {}).get("cmd") == "list":
                return {"requests": [{"requestId": 11}]}
            if action == "network" and (args or {}).get("cmd") == "detail":
                return {"requestHeaders": {"user-agent": "UA"}}
            return {}

        with mock.patch.object(bc.silent_browser, "list_tabs", return_value=[]), \
                mock.patch.object(bc.silent_browser, "open_tab", return_value=77), \
                mock.patch.object(bc.silent_browser, "wait_ready", return_value=True), \
                mock.patch.object(bc.silent_browser, "command", side_effect=fake_command), \
                mock.patch.object(bc.silent_browser, "close_tab"), \
                mock.patch.object(bc.silent_browser, "close_leaked_tabs"), \
                mock.patch.object(bc.time, "sleep", return_value=None):
            with self.assertRaises(bc.LoginRequiredError):
                bc.capture("k", url="https://x/y", expect_host="x",
                           trigger=lambda session, tab: None,
                           filter_substr="api", title="t")


class BrowserNameTests(unittest.TestCase):
    def test_edge_is_preferred_over_chrome(self):
        chrome = "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36"
        edge = chrome + " Edg/158.0.0.0"
        self.assertEqual(bc.browser_name(chrome), "Chrome")
        self.assertEqual(bc.browser_name(edge), "Edge")
        self.assertIsNone(bc.browser_name(""))


if __name__ == "__main__":
    unittest.main()
