"""OpenCode 免费池参考分母：当日耗尽优先，历史锚点与昨日依次回退。"""
import datetime as dt
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources.opencode_local import (  # noqa: E402
    OpencodeLocalAdapter, build_observed_window, discard_probe_session,
    is_confirmed_exhaustion, is_exhaustion_message, quota_day_for)
from tm.scheduler import Monitor, display_view  # noqa: E402
from tm.store import Store  # noqa: E402

TODAY = "2026-11-27"
YESTERDAY = "2026-11-26"
NO_OPENCODE_DB = os.path.join(tempfile.mkdtemp(), "no-opencode.db")
DAILY = {"2026-11-25": 20_000_000, YESTERDAY: 31_433_279, TODAY: 23_628_899}
MANUAL = {
    "at": 1_795_754_407_428, "day": TODAY, "dayTokens": 21_895_857,
    "confirmed": True, "source": "真实 CLI 探测返回 Free usage limit reached",
}


class QuotaDayTests(unittest.TestCase):
    def test_observed_0834_boundary_not_natural_midnight(self):
        self.assertEqual(quota_day_for(dt.datetime.fromisoformat("2026-11-28T00:01:00")), TODAY)
        self.assertEqual(quota_day_for(dt.datetime.fromisoformat("2026-11-28T08:33:59")), TODAY)
        self.assertEqual(quota_day_for(dt.datetime.fromisoformat("2026-11-28T08:34:00")), "2026-11-28")


class ObservedWindowTests(unittest.TestCase):
    def build(self, exhaustion=None, daily=None, current=23_628_899):
        return build_observed_window(
            current, DAILY if daily is None else daily, history_days=7,
            exhaustion=exhaustion, today=TODAY)

    def test_current_day_manual_exhaustion_is_exactly_100_percent(self):
        window = self.build(MANUAL)
        self.assertEqual(window["used"], 23_628_899)
        self.assertEqual(window["limit"], 23_628_899)
        self.assertEqual(window["percent"], 100.0)
        self.assertEqual(window["referenceSource"], "current_day_exhausted")
        self.assertTrue(window["currentDayExhausted"])

    def test_current_day_automatic_confirmation_has_same_priority(self):
        automatic = {**MANUAL, "source": "cc-switch 错误信息确认 Free usage limit reached"}
        window = self.build(automatic, current=25_000_000)
        self.assertEqual(window["limit"], 25_000_000)
        self.assertEqual(window["percent"], 100.0)
        self.assertTrue(is_confirmed_exhaustion(automatic))

    def test_past_confirmed_exhaustion_has_priority_over_larger_yesterday(self):
        window = self.build({**MANUAL, "day": "2026-11-25", "dayTokens": 21_895_857})
        self.assertEqual(window["limit"], 21_895_857)
        self.assertEqual(window["percent"], 107.91)
        self.assertEqual(window["referenceSource"], "confirmed_exhaustion")
        self.assertFalse(window["currentDayExhausted"])

    def test_suspected_429_is_not_a_confirmed_capacity_anchor(self):
        suspected = {"day": TODAY, "dayTokens": 20_000_000,
                     "source": "cc-switch 记录到 429（疑似限流/耗尽）"}
        self.assertFalse(is_confirmed_exhaustion(suspected))
        window = self.build(suspected)
        self.assertEqual(window["referenceSource"], "previous_day")
        self.assertEqual(window["limit"], 31_433_279)

    def test_go_active_message_is_a_confirmed_exhaustion_marker(self):
        self.assertTrue(is_exhaustion_message(
            "OpenCode Go is active. Switch to an OpenCode Go model to keep going."))
        self.assertTrue(is_exhaustion_message("FreeLimitGoActiveError"))
        self.assertFalse(is_exhaustion_message("rate limit exceeded, retry later"))

    def test_previous_day_is_the_first_fallback(self):
        window = self.build()
        self.assertEqual(window["limit"], 31_433_279)
        self.assertEqual(window["previousDayTokens"], 31_433_279)
        self.assertEqual(window["percent"], 75.17)

    def test_missing_yesterday_uses_latest_earlier_nonzero_day_and_excludes_today(self):
        daily = {"2026-11-24": 18_000_000, "2026-11-25": 20_000_000,
                 YESTERDAY: 0, TODAY: 40_000_000, "2026-11-28": 99_000_000}
        window = self.build(daily=daily, current=40_000_000)
        self.assertEqual(window["limit"], 20_000_000)
        self.assertEqual(window["referenceDay"], "2026-11-25")
        self.assertEqual(window["referenceSource"], "recent_observed")
        self.assertEqual(window["percent"], 200.0)

    def test_no_reference_keeps_percentage_unknown_instead_of_self_referencing(self):
        window = self.build(daily={TODAY: 40}, current=40)
        self.assertIsNone(window["limit"])
        self.assertIsNone(window["percent"])
        self.assertEqual(window["referenceSource"], "none")
        display = display_view({"type": "opencode"}, {"windows": [window]}, {})
        self.assertEqual(display["coreValue"], "—")


