# -*- coding: utf-8 -*-
"""OpenKodo Plan：官方插件用量接口、凭据回退、活动归因与配额导出。"""
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
import urllib.error
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources import epoch_ms, litellm_activity  # noqa: E402
from sources.openkodo import (  # noqa: E402
    OpenkodoPlanAdapter, api_key_from_instance, next_monthly_reset)
from tm import config as cfgmod  # noqa: E402
from tm import quota_feed  # noqa: E402
from tm.scheduler import display_view  # noqa: E402

NOW_MS = 1798416000000  # 2026-12-28T00:00:00Z，让月度周年推导可确定性断言

SAMPLE = {
    "api_version": 1,
    "plan": "Go",
    "plan_code": "go",
    "credits_included_micros": 120000000,
    "credits_remaining_micros": 119849427,
    "plan_used_pct": 0.12,
    "window_5h_used_pct": 0.84,
    "window_7d_used_pct": 0.42,
    "resets_5h_at": "2026-12-17T19:19:34.901115Z",
    "resets_7d_at": "2026-12-24T14:19:34.901115Z",
    "period_end": "2027-01-16T14:19:34.901115Z",
    "model_window": {"model": "deepseek-v4.1-flash-1214", "used": 118, "limit": 8695},
}


def _http_error(code, body='{"error":"x"}'):
    return urllib.error.HTTPError(
        "https://api.openkodo.ai/api/plugin/usage", code, "err", {},
        io.BytesIO(body.encode("utf-8")))


