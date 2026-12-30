# -*- coding: utf-8 -*-
"""静默浏览器取值：每轮"开后台标签 + 页内 fetch + 用完即关"的行为约定（含火山 quota 抓取）。

2026-12-06/07 实测的硬约束（回归用例）：
- navigate 不带 tabId 会复用"会话当前标签"，所以必须开自己的后台标签并显式关掉；
- 不允许接管/导航用户已打开的页面；
- 不允许把用户的前台标签切走（激活 = 打扰）；
- 取数优先走页内 fetch 的控制台内部接口，DOM 只是回退；
- 每轮建+关（2026-12-07 用户指令）：不留常驻标签。
"""
import json
import os
import sys
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import tm.quota_scrape as qscrape            # noqa: E402
import tm.silent_browser as sb               # noqa: E402
from tm import direct_http                   # noqa: E402


class SessionTests(unittest.TestCase):
    def test_each_key_has_its_own_session(self):
        # 不同抓取器共用一个 session 会互相"接管"对方的标签
        self.assertNotEqual(sb.session_for("qianwen-plan"), sb.session_for("volc-quota"))
        self.assertTrue(sb.session_for("volc-quota").endswith("volc-quota"))


class OpenTabTests(unittest.TestCase):
    def test_open_tab_creates_a_background_tab(self):
        with mock.patch.object(sb, "command",
                               return_value={"tabId": 99}) as cmd, \
                mock.patch.object(sb, "eval_js", return_value=None):
            tab_id = sb.open_tab("volc-quota", "https://console.volcengine.com/finance/account-overview",
                                 title="[TokenMonitor] 火山余额")
        self.assertEqual(tab_id, 99)
        creates = [c for c in cmd.call_args_list
                   if c.args[1] == "navigate"]
        self.assertEqual(len(creates), 1)
        self.assertIsNone(creates[0].args[2].get("tabId"), "必须不带 tabId（新建）")
        self.assertIs(creates[0].args[2]["active"], False, "必须是后台标签")
        actions = [c.args[1] for c in cmd.call_args_list]
        self.assertIn("attach_tab", actions)
        self.assertNotIn("activate_tab", actions, "绝不激活（会把用户前台标签切走）")

    def test_open_tab_marks_the_title(self):
        with mock.patch.object(sb, "command", return_value={"tabId": 99}), \
                mock.patch.object(sb, "eval_js") as ev:
            sb.open_tab("qianwen-plan", "https://platform.qianwenai.com/home/x",
                        title="[TokenMonitor] 千问额度")
        code = ev.call_args.args[2]
        self.assertIn("[TokenMonitor] 千问额度", code)

    def test_close_tab_attaches_then_retries_after_refusal(self):
        calls = []

        def fake_command(key, action, args=None, timeout=None):
            calls.append(action)
            if action == "close_tab" and calls.count("close_tab") == 1:
                raise RuntimeError("WebBridge HTTP 502")
            return {}

        with mock.patch.object(sb, "command", side_effect=fake_command):
            self.assertTrue(sb.close_tab("volc-quota", 99))
        self.assertEqual(calls, ["close_tab", "attach_tab", "close_tab"])

    def test_close_tab_gives_up_when_attach_fails(self):
        def fake_command(key, action, args=None, timeout=None):
            raise RuntimeError("WebBridge HTTP 502")

        with mock.patch.object(sb, "command", side_effect=fake_command):
            self.assertFalse(sb.close_tab("volc-quota", 99))


