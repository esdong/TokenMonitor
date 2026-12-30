# -*- coding: utf-8 -*-
"""多 Key 兼容：所有非 SCNet 来源按实例/Key 隔离额度归因、本机兜底与 quota_feed。

约定：第二把 Key 通过实例 options.key_env（兼容 OpenKodo 的 api_key_env）声明，
默认名后加 _2；SCNet 两张卡继续保持合并显示（不在本文件拆分）。
所有外部日志/网关查询都 mock，不读本机真实数据。
"""
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources as src  # noqa: E402
import sources.aliyun as al  # noqa: E402
import sources.bigmodel as bm  # noqa: E402
import sources.deepseek as ds  # noqa: E402
import sources.kimi as km  # noqa: E402
import sources.litellm_activity as gateway  # noqa: E402
import sources.minimax as mm  # noqa: E402
import sources.nvidia as nv  # noqa: E402
import sources.openkodo as ok  # noqa: E402
import sources.volc as volc  # noqa: E402
from tm import config as cfgmod  # noqa: E402
from tm import quota_feed  # noqa: E402


def _inst(itype, key_env=None, **credentials):
    options = {"key_env": key_env} if key_env is not None else {}
    return {"id": f"{itype}-t", "type": itype, "name": itype,
            "options": options, "credentials": credentials}


class KeyEnvHelperTests(unittest.TestCase):
    def test_defaults_explicit_and_alias_precedence(self):
        self.assertEqual(src.instance_key_env({"type": "kimi", "options": {}}),
                         "KIMI_CODE_API_KEY")
        self.assertEqual(src.instance_key_env({
            "type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY_2"}}),
            "KIMI_CODE_API_KEY_2")
        self.assertEqual(src.instance_key_env({
            "type": "openkodo_plan", "options": {"api_key_env": "CUSTOM_ENV"}}),
            "CUSTOM_ENV")
        # key_env 显式选择优先于旧 api_key_env（两者并存时以新约定为准）
        self.assertEqual(src.instance_key_env({
            "type": "openkodo_plan",
            "options": {"key_env": "OPENKODO_API_KEY_2",
                        "api_key_env": "OPENKODO_API_KEY"}}),
            "OPENKODO_API_KEY_2")

    def test_primary_flag_separates_second_key(self):
        self.assertTrue(src.is_primary_key_env({"type": "kimi", "options": {}}))
        self.assertTrue(src.is_primary_key_env({
            "type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY"}}))
        self.assertFalse(src.is_primary_key_env({
            "type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY_2"}}))
        self.assertTrue(src.is_primary_key_env({"type": "opencode", "options": {}}))
        self.assertFalse(src.is_primary_key_env({
            "type": "opencode", "options": {"key_env": "OPENCODE_GO_API_KEY_2"}}))

    def test_credential_secret_reads_supported_fields(self):
        self.assertEqual(src.credential_secret({"credentials": {"api_key": "a"}}), "a")
        self.assertEqual(src.credential_secret({"credentials": {"plan_key": "b"}}), "b")
        self.assertEqual(src.credential_secret({"credentials": {"subscription_key": "c"}}), "c")
        self.assertEqual(src.credential_secret({"credentials": {}}), "")


class GatewayKeyedActivityTests(unittest.TestCase):
    def test_filters_by_key_env_tag(self):
        tags = {"KIMI_CODE_API_KEY_2": ["dep-kimi-2"]}
        with mock.patch.object(gateway, "deployment_ids_by_tag",
                               return_value=tags) as by_tag, \
                mock.patch.object(gateway, "last_activity", return_value=5000) as last:
            at = src.gateway_key_activity(
                "kimi", {"type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY_2"}})
        self.assertEqual(at, 5000)
        by_tag.assert_called_once_with("key_env", container=None)
        self.assertEqual(last.call_args.args[0], "kimi")
        self.assertEqual(last.call_args.kwargs["model_ids"], ["dep-kimi-2"])

    def test_missing_key_tag_fails_closed(self):
        with mock.patch.object(gateway, "deployment_ids_by_tag", return_value={}), \
                mock.patch.object(gateway, "last_activity") as last:
            self.assertIsNone(src.gateway_key_activity(
                "kimi", {"type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY_2"}}))
        last.assert_not_called()