class OpenkodoFetchTests(unittest.TestCase):
    def _fetch(self, payload=None, *, creds=None, options=None, env=None, now=NOW_MS):
        inst = {"id": "openkodo-plan", "type": "openkodo_plan",
                "credentials": creds if creds is not None else {"api_key": "ok_live_test_key"},
                "options": options if options is not None else {}}
        with mock.patch.dict(os.environ, env or {}, clear=True), \
                mock.patch("sources.openkodo.now_ms", return_value=now), \
                mock.patch("sources.openkodo.activity_for", return_value={}), \
                mock.patch("sources.openkodo.http_json",
                           return_value=(payload if payload is not None else SAMPLE,
                                         "{}")) as http:
            result = OpenkodoPlanAdapter().fetch(inst)
        return result, http

    def test_official_windows_and_metadata(self):
        result, http = self._fetch()
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.error, None)
        # 请求官方插件用量接口，且带 Bearer 凭据
        method, url = http.call_args.args[:2]
        self.assertEqual(method, "GET")
        self.assertEqual(url, "https://api.openkodo.ai/api/plugin/usage")
        headers = http.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer ok_live_test_key")
        # 三个官方百分比窗口、单位 %、重置/到期时间解析为毫秒
        by_key = {w["key"]: w for w in result.windows}
        self.assertEqual(set(by_key), {"five_hour", "weekly", "monthly"})
        self.assertEqual(by_key["five_hour"]["label"], "5小时")
        self.assertEqual(by_key["weekly"]["label"], "7天")
        self.assertEqual(by_key["monthly"]["label"], "每月")
        self.assertEqual(by_key["five_hour"]["percent"], 0.84)
        self.assertEqual(by_key["weekly"]["percent"], 0.42)
        self.assertEqual(by_key["monthly"]["percent"], 0.12)
        for win in by_key.values():
            self.assertEqual(win["unit"], "%")
            self.assertEqual(win["limit"], 100)
            self.assertIsNotNone(win["resetAt"])
        self.assertLess(by_key["five_hour"]["resetAt"], by_key["weekly"]["resetAt"])
        # monthly 是“当月额度”窗口：重置标签是“重置”，时间按下一个月度周年推导
        self.assertEqual(by_key["monthly"]["resetLabel"], "重置")
        self.assertNotIn("resetDisplay", by_key["monthly"])
        self.assertEqual(by_key["monthly"]["resetAt"], 1800109174901)
        self.assertEqual(by_key["monthly"]["resetSource"], "derived_from_period_end")
        self.assertIn("月度额度重置", by_key["monthly"]["resetTitle"])
        self.assertIn("年度套餐到期续费日", by_key["monthly"]["resetTitle"])
        self.assertNotIn("不是月度额度重置日", by_key["monthly"]["resetTitle"])
        self.assertNotIn("resetLabel", by_key["five_hour"])
        self.assertNotIn("resetLabel", by_key["weekly"])
        # 年度到期信息保留在 extras，不被月度重置覆盖
        self.assertEqual(result.extras["periodEnd"], 1800109174901)
        self.assertEqual(result.extras["monthlyReset"]["resetAt"], 1800109174901)
        self.assertEqual(result.extras["monthlyReset"]["source"], "derived_from_period_end")
        self.assertIn("不是累计到年度到期", result.windows[[w["key"] for w in result.windows].index("monthly")]["resetTitle"])
        # 年付真实形状：period_end 在一年后，下一月度周年 = 2027-01-27（与官网控制台一致），
        # 不是 364 天后的年度到期日
        annual, _http = self._fetch(payload={
            **SAMPLE, "plan": "Pro", "plan_code": "pro",
            "period_end": "2027-12-27T13:31:32Z"})
        annual_monthly = {w["key"]: w for w in annual.windows}["monthly"]
        self.assertEqual(annual_monthly["resetLabel"], "重置")
        self.assertEqual(annual_monthly["resetAt"], 1801056692000)
        self.assertEqual(annual.extras["periodEnd"], 1829914292000)
        self.assertEqual(result.extras["plan"], "Go")
        self.assertEqual(result.extras["planSpec"], "go")
        self.assertEqual(result.extras["apiVersion"], 1)
        self.assertIn("/api/plugin/usage", result.extras["quotaSemantics"])
        self.assertEqual(result.quality["level"], "official_api_exact")
        self.assertEqual(result.quality["confidence"], "high")
        self.assertEqual(result.extras["modelWindow"]["model"], "deepseek-v4.1-flash-1214")

    def test_env_fallback_uses_configured_variable_name(self):
        result, http = self._fetch(
            creds={"api_key": ""},
            options={"api_key_env": "TM_OPENKODO_TEST_KEY"},
            env={"TM_OPENKODO_TEST_KEY": "ok_live_from_env"})
        self.assertTrue(result.ok)
        self.assertEqual(http.call_args.kwargs["headers"]["Authorization"],
                         "Bearer ok_live_from_env")
        # 密钥不回显进响应字段
        self.assertNotIn("ok_live_from_env", str(result.to_dict()))

    def test_credentials_override_env(self):
        result, http = self._fetch(
            creds={"api_key": "ok_live_from_config"},
            options={"api_key_env": "TM_OPENKODO_TEST_KEY"},
            env={"TM_OPENKODO_TEST_KEY": "ok_live_from_env"})
        self.assertTrue(result.ok)
        self.assertEqual(http.call_args.kwargs["headers"]["Authorization"],
                         "Bearer ok_live_from_config")

    def test_missing_key_is_unconfigured(self):
        result, http = self._fetch(creds={"api_key": ""}, env={})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unconfigured")
        self.assertIn("OpenKodo API Key", result.error)
        self.assertIn("OPENKODO_API_KEY", result.extras["apiNotice"])
        http.assert_not_called()

    def test_second_key_missing_does_not_borrow_first_key(self):
        inst = {"id": "openkodo-plan-2", "type": "openkodo_plan",
                "credentials": {"api_key": ""},
                "options": {"api_key_env": "OPENKODO_API_KEY_2"}}
        with mock.patch.dict(os.environ, {"OPENKODO_API_KEY": "ok_live_first"}, clear=True), \
                mock.patch("sources.openkodo.activity_for", return_value={}), \
                mock.patch("sources.openkodo.http_json") as http:
            result = OpenkodoPlanAdapter().fetch(inst)
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unconfigured")
        self.assertIn("OPENKODO_API_KEY_2", result.extras["apiNotice"])
        http.assert_not_called()

    def test_http_account_states_are_terminal(self):
        for code in (401, 402, 403):
            with self.subTest(code=code), \
                    mock.patch("sources.openkodo.activity_for", return_value={}), \
                    mock.patch("sources.openkodo.http_json",
                               side_effect=_http_error(code, '{"error":"subscription_required"}')):
                result = OpenkodoPlanAdapter().fetch(
                    {"credentials": {"api_key": "ok_live_x"}, "options": {}})
                self.assertFalse(result.ok)
                self.assertEqual(result.status, "unsubscribed")
                self.assertTrue(result.extras["apiNotice"])
                self.assertNotIn("ok_live_x", result.error)

    def test_other_http_errors_are_retryable_errors(self):
        with mock.patch("sources.openkodo.activity_for", return_value={}), \
                mock.patch("sources.openkodo.http_json",
                           side_effect=_http_error(500, '{"error":"boom"}')):
            result = OpenkodoPlanAdapter().fetch(
                {"credentials": {"api_key": "ok_live_x"}, "options": {}})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "error")
        self.assertIn("500", result.error)

    def test_unexpected_shape_is_error_not_account_state(self):
        for payload in ([], {}, {"api_version": 1, "plan": "Go"}):
            with self.subTest(payload=payload):
                result, _http = self._fetch(payload=payload)
                self.assertFalse(result.ok)
                self.assertEqual(result.status, "error")
                self.assertIn("OpenKodo 用量接口返回", result.error)

    def test_partial_windows_only_reported_fields(self):
        result, _http = self._fetch(
            payload={"plan": "Lite", "window_5h_used_pct": 15.5})
        self.assertTrue(result.ok)
        self.assertEqual([w["key"] for w in result.windows], ["five_hour"])
        self.assertEqual(result.windows[0]["percent"], 15.5)
        self.assertIsNone(result.windows[0]["resetAt"])

    def test_explicit_monthly_reset_field_wins_over_derivation(self):
        result, _http = self._fetch(payload={
            **SAMPLE, "resets_month_at": "2027-02-05T00:00:00Z"})
        monthly = {w["key"]: w for w in result.windows}["monthly"]
        self.assertEqual(monthly["resetAt"], 1801785600000)
        self.assertEqual(monthly["resetSource"], "official")
        self.assertIn("官方月度重置字段", monthly["resetTitle"])
        self.assertEqual(result.extras["monthlyReset"]["source"], "official")

    def test_monthly_without_period_end_has_no_reset(self):
        result, _http = self._fetch(payload={"plan": "Lite", "plan_used_pct": 12.5})
        monthly = result.windows[0]
        self.assertIsNone(monthly["resetAt"])
        self.assertNotIn("resetLabel", monthly)
        self.assertNotIn("monthlyReset", result.extras)
        self.assertNotIn("periodEnd", result.extras)

    def test_account_state_still_carries_last_activity(self):
        from sources import Result
        res = Result(ok=False, status="unsubscribed", error="401")
        with mock.patch.object(OpenkodoPlanAdapter, "_fetch", return_value=res), \
                mock.patch("sources.openkodo.activity_for",
                           return_value={"lastActivityAt": 7000, "activitySource": "LiteLLM"}):
            got = OpenkodoPlanAdapter().fetch({"credentials": {"api_key": "k"}})
        self.assertEqual(got.status, "unsubscribed")
        self.assertEqual(got.extras["lastActivityAt"], 7000)
        self.assertEqual(got.extras["activitySource"], "LiteLLM")


