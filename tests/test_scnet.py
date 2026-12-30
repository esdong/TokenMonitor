# -*- coding: utf-8 -*-
"""SCNet 控制台数据适配器单元测试（缓存解析 → 窗口/展示 → 账号隔离）。"""
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import tm.scnet_scrape as scnet_scrape
from sources import percent_pool, scnet
from tm.scheduler import display_view

NOW = 1_796_800_000_000


def _expire_in(days):
    """相对当前时间生成到期时刻，避免测试依赖固定日期（真实 now_ms 比较）。"""
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")


def _plan_cache(instances=None, catalog=None, fetched_at=NOW, last_error=None):
    return {"fetchedAt": fetched_at, "source": "cookie-direct", "browser": "Edge",
            "instances": instances if instances is not None else [
                {"resourceAccountId": "1", "resourceId": "TP-Event-022",
                 "name": "DeepSeek-V4.1-Flash-1017立减5千元", "status": "enable",
                 "totalDays": 32, "usedAmount": 4656.186, "totalAmount": 50000,
                 "unit": "CREDITS", "minValidTime": "2026-12-09 12:04:11",
                 "maxExpireTime": "2027-01-09 23:59:59"}],
            "catalog": catalog if catalog is not None else [
                {"code": "TP-Event-022", "models": "DeepSeek-V4.1-Flash-1017-Event",
                 "request": [{"time": 1, "unit": "month", "limit": 50000}]}],
            "lastError": last_error}


def _api_cache(resources=None, fetched_at=NOW, last_error=None):
    return {"fetchedAt": fetched_at, "source": "cookie-direct", "browser": "Edge",
            "resources": resources if resources is not None else [
                {"resourceId": "GLM-5.3-Flash", "purchaseCount": "10000000",
                 "balance": "0", "unit": "MTOKENS",
                 "expireTime": _expire_in(30), "status": "enable"},
                {"resourceId": "GLM-5.3-Flash", "purchaseCount": "100000000",
                 "balance": "75334679", "unit": "MTOKENS",
                 "expireTime": _expire_in(30), "status": "enable"},
                {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
                 "balance": "0", "unit": "MTOKENS",
                 "expireTime": _expire_in(2), "status": "enable"}],
            "totalBalance": "75334679", "totalPurchaseCount": "140000000",
            "totalUsed": "64665321", "lastError": last_error}


class _NoTaggedDeployments(unittest.TestCase):
    """默认不查网关部署标签（单测不依赖本机 Docker/Postgres）。"""

    def setUp(self):
        patcher = mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                    return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)
        # 客户端直连兜底会扫描本机 opencode/pi/Kimi/ZCode/cc-switch 配置与日志，
        # 单测必须隔离，否则真实历史数据会覆盖用例里的 mock 活动时间。
        direct = mock.patch.object(scnet, "client_activity_for_host", return_value=[])
        direct.start()
        self.addCleanup(direct.stop)