class AdapterConfirmationTests(unittest.TestCase):
    def test_fetch_reads_explicit_daily_limit_error_from_cc_switch(self):
        path = os.path.join(tempfile.mkdtemp(), "cc-switch.db")
        connection = sqlite3.connect(path)
        connection.execute("""CREATE TABLE proxy_request_logs(
            data_source TEXT, model TEXT, created_at INTEGER, status_code INTEGER,
            error_message TEXT, input_tokens INTEGER, output_tokens INTEGER,
            cache_read_tokens INTEGER, cache_creation_tokens INTEGER, total_cost_usd TEXT)""")
        now = int(dt.datetime.now().timestamp())
        connection.execute(
            "INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("opencode_session", "deepseek-free", now, 429, "Free usage limit reached",
             10, 20, 30, 40, "0"))
        connection.commit()
        connection.close()
        result = OpencodeLocalAdapter().fetch(
            {"options": {"db_path": path, "opencode_db": NO_OPENCODE_DB}})
        record = result.extras["exhaustion"]
        self.assertTrue(record["confirmed"])
        self.assertEqual(record["dayTokens"], 100)
        self.assertEqual(result.windows[0]["used"], 100)
        self.assertEqual(result.windows[0]["limit"], 100)
        self.assertEqual(result.windows[0]["percent"], 100.0)
        self.assertTrue(result.windows[0]["currentDayExhausted"])
        self.assertIn("cc-switch", result.extras["activitySource"])

    def test_fetch_groups_early_morning_usage_into_the_0834_quota_day(self):
        path = os.path.join(tempfile.mkdtemp(), "cc-switch.db")
        connection = sqlite3.connect(path)
        connection.execute("""CREATE TABLE proxy_request_logs(
            data_source TEXT, model TEXT, created_at INTEGER, status_code INTEGER,
            error_message TEXT, input_tokens INTEGER, output_tokens INTEGER,
            cache_read_tokens INTEGER, cache_creation_tokens INTEGER, total_cost_usd TEXT)""")
        for timestamp, tokens in (("2026-11-27T23:00:00", 10), ("2026-11-28T00:30:00", 20),
                                  ("2026-11-28T08:33:00", 30), ("2026-11-28T08:34:00", 40)):
            created_at = int(dt.datetime.fromisoformat(timestamp).timestamp())
            connection.execute(
                "INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?,?,?,?)",
                ("opencode_session", "deepseek-free", created_at, 200, "",
                 tokens, 0, 0, 0, "0"))
        connection.commit()
        connection.close()
        for clock, expected_day, expected_tokens in (
                ("2026-11-28T08:33:30", TODAY, 60),
                ("2026-11-28T08:34:00", "2026-11-28", 40)):
            fixed_now = dt.datetime.fromisoformat(clock)
            with self.subTest(clock=clock), \
                    mock.patch("sources.opencode_local.dt.datetime") as datetime_mock:
                datetime_mock.now.return_value = fixed_now
                result = OpencodeLocalAdapter().fetch(
                    {"options": {"db_path": path, "opencode_db": NO_OPENCODE_DB}})
            self.assertEqual(result.extras["currentDay"], expected_day)
            self.assertEqual(result.extras["currentDayTokens"], expected_tokens)
            self.assertEqual(result.extras["dailyTotals"], {TODAY: 60, "2026-11-28": 40})
            self.assertEqual(result.extras["quotaDayResetLocal"], "08:34")
            self.assertTrue(result.extras["quotaDayResetEstimated"])

    def test_manual_cli_limit_response_creates_confirmed_record(self):
        adapter = OpencodeLocalAdapter()
        completed = mock.Mock(returncode=1, stdout="", stderr="Free usage limit reached")
        fixed_now = dt.datetime.fromisoformat(TODAY + "T12:00:00")
        with mock.patch("sources.opencode_local.find_opencode", return_value="opencode"), \
                mock.patch("sources.opencode_local.subprocess.run", return_value=completed), \
                mock.patch.object(adapter, "_daily_totals", return_value={TODAY: 123}), \
                mock.patch("sources.opencode_local.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            result = adapter.probe({"options": {"db_path": "unused", "opencode_db": NO_OPENCODE_DB}})
        self.assertEqual(result.status, "exhausted")
        self.assertTrue(result.extras["exhaustion"]["confirmed"])
        self.assertEqual(result.extras["exhaustion"]["dayTokens"], 123)

    def test_manual_cli_go_active_response_creates_confirmed_record(self):
        adapter = OpencodeLocalAdapter()
        completed = mock.Mock(
            returncode=1, stdout="",
            stderr="OpenCode Go is active. Switch to an OpenCode Go model to keep going.")
        fixed_now = dt.datetime.fromisoformat(TODAY + "T12:00:00")
        with mock.patch("sources.opencode_local.find_opencode", return_value="opencode"), \
                mock.patch("sources.opencode_local.subprocess.run", return_value=completed), \
                mock.patch.object(adapter, "_daily_totals", return_value={TODAY: 456}), \
                mock.patch("sources.opencode_local.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            result = adapter.probe({"options": {"db_path": "unused", "opencode_db": NO_OPENCODE_DB}})
        self.assertEqual(result.status, "exhausted")
        self.assertTrue(result.extras["exhaustion"]["confirmed"])
        self.assertEqual(result.extras["exhaustion"]["dayTokens"], 456)
        self.assertIn("OpenCode Go", result.extras["exhaustion"]["source"])


class SchedulerReferenceIntegrationTests(unittest.TestCase):
    def test_state_view_recomputes_window_and_core_value_after_merging_exhaustion(self):
        monitor = Monitor({"instances": [], "alerts": {}}, store=mock.Mock())
        state = {
            "ok": True, "status": "ok", "quality": {}, "fetchedAt": 1, "latencyMs": 1,
            "windows": [{"key": "observed_peak", "percent": 75.17}],
            "balances": [], "usages": [], "bills": [],
            "extras": {"currentDay": TODAY, "currentDayTokens": DAILY[TODAY],
                       "dailyTotals": DAILY, "historyDays": 7},
        }
        fixed_now = dt.datetime.fromisoformat(TODAY + "T23:59:00")
        with mock.patch.object(monitor, "_burn_map", return_value={}), \
                mock.patch.object(monitor, "_daily_spend_map", return_value={}), \
                mock.patch.object(monitor, "_heartbeat_summary", return_value={}), \
                mock.patch.object(monitor, "_burn_estimate", return_value=None), \
                mock.patch("tm.scheduler.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            view = monitor._state_view(
                "opencode-main", {"type": "opencode"}, state, None,
                {"opencode-main": MANUAL}, {})
        self.assertEqual(view["windows"][0]["percent"], 100.0)
        self.assertEqual(view["windows"][0]["limit"], DAILY[TODAY])
        self.assertEqual(view["extras"]["display"]["coreValue"], "已用 100%")

    def test_state_view_keeps_current_exhaustion_until_0834(self):
        monitor = Monitor({"instances": [], "alerts": {}}, store=mock.Mock())
        state = {
            "ok": True, "status": "ok", "quality": {}, "fetchedAt": 1, "latencyMs": 1,
            "windows": [{"key": "observed_peak", "percent": 100.0}],
            "balances": [], "usages": [], "bills": [],
            "extras": {"currentDay": TODAY, "currentDayTokens": DAILY[TODAY],
                       "dailyTotals": DAILY, "historyDays": 7},
        }
        for clock in ("2026-11-28T00:01:00", "2026-11-28T08:33:59"):
            fixed_now = dt.datetime.fromisoformat(clock)
            with self.subTest(clock=clock), \
                    mock.patch.object(monitor, "_burn_map", return_value={}), \
                    mock.patch.object(monitor, "_daily_spend_map", return_value={}), \
                    mock.patch.object(monitor, "_heartbeat_summary", return_value={}), \
                    mock.patch.object(monitor, "_burn_estimate", return_value=None), \
                    mock.patch("tm.scheduler.dt.datetime") as datetime_mock:
                datetime_mock.now.return_value = fixed_now
                view = monitor._state_view(
                    "opencode-main", {"type": "opencode"}, state, None,
                    {"opencode-main": MANUAL}, {})
            window = view["windows"][0]
            self.assertEqual(window["used"], DAILY[TODAY])
            self.assertEqual(window["limit"], DAILY[TODAY])
            self.assertEqual(window["percent"], 100.0)
            self.assertTrue(window["currentDayExhausted"])
            self.assertEqual(view["extras"]["currentDay"], TODAY)

    def test_state_view_rolls_yesterdays_exhaustion_into_a_historical_reference(self):
        monitor = Monitor({"instances": [], "alerts": {}}, store=mock.Mock())
        state = {
            "ok": True, "status": "ok", "quality": {}, "fetchedAt": 1, "latencyMs": 1,
            "windows": [{"key": "observed_peak", "percent": 100.0}],
            "balances": [], "usages": [], "bills": [],
            "extras": {"currentDay": TODAY, "currentDayTokens": DAILY[TODAY],
                       "dailyTotals": DAILY, "historyDays": 7},
        }
        fixed_now = dt.datetime.fromisoformat("2026-11-28T08:34:00")
        with mock.patch.object(monitor, "_burn_map", return_value={}), \
                mock.patch.object(monitor, "_daily_spend_map", return_value={}), \
                mock.patch.object(monitor, "_heartbeat_summary", return_value={}), \
                mock.patch.object(monitor, "_burn_estimate", return_value=None), \
                mock.patch("tm.scheduler.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            view = monitor._state_view(
                "opencode-main", {"type": "opencode"}, state, None,
                {"opencode-main": MANUAL}, {})
        window = view["windows"][0]
        self.assertEqual(window["used"], 0)
        self.assertEqual(window["limit"], MANUAL["dayTokens"])
        self.assertEqual(window["percent"], 0.0)
        self.assertEqual(window["referenceSource"], "confirmed_exhaustion")
        self.assertFalse(window["currentDayExhausted"])
        self.assertEqual(view["extras"]["currentDay"], "2026-11-28")
        self.assertEqual(view["extras"]["currentDayTokens"], 0)

    def test_suspected_429_cannot_replace_persisted_confirmation(self):
        store = Store(os.path.join(tempfile.mkdtemp(), "monitor.db"))
        monitor = Monitor({"instances": [], "alerts": {}}, store=store)
        monitor._record_exhaustion("opencode-main", {"extras": {"exhaustion": MANUAL}})
        suspected = {**MANUAL, "at": MANUAL["at"] + 1000, "dayTokens": 99,
                     "source": "cc-switch 记录到 429（疑似限流/耗尽）", "confirmed": False}
        monitor._record_exhaustion("opencode-main", {"extras": {"exhaustion": suspected}})
        rows = store.query("SELECT day_tokens, source FROM exhaustions WHERE instance_id=?",
                           ("opencode-main",))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["day_tokens"], 21_895_857)
        self.assertIn("Free usage limit reached", rows[0]["source"])


class OpenCodeSourceMergeTests(unittest.TestCase):
    """opencode 自己的会话库优先补新，cc-switch 镜像保留历史且按消息去重。"""
    CC_SCHEMA = """CREATE TABLE proxy_request_logs(
        request_id TEXT, data_source TEXT, model TEXT, created_at INTEGER, status_code INTEGER,
        error_message TEXT, input_tokens INTEGER, output_tokens INTEGER,
        cache_read_tokens INTEGER, cache_creation_tokens INTEGER, total_cost_usd TEXT)"""
    OC_SCHEMA = """CREATE TABLE session_message(
        id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)"""

    def _cc_db(self, rows):
        path = os.path.join(tempfile.mkdtemp(), "cc-switch.db")
        connection = sqlite3.connect(path)
        connection.execute(self.CC_SCHEMA)
        for row in rows:
            connection.execute(
                "INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?,?,?,?,?)", row)
        connection.commit()
        connection.close()
        return path

    def _oc_db(self, rows):
        path = os.path.join(tempfile.mkdtemp(), "opencode.db")
        connection = sqlite3.connect(path)
        connection.execute(self.OC_SCHEMA)
        for message_id, created_ms, data in rows:
            connection.execute(
                "INSERT INTO session_message VALUES(?,?,?,?,?)",
                (message_id, "ses_test", "assistant", created_ms, json.dumps(data)))
        connection.commit()
        connection.close()
        return path

    @staticmethod
    def _ts(text):
        return int(dt.datetime.fromisoformat(text).timestamp())

    @staticmethod
    def _message(model, provider, input_tokens=0, output=0, reasoning=0,
                 cache_read=0, cache_write=0, error=None, finish="stop"):
        data = {
            "model": {"id": model, "providerID": provider},
            "tokens": {"input": input_tokens, "output": output, "reasoning": reasoning,
                       "cache": {"read": cache_read, "write": cache_write}},
            "finish": "error" if error else finish,
            "cost": 0,
        }
        if error:
            data["error"] = error
        return data

    def _fetch_at(self, clock, instance):
        fixed_now = dt.datetime.fromisoformat(clock)
        with mock.patch("sources.opencode_local.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            return OpencodeLocalAdapter().fetch(instance)

    def test_merges_unsynced_opencode_messages_without_double_counting(self):
        both = self._ts("2026-11-28T09:00:00")
        old = self._ts("2026-11-28T09:05:00")
        new = self._ts("2026-11-28T11:00:00")
        cc_path = self._cc_db([
            ("opencode_session:sesA:msg_both", "opencode_session", "deepseek-v4.1-flash-free",
             both, 200, "", 10, 20, 30, 40, "0"),
            ("opencode_session:sesA:msg_old", "opencode_session", "deepseek-v4.1-flash-free",
             old, 200, "", 1, 2, 3, 4, "0"),
        ])
        oc_path = self._oc_db([
            ("msg_both", both * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 10, 20, 0, 30, 40)),
            ("msg_new", new * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 100, 50, 25, 200, 5)),
            ("msg_other_provider", new * 1000, self._message(
                "deepseek-v4.1-flash-free", "other", 999, 0, 0, 0, 0)),
            ("msg_paid", new * 1000, self._message("glm-5.3", "opencode", 999, 0, 0, 0, 0)),
        ])
        instance = {"options": {"db_path": cc_path, "opencode_db": oc_path}}
        result = self._fetch_at("2026-11-28T12:00:00", instance)
        self.assertTrue(result.ok)
        self.assertEqual(result.extras["dailyTotals"], {"2026-11-28": 490})
        self.assertEqual(result.extras["currentDayTokens"], 490)
        self.assertEqual(result.windows[0]["used"], 490)
        usage = result.usages[0]
        self.assertEqual(usage["requests"], 3)
        self.assertEqual(usage["inputTokens"], 111)
        self.assertEqual(usage["outputTokens"], 97)   # output + reasoning
        self.assertEqual(usage["cacheReadTokens"], 233)
        self.assertEqual(usage["cacheCreationTokens"], 49)
        self.assertEqual(usage["lastObservedAt"], new * 1000)
        self.assertEqual(result.extras["lastActivityAt"], new * 1000)
        self.assertIn("opencode 会话日志", result.extras["activitySource"])
        self.assertIn("cc-switch", result.extras["activitySource"])
        report = OpencodeLocalAdapter().fetch_report(instance, days=365)
        self.assertEqual(report, {"2026-11-28": {"deepseek-v4.1-flash-free": 490}})

    def test_opencode_session_log_confirms_current_day_exhaustion(self):
        ok_at = self._ts("2026-11-28T09:00:00")
        limit_at = self._ts("2026-11-28T10:00:00")
        cc_path = self._cc_db([])
        oc_path = self._oc_db([
            ("msg_ok", ok_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 100, 100, 50, 200, 50)),
            ("msg_limit", limit_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", error={
                    "type": "provider.free-limit", "status": 429,
                    "message": "Free usage limit reached. Free models work in OpenCode"})),
        ])
        result = self._fetch_at(
            "2026-11-28T12:00:00",
            {"options": {"db_path": cc_path, "opencode_db": oc_path}})
        exhaustion = result.extras["exhaustion"]
        self.assertTrue(exhaustion["confirmed"])
        self.assertEqual(exhaustion["day"], "2026-11-28")
        self.assertIn("opencode", exhaustion["source"])
        self.assertEqual(result.windows[0]["percent"], 100.0)
        self.assertTrue(result.windows[0]["currentDayExhausted"])

    def test_opencode_go_active_error_confirms_current_day_exhaustion(self):
        """Go 订阅开通后，免费池 429 顶层文案不再包含 Free usage limit reached。"""
        ok_at = self._ts("2026-11-28T14:00:00")
        limit_at = self._ts("2026-11-28T15:00:00")
        cc_path = self._cc_db([])
        oc_path = self._oc_db([
            ("msg_ok", ok_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 100, 100, 50, 200, 50)),
            ("msg_go_active", limit_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", error={
                    "type": "provider.go-active", "status": 429,
                    "message": "OpenCode Go is active. Switch to an OpenCode Go model to keep going."})),
        ])
        result = self._fetch_at(
            "2026-11-28T16:00:00",
            {"options": {"db_path": cc_path, "opencode_db": oc_path}})
        exhaustion = result.extras["exhaustion"]
        self.assertTrue(exhaustion["confirmed"])
        self.assertEqual(exhaustion["day"], "2026-11-28")
        self.assertIn("OpenCode Go", exhaustion["source"])
        self.assertIn("Free usage limit reached", exhaustion["source"])
        self.assertEqual(result.windows[0]["percent"], 100.0)
        self.assertTrue(result.windows[0]["currentDayExhausted"])

    def test_nested_error_body_is_scanned_for_free_limit_marker(self):
        """顶层 message 变化时，response.body 里的原始耗尽文案仍必须被识别。"""
        ok_at = self._ts("2026-11-28T14:00:00")
        limit_at = self._ts("2026-11-28T15:00:00")
        body = json.dumps({"error": {
            "type": "FreeLimitGoActiveError",
            "message": "Free usage limit reached. This workspace has OpenCode Go."}})
        cc_path = self._cc_db([])
        oc_path = self._oc_db([
            ("msg_ok", ok_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 50, 50)),
            ("msg_nested", limit_at * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", error={
                    "type": "provider.error", "status": 429,
                    "message": "Provider request failed",
                    "response": {"body": body}})),
        ])
        result = self._fetch_at(
            "2026-11-28T16:00:00",
            {"options": {"db_path": cc_path, "opencode_db": oc_path}})
        self.assertTrue(result.extras["exhaustion"]["confirmed"])
        self.assertEqual(result.windows[0]["percent"], 100.0)
        self.assertTrue(result.windows[0]["currentDayExhausted"])

    def test_opencode_messages_use_0834_quota_day_boundary(self):
        late = self._ts("2026-11-28T00:30:00")
        before_reset = self._ts("2026-11-28T08:33:00")
        after_reset = self._ts("2026-11-28T08:34:00")
        cc_path = self._cc_db([])
        oc_path = self._oc_db([
            ("msg_late", late * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 10, 0, 0, 0, 0)),
            ("msg_before", before_reset * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 20, 0, 0, 0, 0)),
            ("msg_after", after_reset * 1000, self._message(
                "deepseek-v4.1-flash-free", "opencode", 40, 0, 0, 0, 0)),
        ])
        result = self._fetch_at(
            "2026-11-28T12:00:00",
            {"options": {"db_path": cc_path, "opencode_db": oc_path}})
        self.assertEqual(result.extras["dailyTotals"], {"2026-11-27": 30, "2026-11-28": 40})
        self.assertEqual(result.extras["currentDay"], "2026-11-28")
        self.assertEqual(result.extras["currentDayTokens"], 40)