class OpenkodoMonthlyResetDerivationTests(unittest.TestCase):
    """monthly 重置时间：period_end 的 UTC 月度周年（下一个未来时刻）。"""

    def test_next_anniversary_matches_console_monthly_reset(self):
        period_end = epoch_ms("2027-12-27T13:31:32Z")
        self.assertEqual(
            next_monthly_reset(period_end, now=epoch_ms("2026-12-28T00:00:00Z")),
            1801056692000)

    def test_past_period_end_rolls_forward_to_next_future_anniversary(self):
        period_end = epoch_ms("2026-12-16T14:19:34Z")
        self.assertEqual(
            next_monthly_reset(period_end, now=epoch_ms("2027-02-20T00:00:00Z")),
            1805206774000)

    def test_invalid_day_is_clamped_to_month_end(self):
        period_end = epoch_ms("2026-12-31T10:00:00Z")
        self.assertEqual(
            next_monthly_reset(period_end, now=epoch_ms("2027-02-01T00:00:00Z")),
            1803808800000)
        self.assertEqual(
            next_monthly_reset(period_end, now=epoch_ms("2027-02-28T10:00:00Z")),
            1806487200000)

    def test_none_for_missing_period_end(self):
        self.assertIsNone(next_monthly_reset(None, now=NOW_MS))


class OpenkodoActivityTests(unittest.TestCase):
    def test_gateway_and_client_activity_take_newest(self):
        import sources.openkodo as ok
        with mock.patch.object(ok, "gateway_key_activity", return_value=1000), \
                mock.patch.object(ok, "client_activity_for_host",
                                  return_value=[(2000, "opencode 会话日志"),
                                                (500, "pi 客户端会话日志")]):
            extras = ok.activity_for()
        self.assertEqual(extras["lastActivityAt"], 2000)
        self.assertIn("LiteLLM", extras["activitySource"])
        self.assertIn("opencode", extras["activitySource"])

    def test_no_activity_writes_nothing(self):
        import sources.openkodo as ok
        with mock.patch.object(ok, "gateway_key_activity", return_value=None), \
                mock.patch.object(ok, "client_activity_for_host", return_value=[]):
            self.assertEqual(ok.activity_for(), {})

    def test_litellm_api_base_maps_to_openkodo(self):
        self.assertEqual(litellm_activity.source_of("https://api.openkodo.ai/v1"),
                         "openkodo")
        self.assertIsNone(litellm_activity.source_of("https://example.com/v1"))