class TokenPlanAdapterTests(_NoTaggedDeployments):
    def test_window_from_console_values(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=_plan_cache()), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({"id": "scnet-plan-b"})
        self.assertTrue(result.ok)
        self.assertEqual(len(result.windows), 1)
        window = result.windows[0]
        self.assertEqual(window["unit"], "Credits")
        self.assertEqual(window["used"], 4656.186)
        self.assertEqual(window["limit"], 50000)
        self.assertAlmostEqual(window["percent"], 9.31, places=2)
        self.assertAlmostEqual(window["remaining"], 45343.814, places=3)
        self.assertTrue(window.get("resetAt"))          # 到期时间进 resetAt
        self.assertEqual(result.extras["requestLimitPerMonth"], 50000)
        self.assertIn("1 Credit = 1000 tokens", result.extras["creditSemantics"])

    def test_disabled_packages_ignored(self):
        cache = _plan_cache(instances=[
            {"resourceId": "TP-Event-022", "status": "enable",
             "usedAmount": 1, "totalAmount": 10}])
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({})
        self.assertTrue(result.ok)
        self.assertEqual(len(result.windows), 1)

    def test_exhausted_package_flagged_for_card_percent(self):
        """同一账号多个并行套餐：已耗尽的包标记出来，卡片百分比时不再计入分母。"""
        cache = _plan_cache(instances=[
            {"resourceId": "TP-Basic-001", "status": "enable",
             "usedAmount": 60000, "totalAmount": 60000,
             "maxExpireTime": "2027-01-09 23:59:59"},
            {"resourceId": "TP-Event-022", "status": "enable",
             "usedAmount": 5000, "totalAmount": 50000,
             "maxExpireTime": "2027-01-13 23:59:59"}])
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({})
        windows = result.windows
        self.assertEqual(len(windows), 2)
        self.assertTrue(windows[0]["packageExhausted"])
        self.assertEqual(windows[0]["percent"], 100)
        self.assertFalse(windows[1]["packageExhausted"])
        self.assertEqual(windows[1]["percent"], 10)

    def test_no_cache_is_honest_error(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "error")
        self.assertIn("尚未同步", result.error)
        self.assertEqual(result.windows, [])

    def test_no_cache_mentions_manual_import_for_account_b(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch(
                {"options": {"account": "b"}})
        self.assertEqual(result.extras["scnetAccount"], "b")
        self.assertIn("--import-cookie b", result.extras["apiNotice"])

    def test_stale_cache_flagged(self):
        old = {"fetchedAt": NOW - scnet.STALE_MS - 1000}
        cache = _plan_cache(fetched_at=NOW - scnet.STALE_MS - 1000)
        self.assertEqual(cache["fetchedAt"], old["fetchedAt"])
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({})
        self.assertTrue(result.extras["snapshotStale"])

    def test_last_scrape_error_surfaces(self):
        cache = _plan_cache(last_error="同步登录态失败: xxx")
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetTokenPlanAdapter().fetch({})
        self.assertEqual(result.extras["lastScrapeError"], "同步登录态失败: xxx")

    def test_account_b_reads_account_b_cache_and_activity(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=_plan_cache()) as loader, \
                mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                  return_value={
                                      "SCNET_TOKEN_PLAN_API_KEY_2": ["plan-ds-flash-scnet2"],
                                      "SCNET_API_KEY_2": ["plan-glm-flash-scnetmax2"],
                                  }) as tags, \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=1234) as last:
            result = scnet.ScnetTokenPlanAdapter().fetch(
                {"options": {"account": "b"}})
        loader.assert_called_once_with("b")
        tags.assert_called_once_with("key_env")
        last.assert_called_once_with("scnet", model_ids=["plan-ds-flash-scnet2"])
        self.assertEqual(result.extras["lastActivityAt"], 1234)
        self.assertIn("账号 B", result.extras["activitySource"])
        self.assertIn("SCNET_TOKEN_PLAN_API_KEY_2", result.extras["activitySource"])

    def test_api_card_activity_uses_free_quota_key_only(self):
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache()), \
                mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                  return_value={
                                      "SCNET_TOKEN_PLAN_API_KEY_2": ["plan-ds-flash-scnet2"],
                                      "SCNET_API_KEY_2": ["plan-glm-flash-scnetmax2"],
                                  }) as tags, \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=5678) as last:
            result = scnet.ScnetApiAdapter().fetch({"options": {"account": "b"}})
        tags.assert_called_once_with("key_env")
        last.assert_called_once_with("scnet", model_ids=["plan-glm-flash-scnetmax2"])
        self.assertEqual(result.extras["lastActivityAt"], 5678)
        self.assertIn("SCNET_API_KEY_2", result.extras["activitySource"])

    def test_tagged_without_account_b_gets_no_activity(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=_plan_cache()), \
                mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                  return_value={"a": ["plan-scnetx"]}), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=999) as last:
            result = scnet.ScnetTokenPlanAdapter().fetch(
                {"options": {"account": "b"}})
        last.assert_not_called()
        self.assertNotIn("lastActivityAt", result.extras)

    def test_legacy_account_tag_fallback_when_key_env_missing(self):
        def by_field(field):
            if field == "key_env":
                return {}
            if field == "scnet_account":
                return {"b": ["plan-scnetx2"]}
            return {}

        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=_plan_cache()), \
                mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                  side_effect=by_field), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=4321) as last:
            result = scnet.ScnetTokenPlanAdapter().fetch(
                {"options": {"account": "b"}})
        last.assert_called_once_with("scnet", model_ids=["plan-scnetx2"])
        self.assertEqual(result.extras["lastActivityAt"], 4321)