class CloseLeakedTabsTests(unittest.TestCase):
    """navigate 超时会把标签留在浏览器里（拿不到 id 关不掉），每轮结束扫一遍。"""

    def test_only_new_inactive_tabs_are_closed(self):
        before = {11}
        after = [
            {"tabId": 11, "url": "https://console.volcengine.com/x", "active": False},
            {"tabId": 12, "url": "https://console.volcengine.com/x", "active": False},
            {"tabId": 13, "url": "https://console.volcengine.com/x", "active": True},
            {"tabId": 14, "url": "http://127.0.0.1:8788/", "active": False},
        ]
        with mock.patch.object(sb, "list_tabs", return_value=after), \
                mock.patch.object(sb, "eval_js", return_value=0), \
                mock.patch.object(sb, "command") as cmd:
            sb.close_leaked_tabs("volc-quota", before, since_ms=0,
                                 url_part="volcengine.com")
        closed = [c for c in cmd.call_args_list if c.args[1] == "close_tab"]
        self.assertEqual([c.args[2]["tabId"] for c in closed], [12])

    def test_user_tab_opened_before_scrape_is_kept(self):
        before = {21}
        after = [{"tabId": 21, "url": "https://platform.qianwenai.com/home/x",
                  "active": False}]
        with mock.patch.object(sb, "list_tabs", return_value=after), \
                mock.patch.object(sb, "command") as cmd:
            sb.close_leaked_tabs("qianwen-plan", before, since_ms=0,
                                 url_part="qianwenai.com")
        closed = [c for c in cmd.call_args_list if c.args[1] == "close_tab"]
        self.assertEqual(closed, [])

    def test_old_document_is_not_closed_even_if_new(self):
        # 文档创建时间早于本次取数 → 视为用户自己开的，不动
        after = [{"tabId": 31, "url": "https://platform.qianwenai.com/home/x",
                  "active": False}]
        with mock.patch.object(sb, "list_tabs", return_value=after), \
                mock.patch.object(sb, "eval_js", return_value=0), \
                mock.patch.object(sb, "command") as cmd:
            # since_ms 传一个"未来"的值：文档时间 < since_ms → 跳过
            sb.close_leaked_tabs("qianwen-plan", set(), since_ms=2 ** 40,
                                 url_part="qianwenai.com")
        closed = [c for c in cmd.call_args_list if c.args[1] == "close_tab"]
        self.assertEqual(closed, [])

    def test_no_snapshot_means_no_cleanup(self):
        # 取数前就没列成功：宁可不清理，也不能误关用户的页面
        with mock.patch.object(sb, "list_tabs") as tabs, \
                mock.patch.object(sb, "command") as cmd:
            sb.close_leaked_tabs("qianwen-plan", None)
        tabs.assert_not_called()
        cmd.assert_not_called()

    def test_list_tabs_failure_returns_none(self):
        with mock.patch.object(sb, "command", side_effect=RuntimeError("502")):
            self.assertIsNone(sb.list_tabs("volc-quota"))

    def test_after_list_failure_means_no_cleanup(self):
        with mock.patch.object(sb, "list_tabs", return_value=None), \
                mock.patch.object(sb, "command") as cmd:
            sb.close_leaked_tabs("volc-quota", {11}, since_ms=0,
                                 url_part="volcengine.com")
        cmd.assert_not_called()

    def test_unknown_origin_is_not_closed(self):
        # 读不到文档创建时间（eval 返回 None）→ 不能证明是我们开的，不动
        after = [{"tabId": 41, "url": "https://console.volcengine.com/x",
                  "active": False}]
        with mock.patch.object(sb, "list_tabs", return_value=after), \
                mock.patch.object(sb, "eval_js", return_value=None), \
                mock.patch.object(sb, "command") as cmd:
            sb.close_leaked_tabs("volc-quota", set(), since_ms=1,
                                 url_part="volcengine.com")
        closed = [c for c in cmd.call_args_list if c.args[1] == "close_tab"]
        self.assertEqual(closed, [])

    def test_close_session_tabs_closes_owned_except_active(self):
        owned = [
            {"tabId": 51, "url": "https://x", "active": False},
            {"tabId": 52, "url": "https://x", "active": True},
            {"tabId": "53", "url": "https://x", "active": False},
        ]
        with mock.patch.object(sb, "command", return_value={"tabs": owned}) as cmd:
            closed = sb.close_session_tabs("cookie-capture-volc-quota")
        self.assertEqual(closed, 2)
        ids = [c.args[2]["tabId"] for c in cmd.call_args_list
               if c.args[1] == "close_tab"]
        self.assertEqual(ids, [51, 53])

    def test_close_duplicate_tabs_keeps_one_per_url_and_skips_active(self):
        tabs = [
            {"tabId": 61, "url": "https://www.scnet.cn/ui/console/index.html#/llm/token-plan", "active": False},
            {"tabId": 62, "url": "https://www.scnet.cn/ui/console/index.html#/llm/token-plan", "active": False},
            {"tabId": 63, "url": "https://www.scnet.cn/ui/console/index.html#/llm/token-plan", "active": True},
            {"tabId": 64, "url": "https://www.scnet.cn/ui/console/index.html#/llm/free-credit", "active": False},
        ]
        with mock.patch.object(sb, "list_tabs", return_value=tabs), \
                mock.patch.object(sb, "command") as cmd:
            closed = sb.close_duplicate_tabs("cookie-capture-scnet-console-b",
                                             "scnet.cn")
        self.assertEqual(closed, 1)
        ids = [c.args[2]["tabId"] for c in cmd.call_args_list
               if c.args[1] == "close_tab"]
        self.assertEqual(ids, [62])

    def test_wait_ready_fails_fast_when_redirected_to_login(self):
        value = {"ready": True, "host": "signin.volcengine.com", "href": "https://signin.volcengine.com/x"}
        with mock.patch.object(sb, "eval_js", return_value=value) as ev, \
                mock.patch.object(sb.time, "sleep", return_value=None):
            self.assertFalse(sb.wait_ready("k", 1, "console.volcengine.com",
                                           attempts=12, interval=2))
        self.assertEqual(ev.call_count, 2)


class FetchTextTests(unittest.TestCase):
    def test_returns_status_and_body(self):
        with mock.patch.object(sb, "eval_js",
                               return_value=json.dumps({"status": 200, "text": '{"a":1}'})) as ev:
            status, text = sb.fetch_text("volc-quota", 77, "/api/x")
        self.assertEqual(status, 200)
        self.assertEqual(text, '{"a":1}')
        code = ev.call_args.args[2]
        self.assertIn("credentials: 'include'", code)
        self.assertIn("/api/x", code)