class MultiKeyConfigAndFeedTests(unittest.TestCase):
    def test_every_gateway_source_declares_key_env(self):
        for itype in ("kimi", "volc", "volc_api", "deepseek", "bigmodel_plan",
                      "aliyun_coding", "opencode", "opencode_go", "nvidia", "minimax_code",
                      "minimax_provider"):
            names = [opt.get("name") for opt in cfgmod.SOURCE_DEFS[itype].get("options", [])]
            self.assertIn("key_env", names, itype)
            inst = cfgmod.default_instance(f"{itype}-t", itype)
            self.assertTrue(inst["options"]["key_env"], itype)
        self.assertIn("api_key_env",
                      [o.get("name") for o in cfgmod.SOURCE_DEFS["openkodo_plan"]["options"]])

    def test_opencode_second_card_requires_credential_binding(self):
        with tempfile.NamedTemporaryFile(suffix=".db") as fh:
            inst = cfgmod.default_instance("opencode-main-2", "opencode")
            inst["options"]["db_path"] = fh.name
            inst["options"]["key_env"] = "OPENCODE_GO_API_KEY_2"
            inst["options"]["credential_ids"] = ""
            self.assertIn("credential_ids", cfgmod.config_issue(inst) or "")
            inst["options"]["credential_ids"] = "cred-second"
            self.assertIsNone(cfgmod.config_issue(inst))

    def test_default_config_has_two_opencode_cards(self):
        cfg = cfgmod.default_config()
        cards = [i for i in cfg["instances"] if i["type"] == "opencode"]
        self.assertEqual([i["id"] for i in cards],
                         ["opencode-main", "opencode-main-2"])
        self.assertEqual(cards[0]["options"]["key_env"], "OPENCODE_GO_API_KEY")
        self.assertEqual(cards[1]["options"]["key_env"], "OPENCODE_GO_API_KEY_2")

    def test_second_minimax_key_needs_own_subscription_key(self):
        inst = _inst("minimax_code", "MINIMAX_CODE_API_KEY_2")
        issue = cfgmod.config_issue(inst)
        self.assertIn("第二把 Key", issue or "")
        inst["credentials"]["subscription_key"] = "sk-cp-second"
        self.assertIsNone(cfgmod.config_issue(inst))

    def test_quota_feed_key_env_for_second_key_and_alias(self):
        self.assertEqual(quota_feed.key_env_for(
            {"type": "kimi", "options": {"key_env": "KIMI_CODE_API_KEY_2"}}),
            "KIMI_CODE_API_KEY_2")
        self.assertEqual(quota_feed.key_env_for(
            {"type": "openkodo_plan", "options": {"api_key_env": "OPENKODO_API_KEY_2"}}),
            "OPENKODO_API_KEY_2")
        self.assertEqual(quota_feed.key_env_for({"type": "deepseek", "options": {}}),
                         "DEEPSEEK_API_KEY")

    def test_quota_feed_exports_two_keys_separately(self):
        instances = [
            {"id": "kimi-1", "type": "kimi", "name": "Kimi 1",
             "options": {"key_env": "KIMI_CODE_API_KEY"}},
            {"id": "kimi-2", "type": "kimi", "name": "Kimi 2",
             "options": {"key_env": "KIMI_CODE_API_KEY_2"}},
        ]
        state = lambda pct: {  # noqa: E731
            "ok": True, "fetchedAt": 1,
            "windows": [{"key": "five_hour", "label": "5小时", "used": pct,
                         "limit": 100, "unit": "%", "percent": pct,
                         "remaining": 100 - pct, "resetAt": 2}],
        }
        monitor = mock.MagicMock()
        monitor.states = {"kimi-1": state(10), "kimi-2": state(90)}
        monitor.cfg = {"instances": instances}
        monitor.lock = mock.MagicMock()
        feed = quota_feed.build_feed(monitor)
        by_env = {item["keyEnv"]: item for item in feed["sources"]}
        self.assertEqual(set(by_env), {"KIMI_CODE_API_KEY", "KIMI_CODE_API_KEY_2"})
        self.assertEqual(by_env["KIMI_CODE_API_KEY"]["windows"][0]["percent"], 10)
        self.assertEqual(by_env["KIMI_CODE_API_KEY_2"]["windows"][0]["percent"], 90)