class OpenCodeCredentialScopeTests(unittest.TestCase):
    """两把 OpenCode Go Key（两个账号）按 credentialID 拆卡，历史/未映射只归主卡。"""
    GO1 = "cred_go1_key"
    GO2 = "cred_go2_oauth"
    CC_SCHEMA = """CREATE TABLE proxy_request_logs(
        request_id TEXT, session_id TEXT, data_source TEXT, model TEXT, created_at INTEGER,
        status_code INTEGER, error_message TEXT, input_tokens INTEGER, output_tokens INTEGER,
        cache_read_tokens INTEGER, cache_creation_tokens INTEGER, total_cost_usd TEXT)"""
    OC_SCHEMA = """CREATE TABLE session_message(
        id TEXT PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)"""

    def _cc_db(self, rows):
        path = os.path.join(tempfile.mkdtemp(), "cc-switch.db")
        connection = sqlite3.connect(path)
        connection.execute(self.CC_SCHEMA)
        connection.executemany(
            "INSERT INTO proxy_request_logs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        connection.commit()
        connection.close()
        return path

    def _oc_db(self, rows, *, with_credentials=False):
        path = os.path.join(tempfile.mkdtemp(), "opencode.db")
        connection = sqlite3.connect(path)
        connection.execute(self.OC_SCHEMA)
        if with_credentials:
            connection.execute("CREATE TABLE credential(id TEXT PRIMARY KEY, "
                               "integration_id TEXT, active INTEGER)")
        for message_id, session_id, mtype, created_ms, data in rows:
            connection.execute(
                "INSERT INTO session_message VALUES(?,?,?,?,?)",
                (message_id, session_id, mtype, created_ms, json.dumps(data)))
        connection.commit()
        connection.close()
        return path

    @staticmethod
    def _ts(text):
        return int(dt.datetime.fromisoformat(text).timestamp())

    @staticmethod
    def _message(model="deepseek-v4.1-flash-free", credential_id=None, input_tokens=0,
                 output=0, reasoning=0, cache_read=0, cache_write=0, finish="stop"):
        data = {
            "model": {"id": model, "providerID": "opencode"},
            "tokens": {"input": input_tokens, "output": output, "reasoning": reasoning,
                       "cache": {"read": cache_read, "write": cache_write}},
            "finish": finish, "cost": 0,
        }
        if credential_id:
            data["credentialID"] = credential_id
        return data

    def _fixture(self):
        at = self._ts("2026-11-28T09:00:00")
        cc_path = self._cc_db([
            # 与 opencode 重复的消息：按消息 ID 归 GO1，不能重复计数
            ("opencode_session:ses_go1:msg_go1", "ses_go1", "opencode_session",
             "deepseek-v4.1-flash-free", at, 200, "", 20, 0, 0, 0, "0"),
            # compaction 不是 assistant：消息 ID 仍带 credentialID，归 GO2
            ("opencode_session:ses_mixed:msg_compaction", "ses_mixed", "opencode_session",
             "deepseek-v4.1-flash-free", at, 200, "", 40, 0, 0, 0, "0"),
            # 消息缺失但会话唯一属于 GO1：按会话兜底
            ("opencode_session:ses_go1:msg_missing", "ses_go1", "opencode_session",
             "deepseek-v4.1-flash-free", at, 200, "", 5, 0, 0, 0, "0"),
            # 完全无法归属：只归主卡
            ("opencode_session::msg_unknown", "", "opencode_session",
             "deepseek-v4.1-flash-free", at, 200, "", 7, 0, 0, 0, "0"),
        ])
        oc_path = self._oc_db([
            ("msg_legacy", "", "assistant", at * 1000,
             self._message(input_tokens=10)),
            ("msg_go1", "ses_go1", "assistant", at * 1000,
             self._message(credential_id=self.GO1, input_tokens=20)),
            ("msg_go2", "ses_go2", "assistant", at * 1000,
             self._message(credential_id=self.GO2, input_tokens=30)),
            ("msg_compaction", "ses_mixed", "compaction", at * 1000, {
                "credentialID": self.GO2,
                "model": {"id": "deepseek-v4.1-flash-free", "providerID": "opencode"}}),
            ("msg_anchor", "ses_go1", "compaction", at * 1000, {
                "credentialID": self.GO1,
                "model": {"id": "deepseek-v4.1-flash-free", "providerID": "opencode"}}),
        ])
        return cc_path, oc_path

    def _instance(self, oc_path, cc_path, credential_ids, key_env="OPENCODE_GO_API_KEY"):
        return {"id": "oc-test", "type": "opencode", "options": {
            "db_path": cc_path, "opencode_db": oc_path,
            "key_env": key_env, "credential_ids": credential_ids}}

    def _fetch(self, instance):
        fixed_now = dt.datetime.fromisoformat("2026-11-28T12:00:00")
        with mock.patch("sources.opencode_local.dt.datetime") as datetime_mock:
            datetime_mock.now.return_value = fixed_now
            return OpencodeLocalAdapter().fetch(instance)

    def test_primary_card_keeps_legacy_and_unmapped_but_excludes_second_credential(self):
        cc_path, oc_path = self._fixture()
        result = self._fetch(self._instance(
            oc_path, cc_path, "cred_go1_key,cred_go1_oauth"))
        self.assertEqual(result.extras["dailyTotals"], {"2026-11-28": 42})
        self.assertEqual(result.extras["credentialIds"], ["cred_go1_key", "cred_go1_oauth"])
        self.assertIn("无凭证/未映射历史", result.extras["credentialScope"])
        self.assertEqual(result.usages[0]["requests"], 4)
        report = OpencodeLocalAdapter().fetch_report(
            self._instance(oc_path, cc_path, "cred_go1_key,cred_go1_oauth"), days=365)
        self.assertEqual(report, {"2026-11-28": {"deepseek-v4.1-flash-free": 42}})

    def test_second_card_only_counts_its_own_credential_including_compaction_mirror(self):
        cc_path, oc_path = self._fixture()
        result = self._fetch(self._instance(
            oc_path, cc_path, self.GO2, key_env="OPENCODE_GO_API_KEY_2"))
        self.assertEqual(result.extras["dailyTotals"], {"2026-11-28": 70})
        self.assertEqual(result.usages[0]["requests"], 2)
        self.assertEqual(result.extras["credentialIds"], [self.GO2])
        self.assertNotIn("无凭证", result.extras["credentialScope"])
        report = OpencodeLocalAdapter().fetch_report(
            self._instance(oc_path, cc_path, self.GO2,
                           key_env="OPENCODE_GO_API_KEY_2"), days=365)
        self.assertEqual(report, {"2026-11-28": {"deepseek-v4.1-flash-free": 70}})

    def test_second_card_without_credential_ids_is_fail_closed(self):
        cc_path, oc_path = self._fixture()
        result = self._fetch(self._instance(
            oc_path, cc_path, "", key_env="OPENCODE_GO_API_KEY_2"))
        self.assertEqual(result.extras["dailyTotals"], {})
        self.assertEqual(result.extras["currentDayTokens"], 0)
        self.assertEqual(result.extras["credentialIds"], [])
        self.assertFalse(result.windows[0]["percent"])

    def test_primary_without_binding_keeps_legacy_single_card_behavior(self):
        cc_path, oc_path = self._fixture()
        result = self._fetch(self._instance(oc_path, cc_path, ""))
        # 全部记录（含第二把 Key）都归主卡：兼容旧配置，未拆分前不会丢数据
        self.assertEqual(result.extras["dailyTotals"], {"2026-11-28": 112})

    @staticmethod
    def _oauth_value(account_id, email):
        return json.dumps({
            "type": "oauth",
            "metadata": {"accountID": account_id, "email": email},
        })

    def _credential_db(self, cred_rows, messages):
        path = os.path.join(tempfile.mkdtemp(), "opencode.db")
        connection = sqlite3.connect(path)
        connection.execute(self.OC_SCHEMA)
        connection.execute(
            "CREATE TABLE credential(id TEXT PRIMARY KEY, integration_id TEXT, "
            "active INTEGER, value TEXT)")
        connection.executemany(
            "INSERT INTO credential VALUES(?, 'opencode', ?, ?)", cred_rows)
        for message_id, session_id, mtype, created_ms, data in messages:
            connection.execute(
                "INSERT INTO session_message VALUES(?,?,?,?,?)",
                (message_id, session_id, mtype, created_ms, json.dumps(data)))
        connection.commit()
        connection.close()
        cc_path = self._cc_db([])
        return cc_path, path

    def test_rotated_oauth_credential_same_account_is_auto_included(self):
        """同一 OAuth 账号重登后生成新 credential ID，不能因为配置仍是旧 ID 就漏算当日。"""
        at = self._ts("2026-11-28T10:00:00") * 1000
        old_personal, new_personal = "cred_old_personal", "cred_new_personal"
        old_other, new_other = "cred_old_other", "cred_new_other"
        api_key = "cred_api_key"
        cred_rows = [
            (old_personal, 0, self._oauth_value("acct-personal", "a@example.com")),
            (new_personal, 1, self._oauth_value("acct-personal", "a@example.com")),
            (old_other, 0, self._oauth_value("acct-other", "b@example.com")),
            (new_other, 0, self._oauth_value("acct-other", "b@example.com")),
            (api_key, 0, json.dumps({"type": "key"})),
        ]
        messages = [
            ("m_old_personal", "s1", "assistant", at,
             self._message(credential_id=old_personal, input_tokens=10)),
            ("m_new_personal", "s2", "assistant", at,
             self._message(credential_id=new_personal, input_tokens=20)),
            ("m_old_other", "s3", "assistant", at,
             self._message(credential_id=old_other, input_tokens=40)),
            ("m_new_other", "s4", "assistant", at,
             self._message(credential_id=new_other, input_tokens=80)),
            ("m_legacy", "s5", "assistant", at,
             self._message(input_tokens=1)),
        ]
        cc_path, oc_path = self._credential_db(cred_rows, messages)
        primary = self._fetch(self._instance(
            oc_path, cc_path, f"{old_personal},{api_key}"))
        self.assertEqual(primary.extras["dailyTotals"], {"2026-11-28": 31})
        self.assertEqual(primary.extras["credentialIds"],
                         [old_personal, api_key, new_personal])
        report = OpencodeLocalAdapter().fetch_report(
            self._instance(oc_path, cc_path, f"{old_personal},{api_key}"),
            days=365)
        self.assertEqual(report, {"2026-11-28": {"deepseek-v4.1-flash-free": 31}})
        second = self._fetch(self._instance(
            oc_path, cc_path, old_other, key_env="OPENCODE_GO_API_KEY_2"))
        self.assertEqual(second.extras["dailyTotals"], {"2026-11-28": 120})
        self.assertEqual(second.extras["credentialIds"], [old_other, new_other])
        self.assertNotIn("无凭证", second.extras["credentialScope"])

    def test_credential_rotation_keeps_api_key_exact_and_falls_back_without_table(self):
        from sources import opencode_local
        api_key, old_personal, new_personal = "cred_api_key", "cred_old", "cred_new"
        cred_rows = [
            (api_key, 0, json.dumps({"type": "key"})),
            (old_personal, 0, self._oauth_value("acct-a", "a@example.com")),
            (new_personal, 0, self._oauth_value("acct-a", "a@example.com")),
        ]
        cc_path, oc_path = self._credential_db(cred_rows, [])
        # API Key 凭证没有账号身份：不能被其它 OAuth 凭证的账号扩散带进来
        resolved = opencode_local.resolve_credential_ids(
            self._instance(oc_path, cc_path, api_key), oc_path)
        self.assertEqual(resolved, [api_key])
        # credential 表不存在时退回原配置，不擅自扩权
        missing = os.path.join(tempfile.mkdtemp(), "missing.db")
        fallback = opencode_local.resolve_credential_ids(
            self._instance(oc_path, cc_path, old_personal), missing)
        self.assertEqual(fallback, [old_personal])

    def test_probe_switches_to_bound_credential_and_restores_original(self):
        oc_path = self._oc_db([], with_credentials=True)
        connection = sqlite3.connect(oc_path)
        connection.executemany(
            "INSERT INTO credential VALUES(?, 'opencode', ?)",
            [(self.GO1, 0), (self.GO2, 1)])
        connection.commit()
        connection.close()
        cc_path = os.path.join(tempfile.mkdtemp(), "no-cc.db")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if cmd[1:3] == ["auth", "switch"]:
                return mock.Mock(returncode=0, stdout="Switched account", stderr="")
            if cmd[1:3] == ["session", "delete"]:
                return mock.Mock(returncode=0, stdout="deleted", stderr="")
            return mock.Mock(returncode=0, stdout="ok\n", stderr="")

        instance = self._instance(oc_path, cc_path, self.GO1)
        with mock.patch("sources.opencode_local.find_opencode", return_value="opencode"), \
                mock.patch("sources.opencode_local.subprocess.run", side_effect=fake_run):
            result = OpencodeLocalAdapter().probe(instance)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.extras["probeCredentialId"], self.GO1)
        switches = [cmd for cmd in calls if cmd[1:3] == ["auth", "switch"]]
        self.assertEqual(switches, [
            ["opencode", "auth", "switch", "opencode", self.GO1],
            ["opencode", "auth", "switch", "opencode", self.GO2],
        ])
        self.assertTrue(any("run" in cmd for cmd in calls))