class DirectActivityAttributionTests(_NoTaggedDeployments):
    """SCNet 卡片直连/代理日志兜底与两卡边界（同 host，按模型/provider 名区分）。"""

    def test_token_plan_direct_activity_uses_token_plan_boundary(self):
        with mock.patch.object(
                scnet, "client_activity_for_host",
                return_value=[(8000, "opencode 会话日志（providerID 精确匹配）")]) as direct, \
                mock.patch.object(scnet.litellm_activity, "last_activity", return_value=None), \
                mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                                  return_value=_plan_cache()):
            result = scnet.ScnetTokenPlanAdapter().fetch({"id": "scnet-plan-b"})
        direct.assert_called_once_with(
            scnet.SCNET_HOSTS, models=scnet.TOKEN_PLAN_MODEL_HINTS,
            name_patterns=scnet.TOKEN_PLAN_PROVIDER_NAMES)
        self.assertEqual(result.extras["lastActivityAt"], 8000)
        self.assertIn("Token Plan", result.extras["activitySource"])
        self.assertIn("opencode", result.extras["activitySource"])

    def test_api_direct_activity_uses_api_models_only(self):
        with mock.patch.object(
                scnet, "client_activity_for_host",
                return_value=[(8100, "pi 客户端会话日志（provider 精确匹配）")]) as direct, \
                mock.patch.object(scnet.litellm_activity, "last_activity", return_value=None), \
                mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                                  return_value=_api_cache()):
            result = scnet.ScnetApiAdapter().fetch({"id": "scnet-api-b"})
        direct.assert_called_once_with(
            scnet.SCNET_HOSTS, models=("GLM-5.3-Flash", "SCNet-Max"),
            name_patterns=scnet.API_PROVIDER_NAMES)
        self.assertEqual(result.extras["lastActivityAt"], 8100)
        self.assertIn("SCNet 免费额度/按量", result.extras["activitySource"])

    def test_newest_of_gateway_and_direct_wins(self):
        with mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                               return_value={
                                   "SCNET_TOKEN_PLAN_API_KEY_2": ["plan-ds-flash-scnet2"]}), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=5000), \
                mock.patch.object(scnet, "client_activity_for_host",
                                  return_value=[(7000, "opencode 会话日志")]):
            at, source = scnet._gateway_activity(
                "b", instance={"options": {}}, adapter_type="scnet_token_plan")
        self.assertEqual(at, 7000)
        self.assertIn("Token Plan 直连归因", source)
        # 网关更新时取网关
        with mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                               return_value={
                                   "SCNET_TOKEN_PLAN_API_KEY_2": ["plan-ds-flash-scnet2"]}), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=9000), \
                mock.patch.object(scnet, "client_activity_for_host",
                                  return_value=[(7000, "opencode 会话日志")]):
            at2, source2 = scnet._gateway_activity(
                "b", instance={"options": {}}, adapter_type="scnet_token_plan")
        self.assertEqual(at2, 9000)
        self.assertIn("LiteLLM Gateway", source2)

    def test_direct_activity_boundaries_are_disjoint(self):
        calls = []

        def fake(hosts, *, models=(), name_patterns=()):
            calls.append((tuple(hosts), tuple(models), tuple(name_patterns)))
            return []

        with mock.patch.object(scnet, "client_activity_for_host", side_effect=fake):
            scnet._direct_activity("scnet_token_plan")
            scnet._direct_activity("scnet", ("GLM-5.3-Flash", "SCNet-Max"))
        tp_hosts, tp_models, tp_names = calls[0]
        api_hosts, api_models, api_names = calls[1]
        self.assertEqual(tp_hosts, ("api.scnet.cn",))
        self.assertEqual(api_hosts, ("api.scnet.cn",))
        self.assertEqual(tp_models, ("Auto",))
        self.assertNotIn("Auto", api_models)
        self.assertNotIn("SCNet-Max", tp_models)
        self.assertTrue(set(tp_names).isdisjoint(api_names))

    def test_unknown_adapter_type_returns_none_without_scan(self):
        with mock.patch.object(scnet, "client_activity_for_host") as direct:
            self.assertEqual(scnet._direct_activity("scnet_token_plan_other"), (None, None))
        direct.assert_not_called()


    def test_untagged_default_account_keeps_legacy_attribution(self):
        with mock.patch.object(scnet.scnet_scrape, "load_plan_cache",
                               return_value=_plan_cache()), \
                mock.patch.object(scnet.litellm_activity, "deployment_ids_by_tag",
                                  return_value={}), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=999) as last:
            result = scnet.ScnetTokenPlanAdapter().fetch(
                {"options": {"account": "b"}})
        last.assert_called_once_with("scnet")
        self.assertEqual(result.extras["lastActivityAt"], 999)