class KimiMultiKeyTests(unittest.TestCase):
    def test_second_key_ignores_unkeyed_wire_and_host_logs(self):
        inst = _inst("kimi", "KIMI_CODE_API_KEY_2", api_key="key-2")
        with mock.patch.object(km, "kimi_wire_activity") as wire, \
                mock.patch.object(km, "client_activity_for_host") as host, \
                mock.patch.object(km, "gateway_key_activity", return_value=8000) as gw, \
                mock.patch.object(km, "subscription_key_activity",
                                  return_value=[(7000, "opencode 会话日志")]) as sub:
            extras = km.KimiAdapter._activity_extras(inst)
        self.assertEqual(extras["lastActivityAt"], 8000)
        wire.assert_not_called()
        host.assert_not_called()
        gw.assert_called_once_with("kimi", inst)
        sub.assert_called_once_with(
            "key-2", host_patterns=("api.kimi.com", "api.kimi.ai"),
            path_patterns=("/coding*",))

    def test_second_key_does_not_use_cli_login_fallback(self):
        inst = _inst("kimi", "KIMI_CODE_API_KEY_2", api_key="key-2")
        inst["options"]["use_cli_usage"] = "auto"
        adapter = km.KimiAdapter()
        with mock.patch.object(adapter, "_fetch_api_usage",
                               return_value=(None, "api err", None, None)), \
                mock.patch.object(adapter, "_fetch_cli_monthly") as cli, \
                mock.patch.object(adapter, "_activity_extras", return_value={}):
            result = adapter.fetch(inst)
        cli.assert_not_called()
        self.assertFalse(result.ok)


class DeepseekMultiKeyTests(unittest.TestCase):
    def test_second_key_uses_gateway_tag_and_key_scoped_clients(self):
        inst = _inst("deepseek", "DEEPSEEK_API_KEY_2", api_key="ds-2")
        with mock.patch.object(ds, "gateway_key_activity", return_value=5000) as gw, \
                mock.patch.object(ds, "subscription_key_activity",
                                  return_value=[(6000, "pi 客户端会话日志")]) as sub, \
                mock.patch.object(ds, "client_activity_for_host") as host:
            extras = ds.activity_for(inst)
        self.assertEqual(extras["lastActivityAt"], 6000)
        gw.assert_called_once_with("deepseek", inst)
        sub.assert_called_once_with("ds-2", host_patterns=ds.DEEPSEEK_HOSTS)
        host.assert_not_called()

    def test_second_key_without_secret_never_falls_back_to_host(self):
        inst = _inst("deepseek", "DEEPSEEK_API_KEY_2")
        with mock.patch.object(ds, "gateway_key_activity", return_value=None), \
                mock.patch.object(ds, "subscription_key_activity", return_value=[]) as sub, \
                mock.patch.object(ds, "client_activity_for_host") as host:
            extras = ds.activity_for(inst)
        self.assertEqual(extras, {})
        sub.assert_not_called()
        host.assert_not_called()


