"""千问 AI 平台 Token Plan 适配器：ACS3 签名、官方响应解析、平台缓存渲染（不联网）。"""
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources.aliyun as al  # noqa: E402
import tm.qianwen_scrape as qs  # noqa: E402


class ActivityAttributionTests(unittest.TestCase):
    """「上次调用」归因链：opencode 会话（精确 providerID）→ LiteLLM 网关 → 其他客户端 → cc-switch。"""

    def setUp(self):
        # 直连/Key 反查链路会读本机真实配置与会话日志，单测必须隔离外部数据源。
        for target in ("client_activity_for_host", "subscription_key_activity"):
            patcher = mock.patch.object(al, target, return_value=[])
            patcher.start()
            self.addCleanup(patcher.stop)

    def _opencode_db(self, rows):
        path = os.path.join(tempfile.mkdtemp(), "opencode.db")
        connection = sqlite3.connect(path)
        connection.execute(
            "CREATE TABLE session_message(id TEXT, session_id TEXT, type TEXT, seq INTEGER,"
            " time_created INTEGER, time_updated INTEGER, data TEXT)")
        for time_created, provider, model in rows:
            payload = {"time": {"created": time_created},
                       "model": {"id": model, "providerID": provider}}
            connection.execute(
                "INSERT INTO session_message VALUES(?,?,?,?,?,?,?)",
                (f"msg_{time_created}", "ses_1", "assistant", 1, time_created, time_created,
                 json.dumps(payload)))
        connection.commit()
        connection.close()
        return path

    def test_opencode_session_attributes_by_provider_id(self):
        # 同一模型 ID 也可能属于别的来源：只有 providerID 匹配的才算
        path = self._opencode_db([
            (1796000000000, "kimi-for-coding", "kimi-for-coding"),
            (1796000500000, "qianwenai-token-plan", "deepseek-v4.1-flash-1017"),
            (1796000200000, "qianwenai-token-plan", "glm-5.3"),
        ])
        self.assertEqual(al.opencode_session_activity(path), 1796000500000)

    def test_opencode_session_ignores_user_messages_and_missing_db(self):
        path = self._opencode_db([(1796000000000, "kimi-for-coding", "kimi-for-coding")])
        self.assertIsNone(al.opencode_session_activity(path))
        self.assertIsNone(al.opencode_session_activity(os.path.join(path, "nope", "x.db")))

    def test_ccswitch_activity_only_uses_qianwen_exclusive_models(self):
        self.assertIn("deepseek-v4.1-flash-1017", al.UNIQUE_MODEL_IDS)
        # glm-5.3 与火山 Agent Plan / WorkBuddy 重名，不能用于归因
        self.assertNotIn("glm-5.3", al.UNIQUE_MODEL_IDS)
        self.assertIsNone(al.ccswitch_activity(models=()))

    def test_newest_source_wins_and_source_is_labelled(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=3000), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "gateway_key_activity", return_value=2000), \
                mock.patch.object(al, "ccswitch_activity", return_value=1000):
            activity, source = al.AliyunCodingAdapter._gateway_activity({"options": {}})
        self.assertEqual(activity, 3000)
        self.assertIn("opencode", source)

    def test_codex_session_activity_is_included(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=555) as codex, \
                mock.patch.object(al, "gateway_key_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None):
            activity, source = al.AliyunCodingAdapter._gateway_activity({"options": {}})
        self.assertEqual(activity, 555)
        self.assertIn("Codex", source)
        patterns = codex.call_args.kwargs["host_patterns"]
        self.assertIn("token-plan.*maas.qianwenaiapi.com", patterns)

    def test_direct_client_activity_is_included(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "gateway_key_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None), \
                mock.patch.object(
                    al, "client_activity_for_host",
                    return_value=[(6000, "pi 客户端会话日志（provider 精确匹配）")]) as direct:
            activity, source = al.AliyunCodingAdapter._gateway_activity({"options": {}})
        self.assertEqual(activity, 6000)
        self.assertIn("pi", source)
        direct.assert_called_once_with(al.ALIYUN_PLAN_HOSTS)

    def test_subscription_key_reverse_lookup_is_included(self):
        instance = {"options": {}, "credentials": {"plan_key": "sk-sp-test"}}
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "gateway_key_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None), \
                mock.patch.object(
                    al, "subscription_key_activity",
                    return_value=[(7000, "Kimi Code 会话日志 usage.record")]) as keyed:
            activity, source = al.AliyunCodingAdapter._gateway_activity(instance)
        self.assertEqual(activity, 7000)
        self.assertIn("Kimi Code", source)
        keyed.assert_called_once_with("sk-sp-test", host_patterns=al.ALIYUN_PLAN_HOSTS)

    def test_plan_hosts_match_real_platform_hosts_exclude_payg(self):
        import sources as src
        for url in ("https://token-plan.maas.qianwenaiapi.com/apps/anthropic/v1",
                    "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic",
                    "https://coding.dashscope.aliyuncs.com/apps/anthropic"):
            self.assertTrue(src._url_matches(url, al.ALIYUN_PLAN_HOSTS), url)
        for url in ("https://dashscope.aliyuncs.com/compatible-mode/v1",
                    "https://coding.dashscope.aliyuncs.com.evil.invalid/v1"):
            # 后者 host 不匹配（按 hostname 全等/通配匹配，不做子串）
            self.assertFalse(src._url_matches(url, al.ALIYUN_PLAN_HOSTS), url)

    def test_falls_through_to_ccswitch_when_others_empty(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "gateway_key_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=4242):
            activity, source = al.AliyunCodingAdapter._gateway_activity({"options": {}})
        self.assertEqual(activity, 4242)
        self.assertIn("cc-switch", source)

    def test_no_activity_source_yields_no_extras(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "gateway_key_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None):
            self.assertEqual(al.AliyunCodingAdapter._activity_extras({"options": {}}), {})


class Acs3SignTests(unittest.TestCase):
    def test_signed_headers_are_sorted_and_complete(self):
        url, headers = al.sign_stats_request(al.DEFAULT_ENDPOINT, "ak-test", "sk-test")
        auth = headers["Authorization"]
        match = re.match(
            r"ACS3-HMAC-SHA256 Credential=ak-test,SignedHeaders=([^,]+),Signature=([0-9a-f]{64})",
            auth)
        self.assertIsNotNone(match, auth)
        self.assertEqual(
            match.group(1),
            "host;x-acs-action;x-acs-content-sha256;x-acs-date;x-acs-signature-nonce;x-acs-version")
        self.assertTrue(url.startswith(al.DEFAULT_ENDPOINT + al.STATS_PATH))
        self.assertNotIn("host", headers)   # host 头由 HTTP 客户端按 URL 附加

    def test_signature_is_deterministic_for_fixed_inputs(self):
        headers = {
            "host": "modelstudio.cn-beijing.aliyuncs.com",
            "x-acs-action": al.ACS_ACTION,
            "x-acs-version": al.ACS_VERSION,
            "x-acs-date": "2026-11-29T00:00:00Z",
            "x-acs-signature-nonce": "nonce-1",
            "x-acs-content-sha256": al.EMPTY_BODY_SHA256,
        }
        first = al.acs3_sign("GET", al.STATS_PATH, "", headers, "ak", "sk")
        second = al.acs3_sign("GET", al.STATS_PATH, "", headers, "ak", "sk")
        self.assertEqual(first, second)
        self.assertIn("Credential=ak,", first)
        # 签名对 Secret 敏感
        other = al.acs3_sign("GET", al.STATS_PATH, "", headers, "ak", "sk-other")
        self.assertNotEqual(first.split("Signature=")[1], other.split("Signature=")[1])


def _payload():
    return {
        "Success": True,
        "Data": {
            "SubscriptionStartTime": 1764000000000,
            "SubscriptionEndTime": 1795536000000,
            "Items": [
                {"SeatType": "pro", "SeatRefreshTime": 1764600000000,
                 "TotalSeats": 1, "AssignedSeats": 1,
                 "SeatCredits": 60000, "SeatRemainingCredits": 15000},
            ],
        },
    }


def _envelope(payload):
    """模拟真实网关三层信封（2026-11-30 cs-data 实测）。"""
    return {"code": "200", "successResponse": True,
            "data": {"DataV2": {"success": True,
                                "data": {"code": "SUCCESS", "success": True,
                                         "data": payload, "msg": "Success."}},
                     "httpStatusCode": "200", "successResponse": True}}


def _qianwen_cache(fetched_at=None, **over):
    """真实响应形状：Essential 套餐（只有月额度，quota-config 按 specCode 分键）。"""
    cache = {
        "fetchedAt": fetched_at if fetched_at is not None else al.now_ms(),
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


class AliyunFetchTests(unittest.TestCase):
    def _fetch(self, data, credentials=None, cache=None, gateway=None):
        adapter = al.AliyunCodingAdapter()
        inst = {"id": "t", "type": "aliyun_coding",
                "credentials": credentials if credentials is not None
                else {"access_key": "ak", "secret_key": "sk"},
                "options": {}}
        with mock.patch.object(al, "http_json", return_value=(data, "{}")), \
                mock.patch.object(al, "gateway_key_activity", return_value=gateway), \
                mock.patch.object(al, "client_activity_for_host", return_value=[]), \
                mock.patch.object(al, "subscription_key_activity", return_value=[]), \
                mock.patch.object(al.qianwen_scrape, "load_cache", return_value=cache):
            return adapter.fetch(inst)

    def test_windows_from_seat_items(self):
        result = self._fetch(_payload())
        self.assertTrue(result.ok)
        self.assertEqual(len(result.windows), 1)
        win = result.windows[0]
        self.assertEqual(win["label"], "Pro 套餐")
        self.assertEqual(win["limit"], 60000)
        self.assertEqual(win["remaining"], 15000)
        self.assertEqual(win["used"], 45000)   # 总量 − 本周期剩余
        self.assertEqual(win["resetAt"], 1764600000000)
        self.assertEqual(result.extras["planPeriod"]["endsAt"], 1795536000000)

    def test_success_attaches_gateway_activity(self):
        # 隔离本机真实数据源，只验证网关路径（否则本机 opencode/codex 库会提供更新的时间）
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None):
            result = self._fetch(_payload(), gateway=12345)
        self.assertEqual(result.extras["lastActivityAt"], 12345)
        self.assertIn("Gateway", result.extras["activitySource"])

    def test_no_items_is_unsubscribed_not_error(self):
        result = self._fetch({"Success": True, "Data": {"Items": []}})
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "unsubscribed")

    def test_bare_success_without_data_points_to_platform_account(self):
        # 裸 {"Success": true}：AK 有效但该阿里云账号名下无席位——
        # 典型场景是套餐购自千问 AI 平台账号（未绑定此阿里云账号）。
        result = self._fetch({"Success": True})
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "unsubscribed")
        self.assertIn("千问", result.extras["apiNotice"])
        self.assertIn("绑定", result.extras["apiNotice"])

    def test_failure_carries_code_and_hint(self):
        result = self._fetch({"Success": False, "Code": "InvalidAccessKeyId.NotFound",
                              "Message": "Key not found"})
        self.assertFalse(result.ok)
        self.assertIn("Key not found", result.error)
        self.assertIn("AccessKey ID 不存在", result.error)

    def test_plan_key_only_is_partial_awaiting_platform_sync(self):
        # sk-sp- 只随套餐发放：有 Key 即判定有订阅，状态为「待同步」而非未配置
        result = self._fetch(_payload(), credentials={"plan_key": "sk-sp-test"})
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "partial")
        self.assertEqual(result.windows, [])
        self.assertTrue(result.extras["subscriptionUnknown"])
        self.assertIn("千问", result.extras["apiNotice"])

    def test_plan_key_only_keeps_gateway_last_call(self):
        with mock.patch.object(al, "opencode_session_activity", return_value=None), \
                mock.patch.object(al, "codex_session_activity", return_value=None), \
                mock.patch.object(al, "ccswitch_activity", return_value=None):
            result = self._fetch(_payload(), credentials={"plan_key": "sk-sp-test"},
                                 gateway=987654)
        self.assertEqual(result.extras["lastActivityAt"], 987654)
        self.assertNotIn("windows", result.extras)

    def test_no_credentials_is_unconfigured_with_actionable_notice(self):
        result = self._fetch(_payload(), credentials={})
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "unconfigured")
        self.assertIn("sk-sp-", result.extras["apiNotice"])
        self.assertIn("千问", result.extras["apiNotice"])

    # ---- 千问平台抓取缓存路径 ------------------------------------------------

    def test_qianwen_cache_renders_official_percentage_windows(self):
        result = self._fetch({"Success": True}, cache=_qianwen_cache())
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "ok")
        labels = [w["label"] for w in result.windows]
        # 平台 usage 接口只返回月度百分比：5 小时档没有用量数据，不得显示占位窗口
        self.assertEqual(labels, ["本月"])
        month = result.windows[0]
        self.assertEqual(month["percent"], 0.01)     # 平台官方百分比（0.009 保留两位）
        self.assertEqual(month["limit"], 45000)      # quota-config 按 specCode=essential 选出
        self.assertEqual(month["used"], 4.05)
        self.assertEqual(month["resetAt"], 1798646400000)
        self.assertEqual(result.extras["planPeriod"]["endsAt"], 1798646400000)
        self.assertEqual(result.extras["planSpec"], "Essential 套餐")
        self.assertEqual(result.extras["remainingDays"], 30.0)
        self.assertFalse(result.extras["autoRenew"])
        self.assertEqual(result.extras["snapshotBrowser"], "Edge")
        self.assertIn("千问", result.extras["snapshotSource"])
        self.assertNotIn("snapshotStale", result.extras)

    def test_month_window_carries_remaining_percent_and_short_label(self):
        # 平台网页端展示「剩余量 99.2%」，而已用比例可能小到 0.00x%；
        # 必须同时给出精确剩余百分比与 4em 标签列能放下的短名。
        result = self._fetch({"Success": True}, cache=_qianwen_cache())
        month = result.windows[0]
        self.assertAlmostEqual(month["remainingPercent"], 99.991, places=3)
        self.assertEqual(month["shortLabel"], "本月")
        self.assertEqual(month["label"], "本月")

    def test_remaining_percent_matches_platform_rounding(self):
        # 已用 0.96% → 网页端「剩余 99.0%」（一位小数），不是"已用 1%"
        cache = _qianwen_cache()
        usage_data = cache["usage"]["data"]["DataV2"]["data"]["data"]
        usage_data["per1MonthPercentage"] = 0.0096
        result = self._fetch({"Success": True}, cache=cache)
        month = result.windows[0]
        self.assertAlmostEqual(month["percent"], 0.96, places=2)
        self.assertAlmostEqual(month["remainingPercent"], 99.04, places=2)

    def test_five_hour_window_only_when_platform_reports_usage(self):
        # 平台若将来返回 per5HourPercentage，5 小时窗口才应出现（不丢能力）
        cache = _qianwen_cache()
        usage_data = cache["usage"]["data"]["DataV2"]["data"]["data"]
        usage_data["per5HourPercentage"] = 0.25
        usage_data["per5HourResetTime"] = 1796100000000
        result = self._fetch({"Success": True}, cache=cache)
        labels = [w["label"] for w in result.windows]
        self.assertIn("5小时", labels)
        five = next(w for w in result.windows if w["label"] == "5小时")
        self.assertEqual(five["limit"], 1800)
        self.assertEqual(five["percent"], 25.0)
        self.assertEqual(five["used"], 450.0)

    def test_qianwen_cache_wins_over_empty_official_account(self):
        # AccessKey 名下无席位（订阅在平台侧）时，平台缓存数据优先展示
        result = self._fetch({"Success": True}, cache=_qianwen_cache())
        self.assertTrue(result.ok)
        self.assertTrue(result.windows)
        self.assertNotEqual(result.status, "unsubscribed")

    def test_stale_qianwen_cache_is_flagged(self):
        stale = _qianwen_cache(fetched_at=al.now_ms() - qs.STALE_MS - 1000)
        result = self._fetch({"Success": True}, cache=stale)
        self.assertTrue(result.extras["snapshotStale"])

    def test_platform_says_no_subscription_is_unsubscribed(self):
        cache = _qianwen_cache(subscription=_envelope(
            {"status": "none", "hasSubscription": False}))
        result = self._fetch({"Success": True}, cache=cache)
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "unsubscribed")
        self.assertIn("千问", result.extras["apiNotice"])

    def test_scrape_failure_notice_surfaces_in_fallback(self):
        cache = {"lastError": "千问 AI 平台登录态失效", "lastTryAt": 1}
        result = self._fetch({"Success": True},
                             credentials={"plan_key": "sk-sp-test"}, cache=cache)
        self.assertEqual(result.status, "partial")
        self.assertIn("登录态失效", result.extras["apiNotice"])


if __name__ == "__main__":
    unittest.main()
