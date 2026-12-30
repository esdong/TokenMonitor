# -*- coding: utf-8 -*-
"""配额导出：实例 → 网关 Key 绑定（SCNet 账号 B + SCNet-Max 账号 A）。"""
import unittest
from unittest import mock

from tm import quota_feed


def _monitor(states, instances):
    monitor = mock.MagicMock()
    monitor.states = states
    monitor.cfg = {"instances": instances}
    # MagicMock 支持上下文管理器，这里只要 with monitor.lock 不报错
    monitor.lock = mock.MagicMock()
    return monitor


def _state(percent, key="scnet_tp_credits", ok=True, package="pkg-1"):
    return {"ok": ok, "fetchedAt": 1,
            "windows": [{"key": key, "label": "套餐额度", "used": percent,
                         "limit": 100, "unit": "Credits", "percent": percent,
                         "remaining": 100 - percent, "resetAt": 2,
                         "packageId": package}]}


class KeyEnvTests(unittest.TestCase):
    def test_scnet_account_bindings(self):
        # 账号 A 的 Token Plan 不存在；账号 A 的 scnet 免费包走 SCNET_API_KEY_MAX。
        self.assertIsNone(
            quota_feed.key_env_for({"type": "scnet_token_plan",
                                    "options": {"account": "a"}}))
        self.assertEqual(
            quota_feed.key_env_for({"type": "scnet",
                                    "options": {"account": "a", "key_env": ""}}),
            "SCNET_API_KEY_MAX")
        self.assertEqual(
            quota_feed.key_env_for({"type": "scnet_token_plan",
                                    "options": {"account": "b"}}),
            "SCNET_TOKEN_PLAN_API_KEY_2")
        self.assertEqual(
            quota_feed.key_env_for({"type": "scnet",
                                    "options": {"account": "b"}}),
            "SCNET_API_KEY_2")

    def test_explicit_override_wins(self):
        self.assertEqual(
            quota_feed.key_env_for({"type": "scnet",
                                    "options": {"account": "b",
                                                "key_env": "CUSTOM_KEY"}}),
            "CUSTOM_KEY")

    def test_unknown_account_is_not_exported(self):
        self.assertIsNone(quota_feed.key_env_for(
            {"type": "scnet", "options": {"account": "c"}}))

    def test_other_sources_keep_type_mapping(self):
        self.assertEqual(quota_feed.key_env_for({"type": "volc", "options": {}}),
                         "VOLC_PLAN_API_KEY")


class BuildFeedTests(unittest.TestCase):
    def test_only_scnet_account_b_is_exported(self):
        instances = [
            {"id": "scnet-plan", "type": "scnet_token_plan", "name": "SCNet A",
             "options": {"account": "a"}},
            {"id": "scnet-plan-b", "type": "scnet_token_plan", "name": "SCNet B",
             "options": {"account": "b"}},
        ]
        states = {"scnet-plan": _state(10.0), "scnet-plan-b": _state(90.0)}
        feed = quota_feed.build_feed(_monitor(states, instances))
        by_key = {item["keyEnv"]: item for item in feed["sources"]}
        self.assertEqual(set(by_key), {"SCNET_TOKEN_PLAN_API_KEY_2"})
        self.assertEqual(by_key["SCNET_TOKEN_PLAN_API_KEY_2"]["account"], "b")
        self.assertEqual(by_key["SCNET_TOKEN_PLAN_API_KEY_2"]["windows"][0]["percent"], 90.0)

    def test_failed_probe_is_absent(self):
        instances = [{"id": "scnet-plan-b", "type": "scnet_token_plan",
                      "options": {"account": "b"}}]
        feed = quota_feed.build_feed(_monitor(
            {"scnet-plan-b": _state(90.0, ok=False)}, instances))
        self.assertEqual(feed["sources"], [])

    def test_unmapped_account_is_absent(self):
        instances = [{"id": "scnet-plan-c", "type": "scnet_token_plan",
                      "options": {"account": "c"}}]
        feed = quota_feed.build_feed(_monitor(
            {"scnet-plan-c": _state(50.0)}, instances))
        self.assertEqual(feed["sources"], [])

    def test_scnet_model_tags_pass_through(self):
        """免费额度窗口的模型边界/付费溢出/到期语义必须原样导出。"""
        instances = [{"id": "scnet-api-b", "type": "scnet", "name": "SCNet B",
                      "options": {"account": "b"}}]
        state = {"ok": True, "fetchedAt": 1, "windows": [
            {"key": "scnet_free_quota", "label": "GLM-5.3-Flash 免费额度",
             "used": 10, "limit": 10, "unit": "tokens", "percent": 100,
             "remaining": 0, "resetAt": 2, "packageId": "GLM-5.3-Flash",
             "model": "GLM-5.3-Flash", "overage": "paid", "expiryOnly": True},
            {"key": "scnet_free_quota", "label": "SCNet-Max 免费额度",
             "used": 5, "limit": 30, "unit": "tokens", "percent": 16.67,
             "remaining": 25, "resetAt": 3, "packageId": "SCNet-Max",
             "model": "SCNet-Max", "overage": "paid", "expiryOnly": True},
        ]}
        feed = quota_feed.build_feed(_monitor({"scnet-api-b": state}, instances))
        item = feed["sources"][0]
        self.assertEqual(item["keyEnv"], "SCNET_API_KEY_2")
        windows = {w["model"]: w for w in item["windows"]}
        self.assertEqual(set(windows), {"GLM-5.3-Flash", "SCNet-Max"})
        self.assertEqual(windows["GLM-5.3-Flash"]["percent"], 100)
        self.assertEqual(windows["SCNet-Max"]["packageId"], "SCNet-Max")
        self.assertEqual(windows["SCNet-Max"]["overage"], "paid")
        self.assertTrue(windows["SCNet-Max"]["expiryOnly"])


if __name__ == "__main__":
    unittest.main()
