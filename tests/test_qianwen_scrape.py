"""千问 AI 平台 Token Plan 抓取：信封解析、缓存、触发门控（不联网）。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import tm.qianwen_scrape as qs  # noqa: E402


def _envelope(payload):
    """模拟真实网关三层信封（2026-11-30 实测）：
    {code:"200", successResponse:true, data:{DataV2:{data:{code:"SUCCESS",
    success:true, data:<业务>}}, successResponse:true}}。"""
    return {"code": "200", "successResponse": True,
            "data": {"DataV2": {"api": "zeldaHttp.apikeyMgr./tokenplan/personal/api/v2/x",
                                "success": True,
                                "data": {"code": "SUCCESS", "success": True,
                                         "data": payload, "msg": "Success."}},
                     "httpStatusCode": "200", "successResponse": True}}


def _cache(**over):
    """真实响应形状：Essential 套餐（只有月额度，quota-config 按 specCode 分键）。"""
    cache = {
        "fetchedAt": 1796000000000,
        "browser": "Edge",
        "subscription": _envelope({
            "status": "VALID", "specCode": "essential", "remainingDays": 30,
            "autoRenewFlag": False,
            "instanceCode": "sfm_tokenplansolo_public_cn-m8b52hfrg0t",
            "startTime": 1796010923000, "endTime": 1798646400000}),
        "usage": _envelope({
            "per1MonthPercentage": 8.976e-05,
            "per1MonthResetTime": 1798646400000}),
        "quotaConfig": _envelope({
            "addon_quota": {"extrabundle": 20000},
            "essential": {"five_hour": 1800, "monthly": 45000},
            "lite": {"five_hour": 700, "monthly": 20000},
            "pro": {"five_hour": 12000, "monthly": 200000},
            "standard": {"five_hour": 3000, "monthly": 80000}}),
    }
    cache.update(over)
    return cache


class UnwrapTests(unittest.TestCase):
    def test_gateway_error_is_captured(self):
        out = qs._unwrap({"code": "ConsoleNeedLogin", "message": "请登录",
                          "successResponse": False})
        self.assertEqual(out["__error__"], "请登录")
        self.assertEqual(out["__code__"], "ConsoleNeedLogin")

    def test_nested_envelopes_are_unwrapped(self):
        self.assertEqual(qs._unwrap(_envelope({"a": 1})), {"a": 1})
        self.assertEqual(qs._unwrap({"DataV2": {"data": {"b": 2}}}), {"b": 2})

    def test_business_payload_is_not_unwrapped(self):
        # usage/subscription 业务数据本身没有 data 键，必须原样返回
        payload = {"per1WeekPercentage": 0.5, "per1MonthPercentage": 0.1}
        self.assertEqual(qs._unwrap(payload), payload)

    def test_non_dict_is_error(self):
        self.assertIn("__error__", qs._unwrap("not-json"))


class EpochTests(unittest.TestCase):
    def test_seconds_are_promoted_to_ms(self):
        self.assertEqual(qs._epoch(1796000000), 1796000000000)

    def test_ms_pass_through(self):
        self.assertEqual(qs._epoch(1796000000000), 1796000000000)

    def test_invalid_values(self):
        self.assertIsNone(qs._epoch(None))
        self.assertIsNone(qs._epoch(0))
        self.assertIsNone(qs._epoch("abc"))


class ParsePlanTests(unittest.TestCase):
    def test_full_cache_is_normalized(self):
        plan = qs.parse_plan(_cache())
        self.assertTrue(plan["subscribed"])
        self.assertEqual(plan["spec"], "essential")
        self.assertEqual(plan["remaining_days"], 30.0)
        self.assertFalse(plan["auto_renew"])
        self.assertEqual(plan["instance_code"],
                         "sfm_tokenplansolo_public_cn-m8b52hfrg0t")
        self.assertEqual(plan["start_ms"], 1796010923000)
        self.assertEqual(plan["end_ms"], 1798646400000)
        self.assertEqual(plan["week"], {})     # Essential 没有周窗口
        self.assertEqual(plan["month"],
                         {"percent": 0.009, "reset_ms": 1798646400000})
        # quota-config 多键时按 subscription.specCode 精确选出 essential
        self.assertEqual(plan["quota"], {"five_hour": 1800.0, "weekly": None,
                                         "monthly": 45000.0})
        self.assertEqual(plan["groups"], [])
        self.assertEqual(plan["errors"], [])

    def test_weekly_percentage_parsed_when_present(self):
        plan = qs.parse_plan(_cache(usage=_envelope({
            "per1WeekPercentage": 0.35, "per1WeekResetTime": 1796600000000,
            "per1MonthPercentage": 0.12, "per1MonthResetTime": 1798600000000})))
        self.assertEqual(plan["week"], {"percent": 35.0, "reset_ms": 1796600000000})
        self.assertEqual(plan["month"], {"percent": 12.0, "reset_ms": 1798600000000})

    def test_groups_shape_still_supported(self):
        plan = qs.parse_plan(_cache(subscription=_envelope({
            "status": "valid", "hasSubscription": True,
            "startTime": 1764000000000, "endTime": 1795536000000,
            "groups": [{"specType": "standard", "seatTotal": 1,
                        "creditsSurplus": "38000", "creditsTotal": "50000"}]})))
        self.assertEqual(plan["groups"], [{"spec": "standard", "seat_total": 1.0,
                                           "credits_total": 50000.0,
                                           "credits_remaining": 38000.0}])

    def test_login_failure_on_key_apis_returns_none(self):
        denied = {"code": "ConsoleNeedLogin", "message": "请登录",
                  "successResponse": False}
        self.assertIsNone(qs.parse_plan(_cache(usage=denied, subscription=denied)))

    def test_business_level_failure_is_captured(self):
        # 业务层 {success:false, errorCode, errorMsg}（如参数缺失）要识别为错误
        denied = _envelope({"errorCode": "100005", "failed": True,
                            "errorMsg": "request must not be null",
                            "success": False})
        plan = qs.parse_plan(_cache(usage=denied))
        self.assertIsNotNone(plan)      # subscription 还在，部分可用
        self.assertEqual(plan["month"], {})
        self.assertTrue(any("usage" in err for err in plan["errors"]))

    def test_partial_failure_keeps_available_parts(self):
        denied = {"code": "ConsoleNeedLogin", "message": "请登录",
                  "successResponse": False}
        plan = qs.parse_plan(_cache(usage=denied))
        self.assertIsNotNone(plan)
        self.assertEqual(plan["week"], {})
        self.assertTrue(plan["subscribed"])
        self.assertTrue(any("usage" in err for err in plan["errors"]))

    def test_unsubscribed_account(self):
        plan = qs.parse_plan(_cache(subscription=_envelope({"status": "NONE"})))
        self.assertFalse(plan["subscribed"])

    def test_multi_key_quota_config_without_spec_is_not_guessed(self):
        plan = qs.parse_plan(_cache(subscription=_envelope({"status": "VALID"})))
        self.assertEqual(plan["quota"], {})

    def test_out_of_range_percentage_is_ignored(self):
        plan = qs.parse_plan(_cache(usage=_envelope(
            {"per1WeekPercentage": 1.5, "per1MonthPercentage": -0.1})))
        self.assertEqual(plan["week"], {})
        self.assertEqual(plan["month"], {})

    def test_cache_without_fetched_at_is_not_parsed(self):
        self.assertIsNone(qs.parse_plan({"usage": _envelope({})}))


class CacheFileTests(unittest.TestCase):
    def test_roundtrip_and_failure_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "qianwen_plan.json")
            with mock.patch.object(qs, "CACHE_PATH", path):
                self.assertIsNone(qs.load_cache())
                qs.save_cache(_cache())
                loaded = qs.load_cache()
                self.assertEqual(loaded["browser"], "Edge")
                qs._record_failure("登录失效", browser="Edge")
                loaded = qs.load_cache()
                self.assertEqual(loaded["lastError"], "登录失效")
                self.assertEqual(loaded["browser"], "Edge")   # 成功数据未被失败覆盖
                self.assertEqual(loaded["fetchedAt"], 1796000000000)
                # 文件内容必须是合法 JSON（原子写不留下半截）
                with open(path, encoding="utf-8") as fh:
                    json.load(fh)


class _SyncThread:
    """让 scrape_on_refresh 的线程同步执行，便于断言。"""

    def __init__(self, target=None, name=None, daemon=None):
        self._target = target

    def start(self):
        if self._target:
            self._target()


class DirectFetchTests(unittest.TestCase):
    """纯 Python 直连：info.json 取 secToken，再调三个网关接口。"""

    def _response(self, body="{}", status=200, url="https://x/y"):
        from tm import direct_http
        return direct_http.Response(status, url, body, {})

    def test_reads_sec_token_and_three_endpoints(self):
        responses = [
            self._response(json.dumps({"data": {
                "secToken": "SEC", "sessionExpireTimeStamp": 1798339832220}})),
            self._response(json.dumps(_envelope({"status": "VALID"}))),
            self._response(json.dumps(_envelope({"per1MonthPercentage": 0.5}))),
            self._response(json.dumps(_envelope({"essential": {"monthly": 45000}}))),
        ]
        with mock.patch.object(qs.direct_http, "request",
                               side_effect=responses) as request:
            payload, error, auth, _headers = qs._fetch_direct("sid=1", "UA")
        self.assertIsNone(error)
        self.assertFalse(auth)
        self.assertEqual(payload["expiresAt"], 1798339832220)
        self.assertIn("subscription", payload)
        self.assertIn("usage", payload)
        self.assertIn("quotaConfig", payload)
        self.assertEqual(request.call_count, 4)
        self.assertIn("info.json", request.call_args_list[0].args[1])
        body = request.call_args_list[1].kwargs["body"]
        self.assertIn("SEC", body)
        self.assertIn("commodityCode", body)

    def test_missing_sec_token_is_an_auth_problem(self):
        with mock.patch.object(qs.direct_http, "request",
                               return_value=self._response(json.dumps({"data": {}}))):
            payload, error, auth, _headers = qs._fetch_direct("sid=1")
        self.assertIsNone(payload)
        self.assertTrue(auth)
        self.assertIn("secToken", error)

    def test_console_need_login_is_an_auth_problem(self):
        responses = [
            self._response(json.dumps({"data": {"secToken": "SEC"}})),
            self._response(json.dumps({"code": "ConsoleNeedLogin",
                                       "successResponse": False})),
        ]
        with mock.patch.object(qs.direct_http, "request",
                               side_effect=responses):
            payload, error, auth, _headers = qs._fetch_direct("sid=1")
        self.assertIsNone(payload)
        self.assertTrue(auth)
        self.assertIn("ConsoleNeedLogin", error)

    def test_http_error_is_not_an_auth_problem(self):
        with mock.patch.object(qs.direct_http, "request",
                               return_value=self._response("oops", status=502)):
            payload, error, auth, _headers = qs._fetch_direct("sid=1")
        self.assertIsNone(payload)
        self.assertFalse(auth)
        self.assertIn("502", error)


class DirectScrapeTests(unittest.TestCase):
    def _payload(self):
        return {"subscription": _envelope({"status": "VALID"}),
                "usage": _envelope({"per1MonthPercentage": 0.5}),
                "quotaConfig": _envelope({"essential": {"monthly": 45000}}),
                "ua": "UA", "expiresAt": 1798339832220}

    def test_uses_stored_cookie_without_opening_browser(self):
        entry = {"cookie": "sid=1", "ua": "UA", "browser": "Edge"}
        with mock.patch.object(qs.browser_cookies, "get", return_value=entry), \
                mock.patch.object(qs.browser_cookies, "is_expired",
                                  return_value=False), \
                mock.patch.object(qs, "_fetch_direct",
                                  return_value=(self._payload(), None, False, {})), \
                mock.patch.object(qs, "save_cache") as save, \
                mock.patch.object(qs.silent_browser, "open_tab") as open_tab:
            self.assertTrue(qs._scrape())
        open_tab.assert_not_called()
        save.assert_called_once()
        self.assertEqual(save.call_args.args[0]["source"], "cookie-direct")

    def test_missing_cookie_captures_and_saves(self):
        captured = {"cookie": "sid=2", "ua": "UA", "browser": "Edge"}
        with mock.patch.object(qs.browser_cookies, "get", return_value=None), \
                mock.patch.object(qs, "_capture", return_value=captured) as capture, \
                mock.patch.object(qs, "_fetch_direct",
                                  return_value=(self._payload(), None, False, {})), \
                mock.patch.object(qs.browser_cookies, "put") as put, \
                mock.patch.object(qs, "save_cache"):
            self.assertTrue(qs._scrape())
        capture.assert_called_once_with(force=False)
        put.assert_called_once()

    def test_capture_failure_records_error(self):
        with mock.patch.object(qs.browser_cookies, "get", return_value=None), \
                mock.patch.object(qs, "_capture",
                                  side_effect=qs.browser_cookies.LoginRequiredError("未登录")), \
                mock.patch.object(qs, "_record_failure") as fail, \
                mock.patch.object(qs, "save_cache") as save:
            self.assertIsNone(qs._scrape())
        fail.assert_called_once()
        save.assert_not_called()


class RefreshGateTests(unittest.TestCase):
    def setUp(self):
        self.config = {"instances": [
            {"id": "aliyun_coding-1", "type": "aliyun_coding", "enabled": True},
            {"id": "volc-api", "type": "volc_api", "enabled": True},
        ]}

    def test_other_instance_type_does_not_trigger(self):
        self.assertFalse(qs.scrape_on_refresh("volc-api", self.config))

    def test_all_refresh_triggers(self):
        with mock.patch.object(qs, "scrape_once", return_value=True) as once, \
                mock.patch.object(qs.threading, "Thread", _SyncThread):
            self.assertTrue(qs.scrape_on_refresh("all", self.config))
            once.assert_called_once_with(force_capture=True)

    def test_aliyun_instance_triggers(self):
        with mock.patch.object(qs, "scrape_once", return_value=True) as once, \
                mock.patch.object(qs.threading, "Thread", _SyncThread):
            self.assertTrue(qs.scrape_on_refresh("aliyun_coding-1", self.config))
            once.assert_called_once_with(force_capture=True)


class ScraperDueTests(unittest.TestCase):
    def _scraper(self, instances):
        monitor = mock.Mock()
        monitor.cfg = {"instances": instances}
        return qs.QianwenPlanScraper(monitor)

    def test_no_aliyun_instance_never_due(self):
        scraper = self._scraper([{"id": "v", "type": "volc_api", "enabled": True}])
        self.assertFalse(scraper.due())

    def test_fresh_cache_not_due(self):
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        with mock.patch.object(qs, "load_cache",
                               return_value={"fetchedAt": qs.now_ms()}):
            self.assertFalse(scraper.due())

    def test_stale_cache_due_inside_window(self):
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        stale = {"fetchedAt": qs.now_ms() - qs.MAX_AGE_MS - 1000}
        tm_struct = mock.Mock(tm_hour=8)
        with mock.patch.object(qs, "load_cache", return_value=stale), \
                mock.patch.object(qs.time, "localtime", return_value=tm_struct):
            self.assertTrue(scraper.due())

    def test_due_follows_active_card_two_minutes(self):
        # 千问卡的数据来自独立抓取线程：必须复用 scheduler 的卡片档位，
        # 否则 scheduler 每 2 分钟轮询，抓取线程仍按 10 分钟才抓，页面照样滞后。
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        scraper.monitor.refresh_interval.return_value = 120
        stale = {"fetchedAt": qs.now_ms() - 3 * 60_000}
        fresh = {"fetchedAt": qs.now_ms() - 30_000}
        with mock.patch.object(qs, "load_cache", return_value=stale):
            self.assertTrue(scraper.due())
        with mock.patch.object(qs, "load_cache", return_value=fresh):
            self.assertFalse(scraper.due())

    def test_due_follows_main_and_aggregate_tiers(self):
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        main_stale = {"fetchedAt": qs.now_ms() - 7 * 60_000}
        main_fresh = {"fetchedAt": qs.now_ms() - 4 * 60_000}
        scraper.monitor.refresh_interval.return_value = 300
        with mock.patch.object(qs, "load_cache", return_value=main_stale):
            self.assertTrue(scraper.due())
        with mock.patch.object(qs, "load_cache", return_value=main_fresh):
            self.assertFalse(scraper.due())
        agg_stale = {"fetchedAt": qs.now_ms() - 11 * 60_000}
        agg_fresh = {"fetchedAt": qs.now_ms() - 8 * 60_000}
        scraper.monitor.refresh_interval.return_value = 600
        with mock.patch.object(qs, "load_cache", return_value=agg_stale):
            self.assertTrue(scraper.due())
        with mock.patch.object(qs, "load_cache", return_value=agg_fresh):
            self.assertFalse(scraper.due())

    def test_invalid_monitor_interval_falls_back_to_ten_minutes(self):
        # 独立测试/没有 monitor 时不能因为 Mock 返回值不是数字就每次都抓
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        stale = {"fetchedAt": qs.now_ms() - qs.MAX_AGE_MS - 1000}
        fresh = {"fetchedAt": qs.now_ms() - qs.MAX_AGE_MS + 1000}
        with mock.patch.object(qs, "load_cache", return_value=stale):
            self.assertTrue(scraper.due())
        with mock.patch.object(qs, "load_cache", return_value=fresh):
            self.assertFalse(scraper.due())

    def test_stale_cache_is_due_any_hour_when_silent_mode(self):
        # 静默抓取（后台标签页可完成）后不再限制 08:00/20:00 窗口：
        # 任何整点、只要超过 MAX_AGE 就允许刷新，避免页面数据陈旧。
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        stale = {"fetchedAt": qs.now_ms() - qs.MAX_AGE_MS - 1000}
        tm_struct = mock.Mock(tm_hour=15)
        with mock.patch.object(qs, "load_cache", return_value=stale), \
                mock.patch.object(qs.time, "localtime", return_value=tm_struct):
            self.assertTrue(scraper.due())
        # 未超过 MAX_AGE 时仍不重复抓取
        fresh = {"fetchedAt": qs.now_ms() - 1000}
        with mock.patch.object(qs, "load_cache", return_value=fresh), \
                mock.patch.object(qs.time, "localtime", return_value=tm_struct):
            self.assertFalse(scraper.due())

    def test_stale_cache_due_at_night_too(self):
        # 提频后不再有"低打扰时段"限制：凌晨 agent 仍可能在跑，数据同样要新
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        stale = {"fetchedAt": qs.now_ms() - qs.MAX_AGE_MS - 1000}
        tm_struct = mock.Mock(tm_hour=3)
        with mock.patch.object(qs, "load_cache", return_value=stale), \
                mock.patch.object(qs.time, "localtime", return_value=tm_struct):
            self.assertTrue(scraper.due())

    def test_refresh_cadence_is_minutes_not_hours(self):
        # 卡片显示两位小数的月度百分比，实测日间 5 小时能从 55% 涨到 94%：
        # 周期必须是分钟级，否则页面数字严重滞后（用户 2026-12-06 反馈）
        self.assertLessEqual(qs.MAX_AGE_MS, 15 * 60_000)
        self.assertLessEqual(qs.RETRY_MS, 10 * 60_000)
        self.assertLessEqual(qs.CHECK_S, 120)

    def test_monitor_is_refreshed_after_a_failed_scrape(self):
        # 失败时缓存里写了 lastError，卡片要立刻透出"为什么没更新"，
        # 不能等到下一轮 5 分钟轮询才显示。
        scraper = self._scraper([{"id": "a", "type": "aliyun_coding", "enabled": True}])
        scraper._refresh_monitor()
        scraper.monitor.request_refresh.assert_called_once_with("a")


if __name__ == "__main__":
    unittest.main()
