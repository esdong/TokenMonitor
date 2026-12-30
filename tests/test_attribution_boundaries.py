"""「模型用量检查路径 / 上次调用」归因边界测试。

覆盖本轮审计新增的两类能力（全部使用临时文件与 mock，不读本机日志）：
- 同一 host 多张卡按 path / 模型清单 / provider 名隔离（SCNet 两卡、火山两卡等）；
- 适配器把客户端直连日志纳入「上次调用」，与 LiteLLM 网关取最新。
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources as src  # noqa: E402
import sources.kimi as kimi  # noqa: E402
import sources.volc as volc  # noqa: E402

SCNET_HOST = "api.scnet.cn"
SCNET_BASE = "https://api.scnet.cn/api/llm/anthropic/v1"
ARK_PLAN = "https://ark.cn-beijing.volces.com/api/plan/v1"
ARK_API = "https://ark.cn-beijing.volces.com/api/v3"
QIANWEN_HOSTS = ("token-plan.*maas.qianwenaiapi.com",)


class AttributionFilterHelperTests(unittest.TestCase):
    def test_url_matches_host_and_path_together(self):
        self.assertTrue(src._url_matches(ARK_PLAN, volc.VOLC_HOSTS, volc.VOLC_PLAN_PATHS))
        self.assertFalse(src._url_matches(ARK_PLAN, volc.VOLC_HOSTS, volc.VOLC_API_PATHS))
        self.assertTrue(src._url_matches(ARK_API, volc.VOLC_HOSTS, volc.VOLC_API_PATHS))
        self.assertFalse(src._url_matches(ARK_API, volc.VOLC_HOSTS, volc.VOLC_PLAN_PATHS))
        compatible = "https://ark.cn-beijing.volces.com/api/compatible/v1"
        self.assertTrue(src._url_matches(compatible, volc.VOLC_HOSTS, volc.VOLC_API_PATHS))
        # 空 path_patterns = 只校验 host
        self.assertTrue(src._url_matches("https://api.scnet.cn/x", (SCNET_HOST,)))
        # host 用全等/通配，不做子串匹配
        self.assertFalse(src._url_matches("https://api.scnet.cn.evil.invalid/x", (SCNET_HOST,)))

    def test_config_mentions_models_forms(self):
        self.assertTrue(src._config_mentions_models({"models": {"Auto": {}}}, ("Auto",)))
        self.assertTrue(src._config_mentions_models(
            {"models": {"provider/Auto": {}}}, ("Auto",)))
        self.assertTrue(src._config_mentions_models(
            {"env": {"MODEL": "SCNet-Max[1m]"}}, ("SCNet-Max",)))
        self.assertTrue(src._config_mentions_models(
            {"models": [{"id": "DeepSeek-V4.1-Flash-1017"}]}, ("DeepSeek-V4.1-Flash-1017",)))
        self.assertFalse(src._config_mentions_models({"models": {"Other": {}}}, ("Auto",)))
        self.assertFalse(src._config_mentions_models({"models": {"Auto": {}}}, ()))

    def test_provider_selected_model_or_name_pattern(self):
        config_tp = {"options": {"baseURL": SCNET_BASE}, "models": {"Auto": {}}}
        config_api = {"options": {"baseURL": SCNET_BASE}, "models": {"SCNet-Max": {}}}
        self.assertTrue(src._provider_selected(config_tp, "scnet-token-plan"))
        self.assertTrue(src._provider_selected(config_tp, "scnet-token-plan", models=("Auto",)))
        self.assertFalse(src._provider_selected(config_api, "scnet-api", models=("Auto",)))
        self.assertFalse(src._provider_selected(
            config_api, "scnet-api", models=("Auto",), name_patterns=("scnet-token-plan",)))
        self.assertTrue(src._provider_selected(
            config_api, "scnet-api", models=("Auto",), name_patterns=("scnet-api",)))
        # cc-switch 代理镜像行可能只有 baseURL + apiKey，名字模式仍须命中
        mirror = {"options": {"baseURL": SCNET_BASE, "apiKey": "k"}}
        self.assertTrue(src._provider_selected(
            mirror, "cc-switch-scnet-api", name_patterns=("cc-switch-scnet-*",)))

    def test_collect_urls_extracts_from_embedded_toml_text(self):
        embedded = (
            'model_provider = "ark-api"\n'
            '[model_providers.ark-api]\n'
            f'base_url = "{ARK_PLAN}"\n')
        urls = list(src._collect_urls({"config": embedded, "other": ["http://a.invalid/x"]}))
        self.assertIn(ARK_PLAN, urls)
        self.assertIn("http://a.invalid/x", urls)


class ClientConfigBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.missing = self.root / "does-not-exist"

    def _ccswitch_db(self, rows):
        path = self.root / "cc-switch.db"
        connection = sqlite3.connect(path)
        connection.execute("CREATE TABLE providers (id TEXT, settings_config TEXT)")
        for provider_id, config in rows:
            connection.execute(
                "INSERT INTO providers VALUES(?,?)", (provider_id, json.dumps(config)))
        connection.commit()
        connection.close()
        return path

    def test_ccswitch_provider_ids_split_by_mode_path_and_name(self):
        embedded_api = (
            'model_provider = "ark-api"\n'
            '[model_providers.ark-api]\n'
            f'base_url = "{ARK_API}"\n')
        db = self._ccswitch_db([
            ("scnet-token-plan", {"options": {"baseURL": SCNET_BASE,
                                              "models": {"Auto": {}}}}),
            ("scnet-api", {"options": {"baseURL": SCNET_BASE,
                                       "models": {"SCNet-Max": {}}}}),
            ("volc-plan", {"config": {"raw": f'base_url = "{ARK_PLAN}"'}}),
            ("volc-api-toml", {"config": embedded_api}),
            ("ark-proxy", {"options": {"baseURL": ARK_API, "apiKey": "k"}}),
        ])
        tp = src.ccswitch_provider_ids_for_host(
            (SCNET_HOST,), db, models=("Auto",),
            name_patterns=("scnet-token-plan", "cc-switch-scnet-tp"))
        self.assertEqual(tp, {"scnet-token-plan"})
        api = src.ccswitch_provider_ids_for_host(
            (SCNET_HOST,), db, models=("SCNet-Max",),
            name_patterns=("scnet-api", "cc-switch-scnet-api"))
        self.assertEqual(api, {"scnet-api"})
        plan = src.ccswitch_provider_ids_for_host(
            volc.VOLC_HOSTS, db, path_patterns=volc.VOLC_PLAN_PATHS)
        self.assertEqual(plan, {"volc-plan"})
        api_path = src.ccswitch_provider_ids_for_host(
            volc.VOLC_HOSTS, db, path_patterns=volc.VOLC_API_PATHS)
        self.assertEqual(api_path, {"volc-api-toml", "ark-proxy"})
        # 给了 name_patterns 时，模型/名字都不匹配的代理行被排除
        self.assertEqual(
            src.ccswitch_provider_ids_for_host(
                volc.VOLC_HOSTS, db, path_patterns=volc.VOLC_API_PATHS,
                name_patterns=("ark-proxy",)),
            {"ark-proxy"})

    def test_zcode_template_endpoint_and_explicit_override(self):
        builtin = self.root / "builtin.json"
        builtin.write_text(json.dumps({"config": {"providerConfigRules": {"templateRules": [
            {"templateId": "tpl-plan", "config": {"api": {
                "baseUrl": "https://ark.cn-beijing.volces.com/api/plan"}}},
            {"templateId": "tpl-api", "config": {"api": {
                "baseUrl": "https://ark.cn-beijing.volces.com/api/v3"}}},
        ]}}}), encoding="utf-8")
        config = self.root / "provider_config.json"
        config.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [
            {"providerId": "volc-plan-tpl", "providerName": "火山 Agent Plan",
             "templateId": "tpl-plan", "config": {}},
            {"providerId": "volc-api-explicit", "providerName": "火山 API",
             "templateId": "tpl-api",
             "config": {"api": {"baseUrl": "https://ark.cn-beijing.volces.com/api/compatible"}}},
            {"providerId": "volc-plan-explicit", "templateId": "tpl-api",
             "config": {"api": {"baseUrl": ARK_PLAN}}},
            {"providerId": "qwen-random", "providerName": "千问AI平台 Token Plan",
             "templateId": "unknown", "config": {"api": {
                 "baseUrl": "https://token-plan.maas.qianwenaiapi.com/apps/anthropic/v1"}}},
        ]}}}), encoding="utf-8")
        templates = src.zcode_template_base_urls(builtin)
        plan = src.zcode_provider_ids_for_host(
            volc.VOLC_HOSTS, config, path_patterns=volc.VOLC_PLAN_PATHS, templates=templates)
        self.assertEqual(plan, {"volc-plan-tpl", "volc-plan-explicit"})
        api_path = src.zcode_provider_ids_for_host(
            volc.VOLC_HOSTS, config, path_patterns=volc.VOLC_API_PATHS, templates=templates)
        self.assertEqual(api_path, {"volc-api-explicit"})
        # 省略 api.baseUrl 时默认读取 zcode_template_base_urls()
        with mock.patch.object(src, "zcode_template_base_urls",
                               return_value={"tpl-plan": "https://ark.cn-beijing.volces.com/api/plan"}
                               ) as loader:
            got = src.zcode_provider_ids_for_host(
                volc.VOLC_HOSTS, config, path_patterns=volc.VOLC_PLAN_PATHS)
        loader.assert_called_once_with()
        self.assertIn("volc-plan-tpl", got)
        # providerName 命中也算（providerId 随机时）
        qwen = src.zcode_provider_ids_for_host(
            QIANWEN_HOSTS, config, name_patterns=("*Token Plan*",))
        self.assertEqual(qwen, {"qwen-random"})

    def test_opencode_pi_provider_ids_filtered_by_model_and_name(self):
        config = self.root / "opencode.json"
        config.write_text(json.dumps({"provider": {
            "scnet-token-plan": {"options": {"baseURL": SCNET_BASE},
                                 "models": {"Auto": {}}},
            "scnet-api": {"options": {"baseURL": SCNET_BASE},
                          "models": {"SCNet-Max": {}}},
            "volc-plan": {"options": {"baseURL": ARK_PLAN}},
            "volc-api": {"options": {"baseURL": ARK_API}},
        }}), encoding="utf-8")
        self.assertEqual(
            src._client_provider_ids(
                config, "provider", (SCNET_HOST,), models=("Auto",),
                name_patterns=("scnet-token-plan",)),
            {"scnet-token-plan"})
        self.assertEqual(
            src._client_provider_ids(
                config, "provider", volc.VOLC_HOSTS,
                path_patterns=volc.VOLC_PLAN_PATHS),
            {"volc-plan"})
        self.assertEqual(
            src._client_provider_ids(
                config, "provider", volc.VOLC_HOSTS,
                path_patterns=volc.VOLC_API_PATHS),
            {"volc-api"})
        # pi 配置同一套 scanner（section=providers）
        pi_config = self.root / "models.json"
        pi_config.write_text(json.dumps({"providers": {
            "cc-switch-scnet-tp": {"baseUrl": SCNET_BASE, "models": [{"id": "Auto"}]},
            "cc-switch-scnet-api": {"baseUrl": SCNET_BASE, "models": [{"id": "SCNet-Max"}]},
        }}), encoding="utf-8")
        self.assertEqual(
            src._client_provider_ids(
                pi_config, "providers", (SCNET_HOST,), models=("SCNet-Max",),
                name_patterns=("cc-switch-scnet-api",)),
            {"cc-switch-scnet-api"})

    def test_kimi_prefixes_split_by_name_and_path(self):
        config = self.root / "kimi-config.toml"
        config.write_text(
            '[providers."cc-switch-scnet-tp"]\n'
            f'base_url = "{SCNET_BASE}"\n\n'
            '[providers.cc-switch-scnet-api]\n'
            f'base_url = "{SCNET_BASE}"\n\n'
            '[providers.ark-plan]\n'
            f'base_url = "{ARK_PLAN}"\n\n'
            '[providers.ark-api]\n'
            f'base_url = "{ARK_API}"\n', encoding="utf-8")
        self.assertEqual(
            src.kimi_provider_prefixes_for_host(
                (SCNET_HOST,), config, name_patterns=("cc-switch-scnet-tp",)),
            {"cc-switch-scnet-tp/"})
        self.assertEqual(
            src.kimi_provider_prefixes_for_host(
                volc.VOLC_HOSTS, config, path_patterns=volc.VOLC_PLAN_PATHS),
            {"ark-plan/"})
        self.assertEqual(
            src.kimi_provider_prefixes_for_host(
                volc.VOLC_HOSTS, config, path_patterns=volc.VOLC_API_PATHS),
            {"ark-api/"})

    def test_secret_provider_lookup_honors_path_filter(self):
        config = self.root / "opencode.json"
        config.write_text(json.dumps({"provider": {
            "scnet-plan": {"options": {"apiKey": "secret-only", "baseURL": SCNET_BASE}},
        }}), encoding="utf-8")
        common = dict(opencode_config=config, pi_config=self.missing,
                      kimi_config=self.missing, zcode_config=self.missing,
                      ccswitch_db=False, host_patterns=(SCNET_HOST,))
        self.assertEqual(
            src.client_provider_keys_for_secret("secret-only", path_patterns=("/api/other*",),
                                                **common),
            {})
        self.assertEqual(
            src.client_provider_keys_for_secret("secret-only", path_patterns=("/api/llm*",),
                                                **common).get("opencode"),
            {"scnet-plan"})

    def test_client_activity_for_host_propagates_filters(self):
        config = self.root / "opencode.json"
        config.write_text(json.dumps({"provider": {
            "scnet-token-plan": {"options": {"baseURL": SCNET_BASE},
                                 "models": {"Auto": {}}},
            "scnet-api": {"options": {"baseURL": SCNET_BASE},
                          "models": {"SCNet-Max": {}}},
            "volc-plan": {"options": {"baseURL": ARK_PLAN}},
            "volc-api": {"options": {"baseURL": ARK_API}},
        }}), encoding="utf-8")
        common = dict(opencode_config=config, opencode_db=self.missing,
                      pi_config=self.missing, pi_sessions=self.missing,
                      kimi_config=self.missing, kimi_sessions=self.missing,
                      codex_config=self.missing, codex_sessions=self.missing,
                      zcode_config=self.missing, ccswitch_db=self.missing,
                      orca_db=self.missing)
        with mock.patch.object(src, "opencode_session_activity", return_value=7000) as reader:
            found = src.client_activity_for_host(
                (SCNET_HOST,), models=("Auto",),
                name_patterns=("scnet-token-plan",), **common)
        reader.assert_called_once_with(self.missing,
                                       provider_ids=("scnet-token-plan",), days=30)
        self.assertIn((7000, "opencode 会话日志（providerID 精确匹配）"), found)
        with mock.patch.object(src, "opencode_session_activity", return_value=7300) as reader:
            found = src.client_activity_for_host(
                volc.VOLC_HOSTS, path_patterns=volc.VOLC_PLAN_PATHS, **common)
        reader.assert_called_once_with(self.missing, provider_ids=("volc-plan",), days=30)
        self.assertIn((7300, "opencode 会话日志（providerID 精确匹配）"), found)


class VolcActivityBoundaryTests(unittest.TestCase):
    def test_direct_activity_splits_plan_and_api_paths(self):
        with mock.patch.object(
                volc, "client_activity_for_host",
                return_value=[(1000, "opencode 会话日志"),
                              (2000, "cc-switch 请求日志")]) as direct:
            at, source = volc._direct_activity("volc")
        direct.assert_called_once_with(volc.VOLC_HOSTS, path_patterns=volc.VOLC_PLAN_PATHS)
        self.assertEqual(at, 2000)
        self.assertIn("Agent Plan 端点", source)
        with mock.patch.object(
                volc, "client_activity_for_host",
                return_value=[(3000, "pi 客户端会话日志")]) as direct:
            at, source = volc._direct_activity("volc_api")
        direct.assert_called_once_with(volc.VOLC_HOSTS, path_patterns=volc.VOLC_API_PATHS)
        self.assertEqual(at, 3000)
        self.assertIn("API 按量端点", source)

    def test_direct_activity_failure_returns_none(self):
        with mock.patch.object(volc, "client_activity_for_host",
                               side_effect=RuntimeError("boom")):
            self.assertEqual(volc._direct_activity("volc"), (None, None))

    def test_activity_pair_takes_newest_of_gateway_direct_and_extra(self):
        with mock.patch.object(volc, "gateway_key_activity", return_value=5000), \
                mock.patch.object(volc, "_direct_activity",
                                  return_value=(7000, "直连日志")):
            at, source = volc._activity_pair("volc")
        self.assertEqual((at, source), (7000, "直连日志"))
        with mock.patch.object(volc, "gateway_key_activity", return_value=9000), \
                mock.patch.object(volc, "_direct_activity",
                                  return_value=(7000, "直连日志")):
            at, source = volc._activity_pair("volc_api")
        self.assertEqual(at, 9000)
        self.assertIn("LiteLLM Gateway", source)
        with mock.patch.object(volc, "gateway_key_activity", return_value=5000), \
                mock.patch.object(volc, "_direct_activity",
                                  return_value=(7000, "直连日志")):
            at, source = volc._activity_pair(
                "volc_api", [(8000, "Kimi Code 会话日志 usage.record（火山 API 直连）")])
        self.assertEqual(at, 8000)
        self.assertIn("Kimi Code", source)
        with mock.patch.object(volc, "gateway_key_activity", return_value=None), \
                mock.patch.object(volc, "_direct_activity",
                                  return_value=(None, None)):
            self.assertEqual(volc._activity_pair("volc"), (None, None))

    def test_unconfigured_cards_still_carry_direct_activity(self):
        with mock.patch.object(volc, "gateway_key_activity", return_value=5000), \
                mock.patch.object(volc, "client_activity_for_host",
                                  return_value=[(6000, "pi 客户端会话日志")]):
            result = volc.VolcAdapter().fetch({"credentials": {}})
        self.assertEqual(result.status, "unconfigured")
        self.assertEqual(result.extras["lastActivityAt"], 6000)
        self.assertIn("Agent Plan 端点", result.extras["activitySource"])
        with mock.patch.object(volc, "gateway_key_activity", return_value=5000), \
                mock.patch.object(volc, "client_activity_for_host",
                                  return_value=[(6100, "opencode 会话日志")]):
            result = volc.VolcApiAdapter().fetch({"credentials": {}})
        self.assertEqual(result.status, "unconfigured")
        self.assertEqual(result.extras["lastActivityAt"], 6100)
        self.assertIn("API 按量端点", result.extras["activitySource"])


class KimiActivityAggregationTests(unittest.TestCase):
    def _fetch(self, *, wire=None, clients=(), gateway=None, client_error=None):
        adapter = kimi.KimiAdapter()
        client_patch = (mock.patch.object(kimi, "subscription_key_activity",
                                          side_effect=client_error)
                        if client_error is not None else
                        mock.patch.object(kimi, "subscription_key_activity",
                                          return_value=list(clients)))
        with mock.patch.object(adapter, "_fetch_api_usage",
                               return_value=(None, "api err", None, None)), \
                mock.patch.object(kimi, "kimi_wire_activity", return_value=wire), \
                mock.patch.object(kimi, "gateway_key_activity",
                                  return_value=gateway), \
                client_patch as client:
            result = adapter.fetch({
                "credentials": {"api_key": "fake-key"},
                "options": {"use_cli_usage": "off"},
            })
        return result, client

    def test_newest_client_activity_wins_over_session_and_gateway(self):
        result, client = self._fetch(
            wire=5000, clients=[(6000, "pi 客户端会话日志（provider 精确匹配）")], gateway=5500)
        self.assertEqual(result.extras["lastActivityAt"], 6000)
        self.assertIn("pi 客户端会话日志", result.extras["activitySource"])
        client.assert_called_once_with("fake-key",
                                       host_patterns=("api.kimi.com", "api.kimi.ai"),
                                       path_patterns=("/coding*",))

    def test_gateway_wins_when_newer_than_client_sources(self):
        result, _ = self._fetch(
            wire=5000, clients=[(5500, "opencode 会话日志")], gateway=7000)
        self.assertEqual(result.extras["lastActivityAt"], 7000)
        self.assertIn("LiteLLM Gateway", result.extras["activitySource"])

    def test_client_lookup_failure_does_not_drop_other_sources(self):
        result, _ = self._fetch(wire=5000, gateway=6000, client_error=RuntimeError("boom"))
        self.assertEqual(result.extras["lastActivityAt"], 6000)
        self.assertIn("LiteLLM Gateway", result.extras["activitySource"])

    def test_no_candidates_writes_nothing(self):
        result, _ = self._fetch()
        self.assertNotIn("lastActivityAt", result.extras)
        self.assertNotIn("activitySource", result.extras)


if __name__ == "__main__":
    unittest.main()
