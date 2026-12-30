"""MiniMax 适配器：信封判定、百分比口径、毫秒时间戳与不限量窗口（不联网）。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources.minimax as mm  # noqa: E402
import sources.litellm_activity as la  # noqa: E402


def remains_payload(interval_remaining=81, weekly_remaining=95,
                    interval_status=1, weekly_status=1):
    """真实 payload 形状（GET /v1/token_plan/remains 精简版）。

    保留三个容易踩空的特征：数据在 model_remains[]、一个分类一条记录、
    计数都是 0 而剩余百分比另有其值。
    """
    return {
        "model_remains": [
            {
                "start_time": 1792681200000, "end_time": 1792699200000,
                "remains_time": 4587190,
                "current_interval_total_count": 0, "current_interval_usage_count": 0,
                "model_name": "general",
                "current_weekly_total_count": 0, "current_weekly_usage_count": 0,
                "weekly_start_time": 1792368000000, "weekly_end_time": 1792972800000,
                "current_interval_status": interval_status,
                "current_interval_remaining_percent": interval_remaining,
                "current_weekly_status": weekly_status,
                "current_weekly_remaining_percent": weekly_remaining,
            },
            {
                "start_time": 1792627200000, "end_time": 1792713600000,
                "current_interval_total_count": 3, "current_interval_usage_count": 0,
                "model_name": "video",
                "current_weekly_total_count": 21, "current_weekly_usage_count": 0,
                "current_interval_status": 3, "current_interval_remaining_percent": 100,
                "current_weekly_status": 3, "current_weekly_remaining_percent": 100,
            },
        ],
        "base_resp": {"status_code": 0, "status_msg": "success"},
    }


class EnvelopeTests(unittest.TestCase):
    """HTTP 200 也可能是失败：真实状态在 base_resp.status_code。"""

    def test_success_passes(self):
        mm._check_envelope(remains_payload())

    def test_failed_envelope_raises(self):
        data = {"base_resp": {"status_code": 1004, "status_msg": "not authorized"}}
        with self.assertRaises(mm.MiniMaxAuthError) as ctx:
            mm._check_envelope(data)
        self.assertIn("not authorized", str(ctx.exception))
        self.assertEqual(ctx.exception.status, "unsubscribed")

    def test_missing_envelope_is_an_error_not_a_silent_success(self):
        with self.assertRaises(RuntimeError):
            mm._check_envelope({"model_remains": []})
        with self.assertRaises(RuntimeError):
            mm._check_envelope({"base_resp": None})

    def test_envelope_without_code_makes_no_claim(self):
        mm._check_envelope({"base_resp": {}})


class PercentSemanticsTests(unittest.TestCase):
    """已用% = 100 - 剩余%；计数为 0 时不能相除。"""

    def test_uses_remaining_percent_not_the_zero_counters(self):
        windows, _unlimited, _categories = mm.parse_remains(remains_payload())
        general = next(w for w in windows if w["key"] == "general_interval")
        self.assertEqual(general["percent"], 19.0, "81% 剩余 = 19% 已用")
        self.assertEqual(general["reset_at"], 1792699200000)

    def test_unlimited_windows_are_not_drawn_as_zero_percent(self):
        windows, unlimited, categories = mm.parse_remains(remains_payload())
        keys = [w["key"] for w in windows]
        # video 两个窗口都是 status=3（不限量）：不进窗口列表，否则会被画成 0%
        self.assertNotIn("video_interval", keys)
        self.assertNotIn("video_weekly", keys)
        self.assertIn(("video", "5小时"), unlimited)
        self.assertIn(("video", "7天"), unlimited)
        # general 的周窗口 status=1（有额度），要留在列表里
        self.assertIn("general_weekly", keys)
        self.assertEqual(categories, ["general", "video"])

    def test_status_three_on_general_weekly_is_unlimited(self):
        windows, unlimited, _ = mm.parse_remains(remains_payload(weekly_status=3))
        self.assertNotIn("general_weekly", [w["key"] for w in windows])
        self.assertIn(("general", "7天"), unlimited)

    def test_remaining_out_of_range_is_clamped(self):
        payload = remains_payload(interval_remaining=-20)
        payload["model_remains"][0]["current_weekly_remaining_percent"] = 140
        windows, _unlimited, _ = mm.parse_remains(payload)
        interval = next(w for w in windows if w["key"] == "general_interval")
        weekly = next(w for w in windows if w["key"] == "general_weekly")
        self.assertEqual(interval["percent"], 100.0, "剩余为负 = 已用封顶 100%")
        self.assertEqual(weekly["percent"], 0.0, "剩余超 100 不产生负值")

    def test_window_order_and_labels(self):
        windows, _unlimited, categories = mm.parse_remains(remains_payload())
        ordered = mm.order_windows(windows, categories)
        self.assertEqual(ordered[0]["key"], "general_interval", "环形主图取最短周期")
        # 主分类不前缀：次要窗口标签列是定宽的，"文本 5小时"会被截成"文本 5..."
        self.assertEqual(ordered[0]["label"], "5小时")
        self.assertEqual(ordered[1]["label"], "7天")

    def test_non_primary_category_keeps_prefix(self):
        payload = remains_payload()
        payload["model_remains"][1]["current_interval_status"] = 1
        payload["model_remains"][1]["current_interval_remaining_percent"] = 40
        windows, _unlimited, categories = mm.parse_remains(payload)
        ordered = mm.order_windows(windows, categories)
        video = next(w for w in ordered if w["model"] == "video")
        self.assertEqual(video["label"], "视频 5小时", "非主分类要加前缀，否则分不清是谁的窗口")

    def test_single_category_keeps_plain_label(self):
        payload = remains_payload()
        payload["model_remains"] = payload["model_remains"][:1]
        windows, _unlimited, categories = mm.parse_remains(payload)
        ordered = mm.order_windows(windows, categories)
        self.assertEqual(ordered[0]["label"], "5小时")

    def test_window_structure_uses_percent_unit(self):
        windows, _unlimited, categories = mm.parse_remains(remains_payload())
        built = mm.build_windows(mm.order_windows(windows, categories))
        first = built[0]
        self.assertEqual(first["unit"], "%")
        self.assertEqual(first["percent"], 19.0)
        self.assertEqual(first["remaining"], 81.0)
        self.assertEqual(first["resetAt"], 1792699200000, "毫秒时间戳不被当秒")


class CreditsTests(unittest.TestCase):
    """积分在会员响应的顶层字段里（data 为空对象）。"""

    def test_credits_from_top_level_membership(self):
        membership = {
            "token_plan_tier": "Starter",
            "token_plan_expires_at": 1804003200000,
            "opcredit_balance": 8000,
            "op_credit_summary": {"total_remaining_amount": "8400",
                                  "purchased_remaining_amount": "8000",
                                  "free_remaining_amount": "400"},
            "data": {},
        }
        credits = mm._credits(membership)
        self.assertEqual(credits["total"], 8400.0)
        self.assertEqual(credits["purchased"], 8000.0)
        self.assertEqual(credits["free"], 400.0)

    def test_credits_fall_back_to_balance(self):
        credits = mm._credits({"opcredit_balance": 8000})
        self.assertEqual(credits["total"], 8000.0)
        self.assertIsNone(credits["free"])


class ProviderTests(unittest.TestCase):
    """开放平台按量余额：available_amount + 现金/代金券明细。"""

    def setUp(self):
        patcher = mock.patch.object(mm, "gateway_key_activity", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _instance(self, api_key="key-123"):
        return {"id": "minimax-api", "type": "minimax_provider", "name": "MiniMax 开放平台",
                "group": "api", "enabled": True, "interval": 300,
                "credentials": {"api_key": api_key},
                "options": {"region": "cn", "currency": "auto"}}

    def test_missing_key_is_unconfigured_not_error(self):
        result = mm.MinimaxProviderAdapter().fetch(self._instance(api_key=""))
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unconfigured")

    def test_parses_available_amount_and_detail(self):
        payload = {"base_resp": {"status_code": 0, "status_msg": "success"},
                   "available_amount": "12.50", "cash_balance": "10.00",
                   "voucher_balance": "2.50"}
        with mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxProviderAdapter().fetch(self._instance())
        self.assertTrue(result.ok)
        balance = result.balances[0]
        self.assertEqual(balance["label"], "可用余额")
        self.assertEqual(balance["amount"], 12.5)
        self.assertEqual(balance["currency"], "CNY")
        self.assertEqual([d["label"] for d in balance["detail"]], ["现金", "代金券"])

    def test_rejected_key_becomes_terminal_state(self):
        payload = {"base_resp": {"status_code": 1004, "status_msg": "not authorized"}}
        with mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxProviderAdapter().fetch(self._instance())
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unsubscribed")


class CodeAdapterTests(unittest.TestCase):
    """取数优先级：订阅 Key 优先（稳定凭据），本机登录态只做兜底。"""

    def setUp(self):
        # 会员信息有进程级缓存，清掉免得测试之间互相污染
        mm._MEMBERSHIP_CACHE.clear()
        # 隔离本机 LiteLLM PostgreSQL（避免测试读到真实网关数据/耗时）
        patcher = mock.patch.object(mm, "gateway_activity", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)
        # 积分缓存落盘路径改到临时目录，避免读到/写到真实 data/ 目录
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cache = os.path.join(tmp.name, "minimax_credits.json")
        cache_patcher = mock.patch.object(mm, "CREDITS_CACHE_PATH", cache)
        cache_patcher.start()
        self.addCleanup(cache_patcher.stop)

    def _instance(self, subscription_key=""):
        return {"id": "minimax-code", "type": "minimax_code", "name": "MiniMax Code",
                "group": "plan", "enabled": True, "interval": 300,
                "credentials": {"subscription_key": subscription_key},
                "options": {"region": "cn"}}

    def test_unconfigured_without_local_login_and_without_key(self):
        with mock.patch.object(mm, "local_auth_path", return_value=None):
            result = mm.MinimaxCodeAdapter().fetch(self._instance())
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unconfigured")

    def test_subscription_key_path_uses_official_endpoint(self):
        payload = remains_payload()
        seen = {}

        def fake_http(method, url, **kwargs):
            seen["url"] = url
            seen["headers"] = kwargs.get("headers")
            return payload, json.dumps(payload)

        with mock.patch.object(mm, "http_json", side_effect=fake_http), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}):
            result = mm.MinimaxCodeAdapter().fetch(self._instance(subscription_key="sub-key"))
        self.assertTrue(result.ok, result.error)
        self.assertIn("/v1/token_plan/remains", seen["url"])
        self.assertEqual(seen["headers"]["Authorization"], "Bearer sub-key")
        self.assertEqual(result.windows[0]["percent"], 19.0)
        self.assertEqual(result.extras["source"], "订阅 Key")

    def test_subscription_key_wins_over_local_login(self):
        """Key 有效时不碰本机登录态：避免每次轮询都依赖会过期的 OAuth token。"""
        payload = remains_payload()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "local_token", return_value="oauth-token"), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_fetch_local_quota") as local_quota, \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}), \
                mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxCodeAdapter().fetch(self._instance(subscription_key="sub-key"))
        self.assertTrue(result.ok, result.error)
        local_quota.assert_not_called()
        self.assertEqual(result.extras["source"], "订阅 Key")

    def test_falls_back_to_local_login_when_key_is_rejected(self):
        payload = remains_payload()
        rejected = {"base_resp": {"status_code": 1004, "status_msg": "not authorized"}}

        def fake_http(method, url, **kwargs):
            if "token_plan/remains" in url:
                return rejected, json.dumps(rejected)
            return payload, json.dumps(payload)

        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "local_token", return_value="oauth-token"), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_context", return_value={
                    "token": "oauth-token", "user_id": "42", "workspace_id": 0,
                    "op_group_id": "g1", "tier": "Starter"}), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}), \
                mock.patch.object(mm, "http_json", side_effect=fake_http):
            result = mm.MinimaxCodeAdapter().fetch(self._instance(subscription_key="bad-key"))
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.extras["source"], "本机 MiniMax Code 登录态")

    def test_local_login_path_used_when_no_key(self):
        payload = remains_payload()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "local_token", return_value="oauth-token"), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_context", return_value={
                    "token": "oauth-token", "user_id": "42", "workspace_id": 0,
                    "op_group_id": "g1", "tier": "Starter"}), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}), \
                mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxCodeAdapter().fetch(self._instance())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.extras["source"], "本机 MiniMax Code 登录态")

    def test_membership_adds_tier_credits_and_period(self):
        payload = remains_payload()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "local_token", return_value="oauth-token"), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_context", return_value={
                    "token": "oauth-token", "user_id": "42", "workspace_id": 0,
                    "op_group_id": "g1", "tier": "Starter"}), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={
                    "plan": "Starter", "planPeriod": {"endsAt": 1804003200000},
                    "credits": {"total": 8400.0, "purchased": 8000.0, "free": 400.0}}), \
                mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxCodeAdapter().fetch(self._instance())
        self.assertEqual(result.extras["plan"], "Starter")
        self.assertEqual(result.extras["planPeriod"]["endsAt"], 1804003200000)
        self.assertEqual(result.balances[0]["amount"], 8400.0)
        self.assertEqual(result.balances[0]["currency"], "积分")

    def test_membership_failure_does_not_break_quota(self):
        """会员信息（私有接口）挂掉时，额度窗口照常显示。"""
        payload = remains_payload()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "local_token", return_value="oauth-token"), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_context", return_value={
                    "token": "oauth-token", "user_id": "42", "workspace_id": 0,
                    "op_group_id": "g1", "tier": "Starter"}), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", side_effect=RuntimeError("boom")), \
                mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))):
            result = mm.MinimaxCodeAdapter().fetch(self._instance())
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.windows[0]["percent"], 19.0)
        self.assertEqual(result.balances, [])

    def test_membership_is_cached_between_polls(self):
        """会员信息不该每轮都打四个请求：一轮轮询的延迟会被拖到两秒。"""
        adapter = mm.MinimaxCodeAdapter()
        with mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership",
                               return_value={"plan": "Starter"}) as local:
            adapter._membership_extras("cn")
            adapter._membership_extras("cn")
            adapter._membership_extras("cn")
        self.assertEqual(local.call_count, 1, "命中缓存就不该再请求")

    def test_membership_failure_falls_back_to_last_credits(self):
        """本机登录态失效/接口失败时，积分继续显示上次成功值并标注同步时间。"""
        adapter = mm.MinimaxCodeAdapter()
        fresh = {
            "plan": "Starter", "planPeriod": {"endsAt": 1804003200000},
            "credits": {"total": 8400.0, "purchased": 8000.0, "free": 400.0},
        }
        with mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value=fresh):
            first = adapter._membership_extras("cn", self._instance())
        self.assertEqual(first["credits"]["total"], 8400.0)
        self.assertNotIn("creditsStale", first)
        with open(mm.CREDITS_CACHE_PATH, encoding="utf-8") as fh:
            saved = json.load(fh)
        self.assertEqual(saved["cn"]["credits"]["total"], 8400.0)
        self.assertIsInstance(saved["cn"]["fetchedAt"], int)

        mm._MEMBERSHIP_CACHE.clear()
        with mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}):
            stale = adapter._membership_extras("cn", self._instance())
        self.assertEqual(stale["credits"]["total"], 8400.0)
        self.assertTrue(stale["creditsStale"])
        self.assertEqual(stale["creditsFetchedAt"], saved["cn"]["fetchedAt"])
        # 过期缓存用短 TTL（5 分钟），下一轮继续重试刷新，不会把旧值锁 30 分钟
        entry = mm._MEMBERSHIP_CACHE._entries["minimax-code:cn"]
        self.assertEqual(entry["ttl"], mm.MEMBERSHIP_FAIL_TTL_MS)

    def test_fetch_keeps_showing_stale_credits_with_marker(self):
        payload = remains_payload()
        with mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={
                "credits": {"total": 8400.0, "purchased": 8000.0, "free": 400.0}}):
            mm.MinimaxCodeAdapter()._membership_extras("cn", self._instance())
        mm._MEMBERSHIP_CACHE.clear()
        with mock.patch.object(mm, "http_json", return_value=(payload, json.dumps(payload))), \
                mock.patch.object(mm.MinimaxCodeAdapter, "_local_membership", return_value={}):
            result = mm.MinimaxCodeAdapter().fetch(self._instance(subscription_key="sub-key"))
        self.assertTrue(result.ok, result.error)
        self.assertEqual(result.balances[0]["amount"], 8400.0)
        self.assertTrue(result.balances[0]["stale"])
        self.assertIsInstance(result.balances[0]["fetchedAt"], int)
        self.assertTrue(result.extras["creditsStale"])

    def test_signed_request_headers_are_stable(self):
        captured = {}

        def fake_http(method, url, **kwargs):
            captured["url"] = url
            captured["headers"] = kwargs.get("headers")
            return {"base_resp": {"status_code": 0}}, "{}"

        with mock.patch.object(mm, "http_json", side_effect=fake_http):
            mm._agent_request("GET", "/v1/api/user/info", "tok", "cn", "42")
        headers = captured["headers"]
        self.assertEqual(headers["Authorization"], "Bearer tok")
        self.assertIn("x-signature", headers)
        self.assertIn("yy", headers)
        self.assertIn("device_platform=mcode", captured["url"])

    def test_encode_uri_component_matches_js(self):
        # JS 的 encodeURIComponent 不转义 !~*'()，默认 quote() 会转义 → 签名对不上
        self.assertEqual(mm._encode_uri_component("a!~*'()b"), "a!~*'()b")
        self.assertEqual(mm._encode_uri_component("/a?b=c&d=e"), "%2Fa%3Fb%3Dc%26d%3De")


class OAuthRefreshTests(unittest.TestCase):
    """本机 MiniMax Code OAuth 过期时用 refresh token 续期并原子写回。"""

    FIXED_NOW = 1_800_000_000_000

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = os.path.join(tmp.name, "mcode-public")
        os.makedirs(self.dir)
        self.auth_path = os.path.join(self.dir, "auth.json")
        self.state_path = os.path.join(self.dir, "auth-state.json")
        self._write_auth(expires_at=self.FIXED_NOW - 1000)

    def _write_auth(self, expires_at):
        record = {
            "schemaVersion": 1, "accessToken": "old-access", "refreshToken": "old-refresh",
            "tokenType": "Bearer", "clientId": "mcode-public", "scopes": ["agent.default"],
            "audience": "agent-backend", "expiresAtMs": expires_at,
            "generation": 42, "loginEpoch": "epoch-1",
        }
        payload = {"schemaVersion": 1, "records": {"record-key": record}}
        with open(self.auth_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        with open(self.state_path, "w", encoding="utf-8") as fh:
            json.dump({"schemaVersion": 2, "status": "authenticated", "clientId": "mcode-public",
                       "generation": 42, "expiresAtMs": expires_at}, fh)

    def test_expired_token_refreshes_and_persists_rotated_tokens(self):
        captured = {}

        def fake_http(method, url, **kwargs):
            captured["method"] = method
            captured["url"] = url
            captured["body"] = kwargs["body"].decode("utf-8")
            return {
                "access_token": "new-access", "refresh_token": "new-refresh",
                "token_type": "Bearer", "expires_in": 43200, "scope": "agent.default",
            }, "{}"

        with mock.patch.object(mm, "local_auth_path", return_value=self.auth_path), \
                mock.patch.object(mm, "now_ms", return_value=self.FIXED_NOW), \
                mock.patch.object(mm, "http_json", side_effect=fake_http):
            token = mm.local_token("cn", refresh=True)

        self.assertEqual(token, "new-access")
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["url"], "https://account.minimax.cn/oauth2/token")
        for piece in ("grant_type=refresh_token", "refresh_token=old-refresh",
                      "client_id=mcode-public", "scope=agent.default", "audience=agent-backend"):
            self.assertIn(piece, captured["body"])
        with open(self.auth_path, encoding="utf-8") as fh:
            saved = json.load(fh)["records"]["record-key"]
        self.assertEqual(saved["accessToken"], "new-access")
        self.assertEqual(saved["refreshToken"], "new-refresh")
        self.assertEqual(saved["expiresAtMs"], self.FIXED_NOW + 43200 * 1000)
        self.assertEqual(saved["generation"], 42)
        self.assertEqual(saved["loginEpoch"], "epoch-1")
        with open(self.state_path, encoding="utf-8") as fh:
            state = json.load(fh)
        self.assertEqual(state["expiresAtMs"], self.FIXED_NOW + 43200 * 1000)
        self.assertFalse(os.path.exists(self.auth_path + mm.AUTH_LOCK_DIR_SUFFIX))

    def test_valid_token_does_not_trigger_refresh(self):
        self._write_auth(expires_at=self.FIXED_NOW + 60 * 60_000)
        with mock.patch.object(mm, "local_auth_path", return_value=self.auth_path), \
                mock.patch.object(mm, "now_ms", return_value=self.FIXED_NOW), \
                mock.patch.object(mm, "http_json") as http:
            token = mm.local_token("cn", refresh=True)
        self.assertEqual(token, "old-access")
        http.assert_not_called()

    def test_refresh_failure_keeps_files_and_returns_old_token(self):
        with open(self.auth_path, "rb") as fh:
            before_auth = fh.read()
        with open(self.state_path, "rb") as fh:
            before_state = fh.read()
        with mock.patch.object(mm, "local_auth_path", return_value=self.auth_path), \
                mock.patch.object(mm, "now_ms", return_value=self.FIXED_NOW), \
                mock.patch.object(mm, "http_json", side_effect=OSError("offline")):
            token = mm.local_token("cn", refresh=True)
        self.assertEqual(token, "old-access")
        with open(self.auth_path, "rb") as fh:
            self.assertEqual(fh.read(), before_auth)
        with open(self.state_path, "rb") as fh:
            self.assertEqual(fh.read(), before_state)
        self.assertFalse(os.path.exists(self.auth_path + mm.AUTH_LOCK_DIR_SUFFIX))

    def test_busy_lock_does_not_call_refresh_endpoint(self):
        lock_dir = self.auth_path + mm.AUTH_LOCK_DIR_SUFFIX
        os.mkdir(lock_dir)
        self.addCleanup(lambda: os.path.isdir(lock_dir) and os.rmdir(lock_dir))
        with mock.patch.object(mm, "local_auth_path", return_value=self.auth_path), \
                mock.patch.object(mm, "now_ms", return_value=self.FIXED_NOW), \
                mock.patch.object(mm, "AUTH_LOCK_WAIT_S", 0.05), \
                mock.patch.object(mm, "http_json") as http:
            token = mm.local_token("cn", refresh=True)
        self.assertEqual(token, "old-access")
        http.assert_not_called()


class LiteLLMAttributionTests(unittest.TestCase):
    def test_minimax_direct_hosts_map_to_provider(self):
        for host in ("api.minimaxi.com", "api.minimax.io"):
            self.assertEqual(la.source_of(f"https://{host}/v1/chat/completions"),
                             "minimax_provider")

    def test_minimax_plan_endpoint_maps_to_code(self):
        # M Plan 套餐部署走 Anthropic 协议路径（models.yaml: source=minimax-code）
        for url in ("https://api.minimaxi.com/anthropic/v1/messages",
                    "https://api.minimax.io/anthropic/v1/messages",
                    "https://api.minimax.cn/anthropic/v1/messages"):
            self.assertEqual(la.source_of(url), "minimax_code", url)

    def test_openrouter_host_is_not_minimax(self):
        self.assertIsNone(la.source_of("https://openrouter.ai/api/v1"))


if __name__ == "__main__":
    unittest.main()