class QuotaScrapeTests(unittest.TestCase):
    """火山 quota：Cookie 直连；只有登录态失效才同步一次登录态。"""

    def _response(self, status=200, body="", url="https://console.volcengine.com/api/x"):
        return direct_http.Response(status, url, body, {})

    def test_direct_read_returns_balance(self):
        body = json.dumps({"Result": {"AvailableBalance": "17898.63"}})
        with mock.patch.object(qscrape.direct_http, "request",
                               return_value=self._response(body=body)) as request:
            amount, error, auth, _headers = qscrape._read_direct("a=1")
        self.assertEqual(amount, 17898.63)
        self.assertIsNone(error)
        self.assertFalse(auth)
        self.assertIn("GetQuotaAcctInfo", request.call_args.args[1])

    def test_direct_read_reports_console_error(self):
        body = json.dumps({"ResponseMetadata": {"Error": {
            "Code": "InvalidCSRFToken", "Message": "无效的 CSRF Token。"}}})
        with mock.patch.object(qscrape.direct_http, "request",
                               return_value=self._response(body=body)):
            amount, error, auth, _headers = qscrape._read_direct("a=1")
        self.assertIsNone(amount)
        self.assertIn("InvalidCSRFToken", error)
        self.assertTrue(auth, "CSRF/会话问题应触发一次登录态同步")

    def test_401_is_an_auth_problem(self):
        with mock.patch.object(qscrape.direct_http, "request",
                               return_value=self._response(status=401)):
            amount, error, auth, _headers = qscrape._read_direct("a=1")
        self.assertIsNone(amount)
        self.assertTrue(auth)
        self.assertIn("401", error)

    def test_scrape_uses_stored_cookie_without_opening_browser(self):
        entry = {"cookie": "a=1", "ua": "UA", "browser": "Edge"}
        with mock.patch.object(qscrape.browser_cookies, "get", return_value=entry), \
                mock.patch.object(qscrape.browser_cookies, "is_expired",
                                  return_value=False), \
                mock.patch.object(qscrape, "_read_direct",
                                  return_value=(1.0, None, False, {})), \
                mock.patch.object(qscrape, "save_quota") as save, \
                mock.patch.object(qscrape.silent_browser, "open_tab") as open_tab:
            self.assertEqual(qscrape._scrape(), 1.0)
        open_tab.assert_not_called()
        save.assert_called_once()

    def test_missing_cookie_captures_then_saves(self):
        captured = {"cookie": "b=2", "ua": "UA", "browser": "Edge"}
        with mock.patch.object(qscrape.browser_cookies, "get", return_value=None), \
                mock.patch.object(qscrape, "_capture", return_value=captured) as capture, \
                mock.patch.object(qscrape, "_read_direct",
                                  return_value=(2.0, None, False, {})), \
                mock.patch.object(qscrape.browser_cookies, "put") as put, \
                mock.patch.object(qscrape, "save_quota") as save:
            self.assertEqual(qscrape._scrape(), 2.0)
        capture.assert_called_once_with(force=False)
        put.assert_called_once()
        save.assert_called_once()

    def test_capture_failure_keeps_last_value(self):
        with mock.patch.object(qscrape.browser_cookies, "get", return_value=None), \
                mock.patch.object(qscrape, "_capture",
                                  side_effect=qscrape.browser_cookies.LoginRequiredError("未登录")), \
                mock.patch.object(qscrape, "_record_failure") as fail, \
                mock.patch.object(qscrape, "save_quota") as save:
            self.assertIsNone(qscrape._scrape())
        fail.assert_called_once()
        save.assert_not_called()

    def test_manual_refresh_forces_capture(self):
        with mock.patch.object(qscrape, "scrape_once") as once:
            class _Thread:
                def __init__(self, target=None, name=None, daemon=None):
                    self._target = target

                def start(self):
                    self._target()

            with mock.patch.object(qscrape.threading, "Thread", _Thread):
                self.assertTrue(qscrape.scrape_on_refresh("volc-api"))
        once.assert_called_once_with(force_capture=True)

    def test_cadence_follows_the_card_tier(self):
        monitor = mock.Mock()
        monitor.refresh_interval.return_value = 300
        scraper = qscrape.DailyQuotaScraper(monitor)
        self.assertEqual(scraper._max_age_ms(), 300_000)
        monitor.refresh_interval.return_value = 120
        self.assertEqual(scraper._max_age_ms(), 120_000)
        # 拿不到 monitor 时回退 15 分钟
        scraper = qscrape.DailyQuotaScraper(None)
        self.assertEqual(scraper._max_age_ms(), qscrape.FALLBACK_MAX_AGE_MS)


if __name__ == "__main__":
    unittest.main()