class ProbeSessionCleanupTests(unittest.TestCase):
    """手动/自动探测创建的会话必须在拿到结果后清掉，且不能误删用户会话。"""
    TARGET_SID = "ses_probe000000000000000000"
    USER_SID = "ses_user00000000000000000000"
    OC_TABLES = (
        ("session_v2", "id"), ("session_message", "session_id"),
        ("session_part", "session_id"), ("session_asset", "session_id"),
        ("instruction_state", "session_id"), ("event_sequence", "aggregate_id"),
        ("event", "aggregate_id"), ("todo", "session_id"),
        ("message", "session_id"), ("part", "session_id"),
    )

    def _schema(self):
        oc_path = os.path.join(tempfile.mkdtemp(), "opencode.db")
        cc_path = os.path.join(tempfile.mkdtemp(), "cc-switch.db")
        oc = sqlite3.connect(oc_path)
        oc.executescript("""
            CREATE TABLE session_v2 (id TEXT PRIMARY KEY, parent_id TEXT, title TEXT,
                                     directory TEXT, model TEXT, time_created INTEGER);
            CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                                          seq INTEGER, data TEXT);
            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER);
            CREATE TABLE session_asset (id TEXT PRIMARY KEY, session_id TEXT);
            CREATE TABLE instruction_state (session_id TEXT PRIMARY KEY, epoch_start INTEGER);
            CREATE TABLE event_sequence (aggregate_id TEXT, seq INTEGER);
            CREATE TABLE event (id TEXT PRIMARY KEY, aggregate_id TEXT, type TEXT, data TEXT);
            CREATE TABLE todo (session_id TEXT, content TEXT);
            CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, data TEXT);
            CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT);
        """)
        oc.commit()
        oc.close()
        cc = sqlite3.connect(cc_path)
        cc.executescript("""
            CREATE TABLE proxy_request_logs (request_id TEXT, session_id TEXT,
                                             data_source TEXT, model TEXT, created_at INTEGER);
            CREATE TABLE session_usage_dedup (data_source TEXT, request_id TEXT, semantic_id TEXT);
            CREATE TABLE session_log_sync (file_path TEXT, last_line_offset INTEGER);
        """)
        cc.commit()
        cc.close()
        return oc_path, cc_path

    @staticmethod
    def _insert_session(oc_path, cc_path, sid, *, parent_id=None, title=None, cc_links=True):
        oc = sqlite3.connect(oc_path)
        oc.execute("INSERT INTO session_v2 VALUES(?,?,?,?,?,?)",
                   (sid, parent_id, title, "C:/path/to/workspace",
                    '{"id":"deepseek-v4.1-flash-free","providerID":"opencode"}', 1))
        oc.execute("INSERT INTO session_message VALUES(?,?,?,?,?)",
                   (f"msg_{sid}", sid, "user", 1,
                    json.dumps({"text": "Reply only: ok" if title is None else "真实对话"})))
        oc.execute("INSERT INTO session_part VALUES(?,?,?)", (f"msg_{sid}", sid, 0))
        oc.execute("INSERT INTO session_asset VALUES(?,?)", (f"asset_{sid}", sid))
        oc.execute("INSERT INTO instruction_state VALUES(?,?)", (sid, 1))
        oc.execute("INSERT INTO event_sequence VALUES(?,?)", (sid, 1))
        oc.execute("INSERT INTO event VALUES(?,?,?,?)", (f"evt_{sid}", sid, "session.created.1", "{}"))
        oc.execute("INSERT INTO todo VALUES(?,?)", (sid, "todo"))
        oc.execute("INSERT INTO message VALUES(?,?,?)", (f"legacy_{sid}", sid, "{}"))
        oc.execute("INSERT INTO part VALUES(?,?,?,?)",
                   (f"legacy_part_{sid}", f"legacy_{sid}", sid, "{}"))
        oc.commit()
        oc.close()
        if not cc_links:
            return
        cc = sqlite3.connect(cc_path)
        cc.execute("INSERT INTO proxy_request_logs VALUES(?,?,?,?,?)",
                   (f"opencode_session:{sid}:msg_{sid}", sid, "opencode_session",
                    "deepseek-v4.1-flash-free", 1))
        cc.execute("INSERT INTO session_usage_dedup VALUES(?,?,?)",
                   ("opencode_session", f"opencode_session:{sid}:msg_{sid}", f"sem_{sid}"))
        cc.execute("INSERT INTO session_log_sync VALUES(?,?)",
                   (f"C:\\path\\to\\workspace\\.local\\share\\opencode\\opencode.db:{sid}", 1))
        cc.commit()
        cc.close()

    def _target_rows(self, oc_path, cc_path, sid):
        oc = sqlite3.connect(f"file:{oc_path}?mode=ro", uri=True)
        present = {}
        for table, column in self.OC_TABLES:
            present[f"{table}.{column}"] = oc.execute(
                f"SELECT count(*) FROM {table} WHERE {column}=?", (sid,)).fetchone()[0]
        oc.close()
        cc = sqlite3.connect(f"file:{cc_path}?mode=ro", uri=True)
        present["cc.logs"] = cc.execute(
            "SELECT count(*) FROM proxy_request_logs WHERE session_id=? OR request_id LIKE ?",
            (sid, f"%{sid}%")).fetchone()[0]
        present["cc.dedup"] = cc.execute(
            "SELECT count(*) FROM session_usage_dedup WHERE request_id LIKE ?", (f"%{sid}%",)).fetchone()[0]
        present["cc.sync"] = cc.execute(
            "SELECT count(*) FROM session_log_sync WHERE file_path LIKE ?", (f"%{sid}%",)).fetchone()[0]
        cc.close()
        return present

    def test_probe_uses_archived_random_session_and_removes_all_rows(self):
        oc_path, cc_path = self._schema()
        self._insert_session(oc_path, cc_path, self.USER_SID, title="真实对话")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if len(calls) == 1:
                self.assertIn("--archived", cmd)
                sid = cmd[cmd.index("--session") + 1]
                self.assertNotIn(sid, (self.TARGET_SID, self.USER_SID))
                self._insert_session(oc_path, cc_path, sid)
                return mock.Mock(returncode=0, stdout="ok\n", stderr="")
            return mock.Mock(returncode=1, stdout="", stderr="CLI delete failed")

        with mock.patch("sources.opencode_local.find_opencode", return_value="opencode"), \
                mock.patch("sources.opencode_local.subprocess.run", side_effect=fake_run):
            result = OpencodeLocalAdapter().probe({
                "options": {"db_path": cc_path, "opencode_db": oc_path}})
        self.assertEqual(result.status, "ok")
        self.assertEqual(len(calls), 2)
        sid = calls[0][calls[0].index("--session") + 1]
        self.assertEqual(calls[1], ["opencode", "session", "delete", sid])
        self.assertEqual(sum(self._target_rows(oc_path, cc_path, sid).values()), 0)
        self.assertTrue(all(v > 0 for v in self._target_rows(
            oc_path, cc_path, self.USER_SID).values()))

    def test_discard_without_cli_cleans_target_and_child_not_user(self):
        oc_path, cc_path = self._schema()
        self._insert_session(oc_path, cc_path, self.TARGET_SID)
        self._insert_session(oc_path, cc_path, self.USER_SID, title="真实对话")
        child_sid = "ses_child00000000000000000"
        self._insert_session(oc_path, cc_path, child_sid, parent_id=self.TARGET_SID, cc_links=False)
        discard_probe_session(None, self.TARGET_SID,
                              opencode_db=oc_path, cc_db_path=cc_path)
        self.assertEqual(sum(self._target_rows(oc_path, cc_path, self.TARGET_SID).values()), 0)
        self.assertEqual(sum(self._target_rows(oc_path, cc_path, child_sid).values()), 0)
        self.assertTrue(all(v > 0 for v in self._target_rows(
            oc_path, cc_path, self.USER_SID).values()))

    def test_probe_timeout_still_removes_session(self):
        oc_path, cc_path = self._schema()
        self._insert_session(oc_path, cc_path, self.USER_SID, title="真实对话")
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(list(cmd))
            if len(calls) == 1:
                sid = cmd[cmd.index("--session") + 1]
                self._insert_session(oc_path, cc_path, sid)
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=120)
            return mock.Mock(returncode=0, stdout="Session deleted", stderr="")

        with mock.patch("sources.opencode_local.find_opencode", return_value="opencode"), \
                mock.patch("sources.opencode_local.subprocess.run", side_effect=fake_run):
            result = OpencodeLocalAdapter().probe({
                "options": {"db_path": cc_path, "opencode_db": oc_path}})
        self.assertIn("探测失败", result.error)
        sid = calls[0][calls[0].index("--session") + 1]
        self.assertEqual(sum(1 for cmd in calls if cmd[:3] == ["opencode", "session", "delete"]), 1)
        self.assertEqual(sum(self._target_rows(oc_path, cc_path, sid).values()), 0)
        self.assertTrue(all(v > 0 for v in self._target_rows(
            oc_path, cc_path, self.USER_SID).values()))


if __name__ == "__main__":
    unittest.main()