class ApiAdapterTests(_NoTaggedDeployments):
    def test_window_and_per_model_usages(self):
        cache = _api_cache()
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({"id": "scnet-api"})
        self.assertTrue(result.ok)
        # v3.2.18：免费额度包按上游模型独立出窗口（GLM-5.3-Flash / SCNet-Max）
        self.assertEqual(len(result.windows), 2)
        windows = {w["model"]: w for w in result.windows}
        glm = windows["GLM-5.3-Flash"]
        # 百分比口径（2026-12-14）：分母只算仍有余量的包 —— 10M GLM 包已耗尽，
        # 只留下 100M 的 GLM 包参与该模型的百分比。
        self.assertEqual(glm["used"], 24665321)
        self.assertEqual(glm["limit"], 100000000)
        self.assertEqual(glm["remaining"], 75334679)
        self.assertAlmostEqual(glm["percent"], 24.67, places=2)
        self.assertFalse(glm["packageExhausted"])
        self.assertEqual(glm["packageId"], "GLM-5.3-Flash")
        self.assertEqual(glm["overage"], "paid")
        self.assertTrue(glm["expiryOnly"])
        # SCNet-Max 包全部耗尽 → 该模型窗口仍是 100%（不能因为 GLM 有余额而隐藏）
        maxw = windows["SCNet-Max"]
        self.assertEqual(maxw["remaining"], 0)
        self.assertEqual(maxw["percent"], 100)
        self.assertTrue(maxw["packageExhausted"])
        # 逐模型合并：GLM 两包合并 used = (10M-0) + (100M-75,334,679) = 34,665,321
        models = {u["model"]: u["tokens"] for u in result.usages}
        self.assertEqual(models["GLM-5.3-Flash"], 34665321)
        self.assertEqual(models["SCNet-Max"], 30000000)
        # 逐包官方明细进 extras（含到期时间）
        self.assertEqual(len(result.extras["packages"]), 3)
        self.assertEqual(result.extras["packages"][2]["expireTime"],
                         cache["resources"][2]["expireTime"])

    def test_window_reset_uses_active_packages_only(self):
        cache = _api_cache()
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=cache), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        # 到期失效语义：每个模型窗口的 resetAt 取该模型仍有余量的包的最早到期时间。
        # SCNet-Max（已耗尽）的到期时间不再影响 GLM 窗口。
        windows = {w["model"]: w for w in result.windows}
        self.assertEqual(windows["GLM-5.3-Flash"]["resetAt"],
                         scnet._epoch_of(cache["resources"][1]["expireTime"]))

    def test_all_packages_exhausted_keeps_full_percent(self):
        exhausted = [
            {"resourceId": "GLM-5.3-Flash", "purchaseCount": "10000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": _expire_in(30), "status": "enable"},
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": _expire_in(2), "status": "enable"}]
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache(resources=exhausted)), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        # 没有可用的包就退回全部包，每个模型各自显示"已用 100%"
        windows = {w["model"]: w for w in result.windows}
        self.assertEqual(set(windows), {"GLM-5.3-Flash", "SCNet-Max"})
        glm = windows["GLM-5.3-Flash"]
        self.assertEqual(glm["used"], 10000000)
        self.assertEqual(glm["limit"], 10000000)
        self.assertEqual(glm["remaining"], 0)
        self.assertEqual(glm["percent"], 100)
        self.assertTrue(glm["packageExhausted"])
        maxw = windows["SCNet-Max"]
        self.assertEqual((maxw["used"], maxw["limit"], maxw["percent"]),
                         (30000000, 30000000, 100))

    def test_exhausted_fallback_reset_uses_latest_expiry(self):
        # 全部包耗尽时退回全部包（含已过期历史包），resetAt 不能取最早那张
        # 已过期日期，否则合并卡会把另一个账号仍有效额度的到期日盖掉。
        latest = _expire_in(20)
        packages = [
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": _expire_in(-3), "status": "enable"},
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": _expire_in(10), "status": "enable"},
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": latest, "status": "enable"}]
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache(resources=packages)), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        maxw = next(w for w in result.windows if w["model"] == "SCNet-Max")
        self.assertEqual(maxw["resetAt"], scnet._epoch_of(latest))
        self.assertTrue(maxw["packageExhausted"])

    def test_exhausted_package_quota_leaves_denominator(self):
        resources = [
            {"resourceId": "GLM-5.3-Flash", "purchaseCount": "100000000",
             "balance": "0", "unit": "MTOKENS",
             "expireTime": _expire_in(30), "status": "enable"},
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "15000000", "unit": "MTOKENS",
             "expireTime": _expire_in(20), "status": "enable"}]
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache(resources=resources)), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        windows = {w["model"]: w for w in result.windows}
        # SCNet-Max 有余额：分母只算它自己（30M），已用 15M → 50%
        maxw = windows["SCNet-Max"]
        self.assertEqual(maxw["limit"], 30000000)
        self.assertEqual(maxw["used"], 15000000)
        self.assertEqual(maxw["remaining"], 15000000)
        self.assertEqual(maxw["percent"], 50)
        # GLM 包耗尽：仍然是独立的 100% 窗口，不被 Max 的余额掩盖
        glm = windows["GLM-5.3-Flash"]
        self.assertEqual(glm["limit"], 100000000)
        self.assertEqual(glm["remaining"], 0)
        self.assertEqual(glm["percent"], 100)
        self.assertTrue(glm["packageExhausted"])

    def test_expired_and_disabled_packs_are_not_usable(self):
        resources = [
            # 已过期但仍有 5M 余额：不能算作可用额度
            {"resourceId": "GLM-5.3-Flash", "purchaseCount": "10000000",
             "balance": "5000000", "unit": "MTOKENS",
             "expireTime": _expire_in(-1), "status": "enable"},
            # 已禁用：即使未到期也不能算
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "5000000", "unit": "MTOKENS",
             "expireTime": _expire_in(20), "status": "disable"},
            {"resourceId": "SCNet-Max", "purchaseCount": "30000000",
             "balance": "10000000", "unit": "MTOKENS",
             "expireTime": _expire_in(20), "status": "enable"}]
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache(resources=resources)), \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        windows = {w["model"]: w for w in result.windows}
        # GLM 只剩过期包 → 窗口显示 100%（不是消失，否则网关无法区分
        # "全部到期"与"探测失败"）
        glm = windows["GLM-5.3-Flash"]
        self.assertEqual(glm["remaining"], 0)
        self.assertEqual(glm["percent"], 100)
        self.assertTrue(glm["packageExhausted"])
        # Max 的有效包只有 30M/10M 那一只
        maxw = windows["SCNet-Max"]
        self.assertEqual(maxw["limit"], 30000000)
        self.assertEqual(maxw["remaining"], 10000000)
        self.assertFalse(maxw["packageExhausted"])

    def test_no_cache_is_honest_error(self):
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=None):
            result = scnet.ScnetApiAdapter().fetch({})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "error")
        self.assertIn("尚未同步", result.error)

    def test_account_b_reads_account_b_cache(self):
        with mock.patch.object(scnet.scnet_scrape, "load_api_cache",
                               return_value=_api_cache()) as loader, \
                mock.patch.object(scnet.litellm_activity, "last_activity",
                                  return_value=None):
            result = scnet.ScnetApiAdapter().fetch({"options": {"account": "b"}})
        loader.assert_called_once_with("b")
        self.assertEqual(result.extras["scnetAccount"], "b")