class BigModelMultiKeyTests(unittest.TestCase):
    def test_second_key_skips_legacy_proxy_and_uses_key_scoped_direct(self):
        inst = _inst("bigmodel_plan", "ZHIPU_CODING_PLAN_API_KEY_2", api_key="bm-2")
        with mock.patch.object(bm, "ccswitch_last_activity") as proxied, \
                mock.patch.object(bm, "gateway_key_activity", return_value=7000), \
                mock.patch.object(bm, "subscription_key_activity",
                                  return_value=[(6000, "pi 客户端会话日志")]) as sub, \
                mock.patch.object(bm, "client_activity_for_host") as host:
            extras = bm.BigModelPlanAdapter._activity_extras(inst)
        self.assertEqual(extras["lastActivityAt"], 7000)
        proxied.assert_not_called()
        sub.assert_called_once_with(
            "bm-2", host_patterns=bm.PLAN_ACTIVITY_HOSTS,
            path_patterns=bm.PLAN_ACTIVITY_PATHS)
        host.assert_not_called()


class NvidiaMultiKeyTests(unittest.TestCase):
    def test_second_key_uses_key_scoped_clients_and_own_gateway_tag(self):
        inst = _inst("nvidia", "NVIDIA_NIM_API_KEY_2", api_key="nv-2")
        with mock.patch.object(nv, "gateway_key_activity", return_value=5000) as gw, \
                mock.patch.object(nv, "subscription_key_activity",
                                  return_value=[(6000, "opencode 会话日志")]) as sub, \
                mock.patch.object(nv, "client_activity_for_host") as host, \
                mock.patch.object(nv, "agent_last_activity") as agent:
            at, source = nv.activity_for(inst, ["m"])
        self.assertEqual(at, 6000)
        self.assertIn("opencode", source)
        gw.assert_called_once_with("nvidia", inst, models=["m"], container=None)
        sub.assert_called_once_with("nv-2", host_patterns=nv.NVIDIA_HOSTS)
        host.assert_not_called()
        agent.assert_not_called()

    def test_unconfigured_result_still_carries_activity(self):
        adapter = nv.NvidiaAdapter()
        with mock.patch.object(nv, "activity_for",
                               return_value=(4321, "LiteLLM Gateway SpendLogs")):
            result = adapter.fetch({"id": "nv", "type": "nvidia",
                                    "credentials": {}, "options": {"models": "a/b"}})
        self.assertEqual(result.status, "unconfigured")
        self.assertEqual(result.extras["lastActivityAt"], 4321)


class OpenkodoMultiKeyTests(unittest.TestCase):
    def test_second_key_reads_configured_env_and_ignores_host_fallback(self):
        inst = _inst("openkodo_plan", "OPENKODO_API_KEY_2")
        with mock.patch.dict(os.environ, {"OPENKODO_API_KEY_2": "ok_live_2"}, clear=True), \
                mock.patch.object(ok, "gateway_key_activity", return_value=5000) as gw, \
                mock.patch.object(ok, "subscription_key_activity",
                                  return_value=[(6000, "pi 客户端会话日志")]) as sub, \
                mock.patch.object(ok, "client_activity_for_host") as host:
            self.assertEqual(ok.api_key_from_instance(inst), "ok_live_2")
            extras = ok.activity_for(inst)
        self.assertEqual(extras["lastActivityAt"], 6000)
        gw.assert_called_once_with("openkodo", inst)
        sub.assert_called_once_with("ok_live_2", host_patterns=ok.OPENKODO_HOSTS)
        host.assert_not_called()


class VolcMultiKeyTests(unittest.TestCase):
    def test_second_key_skips_host_direct_activity(self):
        inst = _inst("volc_api", "VOLC_PAYG_API_KEY_2")
        with mock.patch.object(volc, "client_activity_for_host") as direct:
            self.assertEqual(volc._direct_activity("volc_api", inst), (None, None))
        direct.assert_not_called()

    def test_second_key_activity_uses_own_gateway_tag_only(self):
        inst = _inst("volc_api", "VOLC_PAYG_API_KEY_2")
        with mock.patch.object(volc, "gateway_key_activity", return_value=9000) as gw, \
                mock.patch.object(volc, "client_activity_for_host") as direct:
            at, source = volc._activity_pair("volc_api", instance=inst)
        self.assertEqual(at, 9000)
        self.assertIn("Gateway", source)
        gw.assert_called_once_with("volc_api", inst)
        direct.assert_not_called()