class OpenkodoConfigAndFeedTests(unittest.TestCase):
    def test_config_issue_accepts_credentials_or_env(self):
        inst = cfgmod.default_instance("openkodo-plan", "openkodo_plan")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIn("OpenKodo API Key", cfgmod.config_issue(inst) or "")
        with mock.patch.dict(os.environ, {"OPENKODO_API_KEY": "ok_live_env"}, clear=True):
            self.assertIsNone(cfgmod.config_issue(inst))
        inst["credentials"]["api_key"] = "ok_live_config"
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(cfgmod.config_issue(inst))

    def test_second_card_issue_uses_its_own_env_name(self):
        cfg = cfgmod.default_config()
        inst = next(i for i in cfg["instances"] if i["id"] == "openkodo-plan-2")
        self.assertEqual(inst["name"], "OpenKodo Go 2")
        self.assertEqual(inst["options"]["api_key_env"], "OPENKODO_API_KEY_2")
        with mock.patch.dict(os.environ, {"OPENKODO_API_KEY": "ok_live_first"}, clear=True):
            issue = cfgmod.config_issue(inst) or ""
            self.assertIn("OpenKodo API Key", issue)
            self.assertIn("OPENKODO_API_KEY_2", issue)
        with mock.patch.dict(os.environ, {"OPENKODO_API_KEY_2": "ok_live_second"}, clear=True):
            self.assertIsNone(cfgmod.config_issue(inst))

    def test_api_key_env_name_is_validated(self):
        inst = {"credentials": {}, "options": {"api_key_env": "BAD-NAME!"}}
        with mock.patch.dict(os.environ, {"BAD-NAME!": "ok_live_x"}, clear=True):
            self.assertEqual(api_key_from_instance(inst), "")

    def test_migration_v8_adds_openkodo_card_once(self):
        cfg = cfgmod.default_config()
        cfg["instances"] = [i for i in cfg["instances"] if i["type"] != "openkodo_plan"]
        cfg["config_version"] = 7
        cfgmod.migrate_config(cfg)
        self.assertEqual(cfg["config_version"], cfgmod.CONFIG_VERSION)
        cards = [i for i in cfg["instances"] if i["type"] == "openkodo_plan"]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["id"], "openkodo-plan")
        self.assertEqual(cards[0]["group"], "plan")
        # 用户删掉后（版本已是当前值）不得复活
        cfg["instances"] = [i for i in cfg["instances"] if i["type"] != "openkodo_plan"]
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["type"] == "openkodo_plan" for i in cfg["instances"]))

    def test_default_config_has_two_openkodo_cards(self):
        cfg = cfgmod.default_config()
        cards = [i for i in cfg["instances"] if i["type"] == "openkodo_plan"]
        self.assertEqual([i["id"] for i in cards], ["openkodo-plan", "openkodo-plan-2"])
        self.assertEqual([i["name"] for i in cards], ["OpenKodo Go 1", "OpenKodo Go 2"])
        self.assertEqual([i["options"]["api_key_env"] for i in cards],
                         ["OPENKODO_API_KEY", "OPENKODO_API_KEY_2"])
        for card in cards:
            self.assertEqual(card["group"], "plan")
            self.assertTrue(card["enabled"])
            self.assertEqual(card["credentials"], {"api_key": ""})

    def test_migration_v10_adds_second_openkodo_card_once_and_respects_delete(self):
        cfg = cfgmod.default_config()
        cfg["instances"] = [i for i in cfg["instances"] if i["id"] != "openkodo-plan-2"]
        cfg["config_version"] = 9
        primary = next(i for i in cfg["instances"] if i["id"] == "openkodo-plan")
        primary["credentials"]["api_key"] = "ok_live_primary"
        cfgmod.migrate_config(cfg)
        self.assertEqual(cfg["config_version"], cfgmod.CONFIG_VERSION)
        cards = [i for i in cfg["instances"] if i["type"] == "openkodo_plan"]
        self.assertEqual([i["id"] for i in cards], ["openkodo-plan", "openkodo-plan-2"])
        # 紧跟主卡之后，且不复制主卡凭据/额度
        ids = [i["id"] for i in cfg["instances"]]
        self.assertEqual(ids.index("openkodo-plan-2"), ids.index("openkodo-plan") + 1)
        second = cards[1]
        self.assertEqual(second["name"], "OpenKodo Go 2")
        self.assertEqual(second["options"]["api_key_env"], "OPENKODO_API_KEY_2")
        self.assertEqual(second["credentials"]["api_key"], "")
        # 再次迁移不重复建卡
        cfgmod.migrate_config(cfg)
        self.assertEqual(len([i for i in cfg["instances"]
                              if i["id"] == "openkodo-plan-2"]), 1)
        # 用户删除第二卡后不再复活（版本已是当前值）
        cfg["instances"] = [i for i in cfg["instances"] if i["id"] != "openkodo-plan-2"]
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["id"] == "openkodo-plan-2" for i in cfg["instances"]))
        self.assertTrue(any(i["id"] == "openkodo-plan" for i in cfg["instances"]))

    def test_display_view_and_feed_mapping(self):
        display = display_view(
            {"type": "openkodo_plan"},
            {"windows": [{"percent": 0.84}, {"percent": 0.42}, {"percent": 0.12}]}, {})
        self.assertEqual(display["coreValue"], "已用 1%")
        self.assertTrue(display["trackActivity"])
        self.assertFalse(display["hasProbe"])
        self.assertEqual(
            quota_feed.key_env_for({"type": "openkodo_plan", "options": {}}),
            "OPENKODO_API_KEY")

        state = {
            "ok": True, "fetchedAt": 1,
            "windows": [
                {"key": "five_hour", "label": "5小时", "used": 0.84, "limit": 100,
                 "unit": "%", "percent": 0.84, "remaining": 99.16, "resetAt": 2},
                {"key": "weekly", "label": "7天", "used": 0.42, "limit": 100,
                 "unit": "%", "percent": 0.42, "remaining": 99.58, "resetAt": 3},
                {"key": "monthly", "label": "每月", "used": 0.12, "limit": 100,
                 "unit": "%", "percent": 0.12, "remaining": 99.88, "resetAt": 4},
            ],
        }
        monitor = mock.MagicMock()
        monitor.states = {"openkodo-plan": state}
        monitor.cfg = {"instances": [{
            "id": "openkodo-plan", "type": "openkodo_plan", "name": "OpenKodo Go",
            "options": {}}]}
        monitor.lock = mock.MagicMock()
        feed = quota_feed.build_feed(monitor)
        self.assertEqual(len(feed["sources"]), 1)
        source = feed["sources"][0]
        self.assertEqual(source["source"], "openkodo")
        self.assertEqual(source["keyEnv"], "OPENKODO_API_KEY")
        self.assertEqual([w["key"] for w in source["windows"]],
                         ["five_hour", "weekly", "monthly"])

    def test_two_openkodo_cards_export_independent_feeds(self):
        def state(percent):
            return {
                "ok": True, "fetchedAt": 1,
                "windows": [
                    {"key": "five_hour", "label": "5小时", "used": percent, "limit": 100,
                     "unit": "%", "percent": percent, "remaining": 100 - percent, "resetAt": 2},
                    {"key": "weekly", "label": "7天", "used": percent / 2, "limit": 100,
                     "unit": "%", "percent": percent / 2, "remaining": 100 - percent / 2,
                     "resetAt": 3},
                    {"key": "monthly", "label": "每月", "used": 0.5, "limit": 100,
                     "unit": "%", "percent": 0.5, "remaining": 99.5, "resetAt": 4},
                ],
            }
        instances = [
            {"id": "openkodo-plan", "type": "openkodo_plan", "name": "OpenKodo Go 1",
             "options": {"api_key_env": "OPENKODO_API_KEY"}},
            {"id": "openkodo-plan-2", "type": "openkodo_plan", "name": "OpenKodo Go 2",
             "options": {"api_key_env": "OPENKODO_API_KEY_2"}},
        ]
        monitor = mock.MagicMock()
        monitor.states = {"openkodo-plan": state(10), "openkodo-plan-2": state(90)}
        monitor.cfg = {"instances": instances}
        monitor.lock = mock.MagicMock()
        feed = quota_feed.build_feed(monitor)
        by_env = {item["keyEnv"]: item for item in feed["sources"]}
        self.assertEqual(set(by_env), {"OPENKODO_API_KEY", "OPENKODO_API_KEY_2"})
        self.assertEqual(by_env["OPENKODO_API_KEY"]["source"], "openkodo")
        self.assertEqual(by_env["OPENKODO_API_KEY_2"]["source"], "openkodo")
        self.assertEqual(by_env["OPENKODO_API_KEY"]["windows"][0]["percent"], 10)
        self.assertEqual(by_env["OPENKODO_API_KEY_2"]["windows"][0]["percent"], 90)
        self.assertEqual(by_env["OPENKODO_API_KEY"]["windows"][1]["percent"], 5)
        self.assertEqual(by_env["OPENKODO_API_KEY_2"]["windows"][1]["percent"], 45)