class PercentPoolTests(unittest.TestCase):
    """分母只算当前有余量的套餐包（卡片/健康度/告警共用同一口径）。"""

    def test_pool_drops_exhausted_packages(self):
        exhausted = {"percent": 100, "packageExhausted": True}
        active = {"percent": 10}
        self.assertEqual(percent_pool([exhausted, active]), [active])

    def test_pool_falls_back_when_everything_exhausted(self):
        windows = [{"percent": 100, "packageExhausted": True}]
        self.assertEqual(percent_pool(windows), windows)

    def test_pool_keeps_windows_without_flag(self):
        windows = [{"percent": 70}, {"percent": 20}]
        self.assertEqual(percent_pool(windows), windows)

    def test_core_value_skips_exhausted_package(self):
        state = {"ok": True, "status": "ok", "windows": [
            {"percent": 100, "packageExhausted": True},
            {"percent": 38}]}
        view = display_view({"type": "scnet_token_plan"}, state, {})
        self.assertEqual(view["coreValue"], "已用 38%")

    def test_scnet_free_quota_core_value_is_remaining_tokens(self):
        # 免费额度按天领取，分母滚动；核心值只给剩余 token 总量，不给百分比。
        state = {"ok": True, "status": "ok", "windows": [
            {"unit": "tokens", "percent": 100, "remaining": 0,
             "packageExhausted": True},
            {"unit": "tokens", "percent": 1.44, "remaining": 88700308,
             "packageExhausted": False},
        ]}
        view = display_view({"type": "scnet"}, state, {})
        self.assertEqual(view["coreValue"], "剩 88.7M tokens")