class AliyunMultiKeyTests(unittest.TestCase):
    def test_second_key_skips_platform_cache_and_local_sessions(self):
        inst = _inst("aliyun_coding", "QWEN_TOKEN_PLAN_KEY_2", plan_key="sk-sp-2")
        with mock.patch.object(al, "opencode_session_activity") as oc, \
                mock.patch.object(al, "codex_session_activity") as codex, \
                mock.patch.object(al, "ccswitch_activity") as proxy, \
                mock.patch.object(al, "client_activity_for_host") as host, \
                mock.patch.object(al, "gateway_key_activity", return_value=8000) as gw, \
                mock.patch.object(al, "subscription_key_activity",
                                  return_value=[(7000, "Kimi Code 会话日志")]) as sub:
            at, source = al.AliyunCodingAdapter._gateway_activity(inst)
        self.assertEqual(at, 8000)
        self.assertIn("Gateway", source)
        gw.assert_called_once_with("aliyun", inst)
        sub.assert_called_once_with("sk-sp-2", host_patterns=al.ALIYUN_PLAN_HOSTS)
        for mocked in (oc, codex, proxy, host):
            mocked.assert_not_called()

    def test_second_key_does_not_read_platform_quota_cache(self):
        inst = _inst("aliyun_coding", "QWEN_TOKEN_PLAN_KEY_2", plan_key="sk-sp-2")
        adapter = al.AliyunCodingAdapter()
        with mock.patch.object(al.qianwen_scrape, "load_cache") as cache, \
                mock.patch.object(al.AliyunCodingAdapter, "_activity_extras",
                                  return_value={}):
            result = adapter.fetch(inst)
        cache.assert_not_called()
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "partial")
        self.assertIn("第二把 Key", result.extras["apiNotice"])


class MinimaxMultiKeyTests(unittest.TestCase):
    def test_second_key_activity_ignores_local_table(self):
        inst = _inst("minimax_code", "MINIMAX_CODE_API_KEY_2")
        with mock.patch.object(mm, "local_usage_activity") as local, \
                mock.patch.object(mm, "gateway_activity", return_value=9000) as gw, \
                mock.patch.object(mm, "subscription_key_activity",
                                  return_value=[(8000, "opencode 会话日志")]) as sub:
            extras = mm.activity_for("sk-cp-2", inst)
        self.assertEqual(extras["lastActivityAt"], 9000)
        local.assert_not_called()
        gw.assert_called_once_with(inst)
        sub.assert_called_once_with("sk-cp-2", host_patterns=mm.PLAN_ACTIVITY_HOSTS)

    def test_second_key_does_not_fall_back_to_local_login_quota(self):
        inst = _inst("minimax_code", "MINIMAX_CODE_API_KEY_2",
                     subscription_key="sk-cp-bad")
        adapter = mm.MinimaxCodeAdapter()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(adapter, "_fetch_with_key",
                                  side_effect=RuntimeError("rejected")), \
                mock.patch.object(adapter, "_fetch_local_quota") as local_quota, \
                mock.patch.object(mm, "activity_for", return_value={}):
            result = adapter.fetch(inst)
        self.assertFalse(result.ok)
        self.assertIn("rejected", result.error)
        local_quota.assert_not_called()

    def test_provider_unconfigured_still_carries_keyed_activity(self):
        inst = _inst("minimax_provider", "MINIMAX_PROVIDER_API_KEY_2")
        with mock.patch.object(mm, "gateway_key_activity", return_value=8000) as gw:
            result = mm.MinimaxProviderAdapter().fetch(inst)
        self.assertEqual(result.status, "unconfigured")
        self.assertEqual(result.extras["lastActivityAt"], 8000)
        gw.assert_called_once_with("minimax_provider", inst)


if __name__ == "__main__":
    unittest.main()