def _function_source(source, name):
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"unbalanced function: {name}")


APP_JS = os.path.join(BASE, "web", "app.js")
NODE = shutil.which("node")


@unittest.skipUnless(NODE, "node not installed")
class OpenkodoResetLabelJsTests(unittest.TestCase):
    """重置时间留在条形同一行；每月用绝对日期时间 + 重置；364 天到期日单独放下方。"""

    def test_win_mini_reset_label(self):
        with open(APP_JS, encoding="utf-8") as handle:
            source = handle.read()
        functions = "\n".join(
            _function_source(source, name)
            for name in ("resetLabelOf", "resetTitleOf", "fmtFullDate", "fmtClock",
                         "winMiniHtml", "periodEndFootnoteHtml")
        )
        script = functions + "\n" + (
            "const esc = (s) => String(s).replace(/[&<>\"']/g, (c) => "
            "({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
            "const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));\n"
            "const gaugeClass = () => '';\n"
            "const fmtNum = (v) => String(v);\n"
            "const serverNow = () => 0;\n"
            "const fmtDur = (ms) => { const s = Math.floor(ms / 1000);\n"
            "  if (s >= 86400) return Math.floor(s / 86400) + '天' + Math.floor((s % 86400) / 3600) + '时';\n"
            "  return s + '秒'; };\n"
            "const monthly = {label: '每月', percent: 4.15, resetAt: 1801056692000,\n"
            "  resetLabel: '重置',\n"
            "  resetTitle: '月度额度重置日（重置当月额度用量，不是累计到年度到期；插件接口未单列月度重置，按官方 period_end 的每月同日同时刻推算，与官网用量页一致；年度套餐到期续费日 2027-12-27 21:31 另行保留）'};\n"
            "const weekly = {label: '7天', percent: 16.6, resetAt: 7 * 86400000};\n"
            "const footnote = periodEndFootnoteHtml({extras: {periodEnd: 1829914292000}});\n"
            "const out = {monthly: winMiniHtml(monthly), weekly: winMiniHtml(weekly),\n"
            "  footnote};\n"
            "console.log(JSON.stringify(out));\n"
        )
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        out = json.loads(completed.stdout)
        # 每月行与其它卡片一致：同行右侧显示 "x天x时重置" 倒计时（data-cd 指向月度重置时间）
        self.assertIn('class="wm-reset"', out["monthly"])
        self.assertIn('data-cd="1801056692000"', out["monthly"])
        self.assertIn("</b>重置", out["monthly"])
        self.assertNotIn("1月27日", out["monthly"])
        self.assertNotIn("364天", out["monthly"])
        self.assertNotIn("wm-note", out["monthly"])
        self.assertLess(out["monthly"].index("wm-bar"), out["monthly"].index("wm-reset"))
        self.assertLess(out["monthly"].index("wm-val"), out["monthly"].index("wm-reset"))
        self.assertIn("月度额度重置日", out["monthly"])   # 悬浮提示保留月度重置与年度到期说明
        # 其它窗口仍是同一行右侧的 data-cd 倒计时
        self.assertIn("data-cd=", out["weekly"])
        self.assertIn(">7天0时</b>重置", out["weekly"])
        self.assertIn('class="wm-reset"', out["weekly"])
        self.assertNotIn("wm-note", out["weekly"])
        # 364 天/到期续费日单独一行放在条形区下方，不占「每月」行
        self.assertIn("win-footnote", out["footnote"])
        self.assertIn("套餐到期续费日", out["footnote"])
        self.assertIn("2027-12-27", out["footnote"])
        self.assertIn('data-cd="1829914292000"', out["footnote"])
        self.assertIn("后到期", out["footnote"])


if __name__ == "__main__":
    unittest.main()