class StatsParsingAndCaptureTests(unittest.TestCase):
    """statistics 响应字段（records）与采集后 Cookie 持久化/账号校验回归。"""

    def test_stats_resources_reads_records_shape(self):
        payload = {"records": [{"resourceId": "SCNet-Max", "purchaseCount": "30000000",
                               "balance": "0", "status": "enable"}],
                   "totalBalance": "0", "totalPurchaseCount": "30000000",
                   "totalUsed": "30000000", "pages": 1, "total": 1}
        self.assertEqual(scnet_scrape._stats_resources(payload), payload["records"])
        legacy = {"list": [{"resourceId": "GLM-5.3-Flash", "balance": "1"}]}
        self.assertEqual(scnet_scrape._stats_resources(legacy), legacy["list"])
        self.assertIsNone(scnet_scrape._stats_resources({}))

    def test_scrape_persists_captured_cookie_and_records_resources(self):
        stats = {"records": [{"resourceId": "SCNet-Max", "purchaseCount": "30000000",
                             "balance": "0", "status": "enable"}],
                 "totalBalance": "0", "totalPurchaseCount": "30000000",
                 "totalUsed": "30000000"}
        plan = {"instances": [], "catalog": []}
        with mock.patch.object(scnet_scrape.browser_cookies, "get", return_value=None), \
                mock.patch.object(scnet_scrape, "_capture",
                                  return_value={"cookie": "fresh=1", "ua": "ua-x",
                                                "browser": "Edge"}), \
                mock.patch.object(scnet_scrape.browser_cookies, "put") as put, \
                mock.patch.object(scnet_scrape, "_fetch_tp",
                                  return_value=(plan, None, False, {})), \
                mock.patch.object(scnet_scrape, "_fetch_stats",
                                  return_value=(stats, None, False, {})), \
                mock.patch.object(scnet_scrape, "_save_cache") as save:
            results = scnet_scrape._scrape(account="b", account_id="123")
        self.assertEqual(results, {"plan": True, "api": True})
        put.assert_called_once()
        self.assertEqual(put.call_args.args[0], "scnet-console-b")
        self.assertEqual(put.call_args.args[1], "fresh=1")
        saved_api = [call.args[1] for call in save.call_args_list
                     if str(call.args[0]).endswith("scnet_api_b.json")]
        self.assertEqual(len(saved_api), 1)
        self.assertEqual(saved_api[0]["resources"], stats["records"])

    def test_verify_captured_account_accepts_matching_account_id(self):
        stats = {"records": [{"resourceId": "SCNet-Max", "accountId": "111",
                              "balance": "10", "purchaseCount": "20"}]}
        with mock.patch.object(scnet_scrape, "_fetch_stats",
                               return_value=(stats, None, False, {"h": "1"})) as fetch:
            out = scnet_scrape._verify_captured_account(
                "cookie", "ua", "111", scnet_scrape.account_spec("a"))
        fetch.assert_called_once_with("cookie", "ua", "111")
        self.assertEqual(out, {"stats": stats, "headers": {"h": "1"}})

    def test_verify_captured_account_rejects_other_browser_account(self):
        error = "statistics 接口报错：无权限访问"
        with mock.patch.object(scnet_scrape, "_fetch_stats",
                               return_value=(None, error, False, {})):
            with self.assertRaises(scnet_scrape.browser_cookies.LoginRequiredError) as ctx:
                scnet_scrape._verify_captured_account(
                    "cookie", "ua", "111", scnet_scrape.account_spec("a"))
        self.assertIn("不是账号 A", str(ctx.exception))
        self.assertIn("无权限访问", str(ctx.exception))

    def test_verify_captured_account_rejects_mismatched_record_account_id(self):
        stats = {"records": [{"resourceId": "SCNet-Max", "accountId": "999",
                              "balance": "10", "purchaseCount": "20"}]}
        with mock.patch.object(scnet_scrape, "_fetch_stats",
                               return_value=(stats, None, False, {})):
            with self.assertRaises(scnet_scrape.browser_cookies.LoginRequiredError) as ctx:
                scnet_scrape._verify_captured_account(
                    "cookie", "ua", "111", scnet_scrape.account_spec("a"))
        self.assertIn("accountId", str(ctx.exception))

    def test_capture_for_account_a_wires_account_validator(self):
        stats = {"records": [{"resourceId": "SCNet-Max", "accountId": "111",
                              "balance": "10", "purchaseCount": "20"}]}
        with mock.patch.object(scnet_scrape.browser_cookies, "capture",
                               return_value={"cookie": "fresh=a"}) as capture, \
                mock.patch.object(scnet_scrape, "_fetch_stats",
                                  return_value=(stats, None, False, {"h": "1"})) as fetch:
            scnet_scrape._capture(scnet_scrape.account_spec("a"),
                                  account_id="111")
            kwargs = capture.call_args.kwargs
            self.assertEqual(kwargs["url"], scnet_scrape.CONSOLE_URL)
            self.assertTrue(callable(kwargs["validate"]))
            validated = kwargs["validate"]("fresh=a", "ua")
        self.assertEqual(validated, {"stats": stats, "headers": {"h": "1"}})
        fetch.assert_called_once_with("fresh=a", "ua", "111")

    def test_scrape_account_a_uses_validated_stats_and_saves_a_key(self):
        stats = {"records": [{"resourceId": "SCNet-Max", "accountId": "111",
                              "balance": "10", "purchaseCount": "20"}],
                 "totalBalance": "10", "totalPurchaseCount": "20",
                 "totalUsed": "10"}
        plan = {"instances": [], "catalog": []}
        with mock.patch.object(scnet_scrape.browser_cookies, "get", return_value=None), \
                mock.patch.object(scnet_scrape, "_capture",
                                  return_value={"cookie": "fresh=a", "ua": "ua-x",
                                                "browser": "Edge",
                                                "validated": {"stats": stats,
                                                              "headers": {"h": "1"}}}) as capture, \
                mock.patch.object(scnet_scrape.browser_cookies, "put") as put, \
                mock.patch.object(scnet_scrape, "_fetch_tp",
                                  return_value=(plan, None, False, {})), \
                mock.patch.object(scnet_scrape, "_fetch_stats") as fetch_stats, \
                mock.patch.object(scnet_scrape, "_save_cache") as save:
            results = scnet_scrape._scrape(account="a", account_id="111")
        self.assertEqual(results, {"plan": True, "api": True})
        capture.assert_called_once_with(
            scnet_scrape.account_spec("a"), force=False, account_id="111")
        fetch_stats.assert_not_called()
        put.assert_called_once()
        self.assertEqual(put.call_args.args[0], "scnet-console-a")
        self.assertEqual(put.call_args.args[1], "fresh=a")
        saved_api = [call.args[1] for call in save.call_args_list
                     if str(call.args[0]).endswith("scnet_api_a.json")]
        self.assertEqual(len(saved_api), 1)
        self.assertEqual(saved_api[0]["resources"], stats["records"])

    def test_scrape_rejected_capture_does_not_overwrite_cookie(self):
        with mock.patch.object(scnet_scrape.browser_cookies, "get", return_value=None), \
                mock.patch.object(scnet_scrape, "_capture",
                                  side_effect=scnet_scrape.browser_cookies.LoginRequiredError(
                                      "当前浏览器登录的不是账号 A")), \
                mock.patch.object(scnet_scrape.browser_cookies, "put") as put, \
                mock.patch.object(scnet_scrape, "_record_failure") as failure:
            results = scnet_scrape._scrape(account="a", account_id="111")
        self.assertEqual(results, {"plan": None, "api": None})
        put.assert_not_called()
        messages = " ".join(call.args[1] for call in failure.call_args_list)
        self.assertIn("不是账号 A", messages)


class AccountScopingTests(unittest.TestCase):
    def test_account_spec_paths_and_capture(self):
        b = scnet_scrape.account_spec()
        self.assertEqual(b["account"], "b")
        self.assertEqual(b["cookie_key"], "scnet-console-b")
        self.assertTrue(b["plan_cache"].endswith("scnet_plan_b.json"))
        self.assertTrue(b["api_cache"].endswith("scnet_api_b.json"))
        self.assertTrue(b["capture"])
        a = scnet_scrape.account_spec("a")
        self.assertEqual(a["cookie_key"], "scnet-console-a")
        self.assertTrue(a["capture"])    # 账号 A 与 B 都允许自动采集（经 accountId 校验）
        self.assertEqual(scnet_scrape.account_spec("B")["cookie_key"],
                         "scnet-console-b")
        other = scnet_scrape.account_spec("c")
        self.assertEqual(other["account"], "c")
        self.assertFalse(other["capture"])

    def test_load_cache_uses_account_path(self):
        with mock.patch.object(scnet_scrape, "_load_cache",
                               return_value={}) as loader:
            scnet_scrape.load_plan_cache("b")
        loader.assert_called_once_with(scnet_scrape.account_spec("b")["plan_cache"])

    def test_account_id_from_config(self):
        cfg = {"instances": [
            {"id": "scnet-plan-b", "type": "scnet_token_plan",
             "options": {}},
            {"id": "scnet-api-b", "type": "scnet",
             "options": {"account_id": " 123 "}}]}
        self.assertEqual(scnet_scrape._account_id_from_config(cfg), "123")

    def test_account_id_is_isolated_per_account(self):
        cfg = {"instances": [
            {"id": "scnet-plan-b", "type": "scnet_token_plan",
             "options": {"account": "b"}},
            {"id": "scnet-api-b", "type": "scnet",
             "options": {"account": "b", "account_id": "222"}},
            {"id": "scnet-api-c", "type": "scnet",
             "options": {"account": "c", "account_id": "111"}}]}
        # Token Plan 卡没填 accountId，取同账号 API 卡的值
        self.assertEqual(scnet_scrape._account_id_from_config(cfg, "scnet-plan-b"), "222")
        self.assertEqual(scnet_scrape._account_id_from_config(cfg, "scnet-api-c"), "111")
        self.assertEqual(scnet_scrape._account_id_from_config(cfg), "222")

    def test_account_id_missing_returns_none(self):
        cfg = {"instances": [{"id": "scnet-api-b", "type": "scnet",
                              "options": {}}]}
        self.assertIsNone(scnet_scrape._account_id_from_config(cfg))

    def test_scrape_unrecognized_account_never_captures(self):
        with mock.patch.object(scnet_scrape.browser_cookies, "get",
                               return_value=None), \
                mock.patch.object(scnet_scrape, "_capture") as capture, \
                mock.patch.object(scnet_scrape, "_record_failure") as failure:
            results = scnet_scrape._scrape(account="c", account_id="222")
        capture.assert_not_called()
        self.assertEqual(results, {"plan": None, "api": None})
        messages = " ".join(call.args[1] for call in failure.call_args_list)
        self.assertIn("--import-cookie c", messages)

    def test_manual_import_writes_account_b_cookie_key(self):
        with mock.patch.object(scnet_scrape.browser_cookies, "put") as put:
            scnet_scrape._import_cookie("b", "  a=1; b=2  ")
        self.assertEqual(put.call_args.args[0], "scnet-console-b")

    def test_fetch_stats_requires_account_id(self):
        payload, error, auth, _headers = scnet_scrape._fetch_stats("cookie", "ua", "")
        self.assertIsNone(payload)
        self.assertIn("accountId", error)
        self.assertFalse(auth)

    def test_record_failure_preserves_previous_data(self):
        cache = _plan_cache()
        with mock.patch.object(scnet_scrape, "PLAN_CACHE", "memory://plan"), \
                mock.patch.object(scnet_scrape, "API_CACHE", "memory://api"), \
                mock.patch.object(scnet_scrape, "_load_cache",
                                  side_effect=lambda path: cache if path.endswith("plan") else None), \
                mock.patch.object(scnet_scrape, "_save_cache") as save, \
                mock.patch.object(scnet_scrape, "bridge_status",
                                  return_value={"running": True,
                                                "extension_connected": True}):
            scnet_scrape._record_failure("plan", "boom", "Edge")
        saved = save.call_args[0][1]
        self.assertEqual(saved["lastError"], "boom")
        self.assertEqual(saved["lastBridgeState"], "ok")
        self.assertEqual(saved["instances"], cache["instances"])   # 上次数据保留

    def test_scrape_on_refresh_targets_only_that_account(self):
        cfg = {"instances": [
            {"id": "scnet-plan-b", "type": "scnet_token_plan",
             "options": {"account": "b"}},
            {"id": "scnet-api-b", "type": "scnet",
             "options": {"account": "b", "account_id": "222"}}]}

        class InlineThread:
            def __init__(self, target=None, **_kwargs):
                self._target = target

            def start(self):
                self._target()

        with mock.patch.object(scnet_scrape.threading, "Thread", InlineThread), \
                mock.patch.object(scnet_scrape, "scrape_once") as scrape:
            self.assertTrue(scnet_scrape.scrape_on_refresh("scnet-api-b", cfg))
        scrape.assert_called_once_with(force_capture=True, account_id="222",
                                       account="b")

    def test_scrape_on_refresh_accepts_comma_separated_merged_card_ids(self):
        cfg = {"instances": [
            {"id": "scnet-api-b", "type": "scnet",
             "options": {"account": "b", "account_id": "222"}},
            {"id": "scnet-api-a", "type": "scnet",
             "options": {"account": "a", "account_id": "111"}},
            {"id": "kimi-main", "type": "kimi", "options": {}}]}

        class InlineThread:
            def __init__(self, target=None, **_kwargs):
                self._target = target

            def start(self):
                self._target()

        monitor = mock.Mock()
        with mock.patch.object(scnet_scrape.threading, "Thread", InlineThread), \
                mock.patch.object(scnet_scrape, "scrape_once") as scrape:
            self.assertTrue(scnet_scrape.scrape_on_refresh(
                "scnet-api-b,scnet-api-a", cfg, monitor=monitor))
        self.assertEqual(
            [(call.kwargs["account"], call.kwargs["account_id"])
             for call in scrape.call_args_list],
            [("b", "222"), ("a", "111")])
        monitor.request_refresh.assert_called_once_with("scnet-api-b,scnet-api-a")

    def test_scrape_on_refresh_single_unknown_is_noop(self):
        cfg = {"instances": [
            {"id": "scnet-api-b", "type": "scnet",
             "options": {"account": "b", "account_id": "222"}}]}
        self.assertFalse(scnet_scrape.scrape_on_refresh("other-id", cfg))

    def test_scraper_due_follows_cache_age(self):
        import tm.scnet_scrape as ss
        monitor = mock.Mock()
        monitor.cfg = {"instances": [{"id": "scnet-plan-b",
                                      "type": "scnet_token_plan",
                                      "enabled": True}]}
        monitor.refresh_interval.return_value = 300
        scraper = ss.ScnetConsoleScraper(monitor)
        with mock.patch.object(ss, "load_plan_cache",
                               return_value={"fetchedAt": ss.now_ms()}), \
                mock.patch.object(ss, "load_api_cache",
                                  return_value={"fetchedAt": ss.now_ms()}):
            self.assertFalse(scraper.due())
        with mock.patch.object(ss, "load_plan_cache", return_value=None), \
                mock.patch.object(ss, "load_api_cache", return_value=None):
            self.assertTrue(scraper.due())

    def test_scraper_account_due_state(self):
        import tm.scnet_scrape as ss
        monitor = mock.Mock()
        monitor.cfg = {"instances": [
            {"id": "scnet-plan-b", "type": "scnet_token_plan",
             "enabled": True, "options": {"account": "b"}}]}
        monitor.refresh_interval.return_value = 300
        scraper = ss.ScnetConsoleScraper(monitor)
        fresh = {"fetchedAt": ss.now_ms()}

        with mock.patch.object(ss, "load_plan_cache", return_value=fresh), \
                mock.patch.object(ss, "load_api_cache", return_value=fresh):
            self.assertFalse(scraper.due())
            self.assertFalse(scraper._account_due("b"))
        with mock.patch.object(ss, "load_plan_cache", return_value=None), \
                mock.patch.object(ss, "load_api_cache", return_value=None):
            self.assertTrue(scraper.due())
            self.assertTrue(scraper._account_due("b"))

    def test_scraper_disabled_without_instances(self):
        import tm.scnet_scrape as ss
        monitor = mock.Mock()
        monitor.cfg = {"instances": [{"id": "v", "type": "volc_api",
                                      "enabled": True}]}
        scraper = ss.ScnetConsoleScraper(monitor)
        self.assertEqual(scraper._instance_ids(), [])
        self.assertFalse(scraper.due())


if __name__ == "__main__":
    unittest.main()
