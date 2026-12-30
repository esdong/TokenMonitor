"""活动归因：Gateway 实际部署、fallback 与跨来源隔离。"""
import datetime as dt
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources.litellm_activity as gateway  # noqa: E402
import sources.nvidia as nv  # noqa: E402
from tm.scheduler import Monitor  # noqa: E402


class LiteLLMAttributionTests(unittest.TestCase):
    def setUp(self):
        gateway._CACHE.clear()

    def test_source_by_actual_api_base(self):
        cases = {
            "https://integrate.api.nvidia.com/v1": "nvidia",
            "https://integrate.api.nvidia.com/v1/responses": "nvidia",
            "https://api.kimi.com/coding/v1/messages": "kimi",
            "https://api.kimi.ai/coding/v1/": "kimi",
            "https://ark.cn-beijing.volces.com/api/plan/v1/messages": "volc",
            "https://ark.cn-beijing.volces.com/api/v3/responses": "volc_api",
            "https://api.deepseek.com/anthropic/v1/messages": "deepseek",
            "https://open.bigmodel.cn/api/coding/paas/v4": "bigmodel_plan",
            # GLM Coding Plan 的 Claude Code 端点（LiteLLM plan-glm-*-zhipu 实测走它）
            "https://open.bigmodel.cn/api/anthropic": "bigmodel_plan",
            "https://open.bigmodel.cn/api/anthropic/v1/messages": "bigmodel_plan",
            "https://api.z.ai/api/anthropic/v1/messages": "bigmodel_plan",
            # 通用按量端点 /api/paas/v4 不属于 Coding Plan 套餐卡
            "https://open.bigmodel.cn/api/paas/v4": None,
            "https://open.bigmodel.cn/api/paas/v4/chat/completions": None,
            "https://token-plan.cn-beijing.maas.aliyuncs.com/apps/anthropic": "aliyun",
            "https://token-plan.sg-beijing.maas.aliyuncs.com/apps/openai": "aliyun",
            "https://token-plan.maas.qianwenaiapi.com/compatible-mode/v1": "aliyun",
            "https://coding.dashscope.aliyuncs.com/apps/anthropic": "aliyun",
            # OpenCode Go 付费订阅走 LiteLLM 的 /inference/go 部署
            "https://opencode.ai/inference/go/openai/v1": "opencode_go",
            "https://opencode.ai/inference/go/v1/usage": "opencode_go",
            # 同 host 的其它路径（免费池/官网）不是 Go 订阅，不能混算
            "https://opencode.ai/zen/v1": None,
            "https://opencode.ai/": None,
            # 通用 dashscope 是按量计费体系（sk- Key），不能归到套餐来源
            "https://dashscope.aliyuncs.com/apps/anthropic": None,
            "https://dashscope.aliyuncs.com/compatible-mode/v1": None,
            "https://gateway.example.com/v1": None,
        }
        for api_base, expected in cases.items():
            self.assertEqual(gateway.source_of(api_base), expected, api_base)

    def test_actual_deployment_wins_and_other_sources_are_isolated(self):
        rows = [
            {"at": 300, "model": "openai/moonshotai/kimi-k3.1-pro",
             "api_base": "https://integrate.api.nvidia.com/v1", "call_type": "acompletion"},
            {"at": 900, "model": "openai/moonshotai/kimi-k3.1-pro",
             "api_base": "https://integrate.api.nvidia.com/v1", "call_type": "health_check"},
            {"at": 700, "model": "openai/k3.1-pro",
             "api_base": "https://api.kimi.com/coding/v1", "call_type": "acompletion"},
            {"at": 800, "model": "anthropic/kimi-k3.1-pro",
             "api_base": "https://ark.cn-beijing.volces.com/api/plan/v1/messages",
             "call_type": "acompletion"},
        ]
        with mock.patch.object(gateway, "_rows", return_value=rows):
            self.assertEqual(
                gateway.last_activity("nvidia", ["moonshotai/kimi-k3.1-pro"]), 300)
            self.assertEqual(gateway.last_activity("kimi"), 700)
            self.assertEqual(gateway.last_activity("volc"), 800)
            self.assertIsNone(gateway.last_activity("volc_api"))

    def test_bigmodel_anthropic_endpoint_wins_and_payg_is_excluded(self):
        rows = [
            {"at": 9100, "model": "anthropic/glm-5.3",
             "api_base": "https://open.bigmodel.cn/api/anthropic/v1/messages",
             "call_type": "acompletion"},
            {"at": 9200, "model": "openai/glm-5.3",
             "api_base": "https://open.bigmodel.cn/api/paas/v4",
             "call_type": "acompletion"},
        ]
        with mock.patch.object(gateway, "_rows", return_value=rows):
            self.assertEqual(gateway.last_activity("bigmodel_plan"), 9100)

    def test_alias_is_not_guessed_as_nvidia(self):
        rows = [
            {"at": 900, "model": "plan/kimi-k3.1-pro",
             "api_base": "https://integrate.api.nvidia.com/v1", "call_type": "acompletion"},
            {"at": 500, "model": "moonshotai/kimi-k3.1-pro",
             "api_base": "https://integrate.api.nvidia.com/v1", "call_type": "acompletion"},
        ]
        with mock.patch.object(gateway, "_rows", return_value=rows):
            self.assertEqual(
                gateway.last_activity("nvidia", ["moonshotai/kimi-k3.1-pro"]), 500)

    def test_query_parser_and_cache(self):
        payload = "\n".join([
            json.dumps({"at": 1234, "model": "openai/moonshotai/kimi-k3.1-pro",
                        "api_base": "https://integrate.api.nvidia.com/v1",
                        "call_type": "acompletion"}),
            "not-json",
            json.dumps({"at": 0, "model": "bad"}),
        ])
        completed = SimpleNamespace(returncode=0, stdout=payload, stderr="")
        with mock.patch.object(gateway.shutil, "which", return_value="docker"), \
                mock.patch.object(gateway.subprocess, "run", return_value=completed) as run:
            rows = gateway._query("litellm-postgres")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["at"], 1234)
        command = run.call_args.args[0]
        self.assertIn("LiteLLM_SpendLogs", command[-1])
        self.assertNotIn("INSERT", gateway._QUERY.upper())
        self.assertNotIn("UPDATE", gateway._QUERY.upper())
        self.assertNotIn("DELETE", gateway._QUERY.upper())
        self.assertIn("health", gateway._QUERY.lower())

        clock = {"now": 1000}
        calls = []

        def query(_container):
            calls.append(1)
            return [{"at": 1, "model": "m", "api_base": "x", "call_type": "acompletion"}]

        with mock.patch.object(gateway, "now_ms", side_effect=lambda: clock["now"]), \
                mock.patch.object(gateway, "_query", side_effect=query):
            self.assertEqual(len(gateway._rows("c")), 1)
            self.assertEqual(len(gateway._rows("c")), 1)
            self.assertEqual(len(calls), 1)
            clock["now"] += gateway.CACHE_TTL_MS + 1
            self.assertEqual(len(gateway._rows("c")), 1)
            self.assertEqual(len(calls), 2)

    def test_query_failure_is_silent(self):
        with mock.patch.object(gateway.shutil, "which", return_value="docker"), \
                mock.patch.object(gateway.subprocess, "run",
                                  side_effect=gateway.subprocess.TimeoutExpired("docker", 1)):
            self.assertEqual(gateway._query("litellm-postgres"), [])

    def test_micro_calls_excluded_by_sql_threshold(self):
        # 2026-12-01 用户指令：微型连通性探测（实测 21–39 tokens 的成簇请求）不计入
        # “上次调用”。过滤必须在 SQL WHERE 内（分区才能取到“最新非微型调用”），
        # 且 total_tokens 为 NULL 的未知行不误伤。
        self.assertIn(
            f'("total_tokens" IS NULL OR "total_tokens" >= {gateway.MICRO_CALL_MAX_TOKENS})',
            gateway._QUERY)

    def test_query_projects_model_id_used_by_outer_json(self):
        # 外层 json_build_object 读取 model_id；CTE 漏投影会让整条 SQL 报
        # column "model_id" does not exist（_run_sql 静默返回 []），所有来源的
        # 「上次调用」会一起变成 None。2026-12-14 实测踩过。
        columns = gateway._QUERY.split("ROW_NUMBER", 1)[0].split("SELECT", 1)[1]
        self.assertIn("model_id", columns)


class GatewayDeploymentTagTests(unittest.TestCase):
    """同一 api_base 被多个账号共用时，按 deployment 边界归因。"""

    def setUp(self):
        gateway._CACHE.clear()
        gateway._TAG_CACHE.clear()

    def test_last_activity_filters_by_deployment_id(self):
        rows = [
            {"at": 100, "model": "openai/SCNet-Max",
             "model_id": "plan-glm-flash-scnetmax",
             "api_base": "https://api.scnet.cn/api/llm/v1", "call_type": "acompletion"},
            {"at": 200, "model": "openai/SCNet-Max",
             "model_id": "plan-glm-flash-scnetmax2",
             "api_base": "https://api.scnet.cn/api/llm/v1", "call_type": "acompletion"},
        ]
        with mock.patch.object(gateway, "_rows", return_value=rows):
            self.assertEqual(gateway.last_activity(
                "scnet", model_ids=["plan-glm-flash-scnetmax"]), 100)
            self.assertEqual(gateway.last_activity(
                "scnet", model_ids=["plan-glm-flash-scnetmax2"]), 200)
            self.assertEqual(gateway.last_activity("scnet"), 200)

    def test_deployment_ids_by_tag_parses_rows(self):
        payload = "\n".join([
            json.dumps({"model_id": "plan-glm-flash-scnetmax", "tag": "a"}),
            json.dumps({"model_id": "plan-glm-flash-scnetmax2", "tag": "b"}),
            json.dumps({"model_id": "plan-scnet-max", "tag": "a"}),
        ])
        completed = SimpleNamespace(returncode=0, stdout=payload, stderr="")
        with mock.patch.object(gateway.shutil, "which", return_value="docker"), \
                mock.patch.object(gateway.subprocess, "run", return_value=completed) as run:
            tags = gateway.deployment_ids_by_tag("scnet_account")
        self.assertEqual(tags["a"], ["plan-glm-flash-scnetmax", "plan-scnet-max"])
        self.assertEqual(tags["b"], ["plan-glm-flash-scnetmax2"])
        self.assertIn("scnet_account", run.call_args.args[0][-1])

    def test_deployment_ids_by_tag_rejects_bad_field(self):
        self.assertEqual(gateway.deployment_ids_by_tag("x; DROP TABLE"), {})


class OpencodeGoActivityTests(unittest.TestCase):
    """Go 订阅：调用时间按该卡 key_env 对应的 LiteLLM Go 部署归因。

    两把 Go Key（OPENCODE_GO_API_KEY / OPENCODE_GO_API_KEY_2）同 host 同路径，
    必须按 deployment 的 model_info.key_env 分开，不能共用同一个 last_activity。
    """

    TAGS = {
        "OPENCODE_GO_API_KEY": ["plan-glm-53-go", "plan-ds-flash-go"],
        "OPENCODE_GO_API_KEY_2": ["plan-glm-53-go2", "plan-ds-flash-go2"],
    }
    GO1 = {"options": {"key_env": "OPENCODE_GO_API_KEY"}}
    GO2 = {"options": {"key_env": "OPENCODE_GO_API_KEY_2"}}

    def test_success_carries_gateway_activity_of_own_deployments(self):
        import sources.opencode_go as og
        adapter = og.OpencodeGoAdapter()
        result = og.Result(ok=True, status="ok",
                           windows=[{"key": "five_hour", "label": "5小时", "percent": 43}])
        with mock.patch.object(adapter, "_fetch", return_value=result), \
                mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                                  return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity",
                                  return_value=5000) as last, \
                mock.patch.object(og, "opencode_session_activity", return_value=None):
            got = adapter.fetch({"credentials": {"api_key": "k"},
                                 "options": {"key_env": "OPENCODE_GO_API_KEY"}})
        self.assertEqual(got.extras["lastActivityAt"], 5000)
        self.assertIn("LiteLLM", got.extras["activitySource"])
        self.assertIn("OPENCODE_GO_API_KEY", got.extras["activitySource"])
        last.assert_called_once_with("opencode_go",
                                     model_ids=["plan-glm-53-go", "plan-ds-flash-go"])

    def test_two_go_keys_do_not_share_gateway_activity(self):
        import sources.opencode_go as og
        calls = []

        def last(source, model_ids=()):
            calls.append((source, list(model_ids)))
            return 5000 if "plan-glm-53-go2" not in model_ids else 9000

        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", side_effect=last), \
                mock.patch.object(og, "opencode_session_activity", return_value=None):
            go1 = og.activity_for(self.GO1)
            go2 = og.activity_for(self.GO2)
        self.assertEqual(go1["lastActivityAt"], 5000)
        self.assertEqual(go2["lastActivityAt"], 9000)
        self.assertIn("OPENCODE_GO_API_KEY", go1["activitySource"])
        self.assertIn("OPENCODE_GO_API_KEY_2", go2["activitySource"])
        self.assertEqual(calls, [
            ("opencode_go", ["plan-glm-53-go", "plan-ds-flash-go"]),
            ("opencode_go", ["plan-glm-53-go2", "plan-ds-flash-go2"]),
        ])

    def test_missing_key_tag_fails_closed(self):
        import sources.opencode_go as og
        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity") as last, \
                mock.patch.object(og, "opencode_session_activity", return_value=None):
            extras = og.activity_for({"options": {"key_env": "OPENCODE_GO_OTHER"}})
        self.assertEqual(extras, {})
        last.assert_not_called()

    def test_unsubscribed_result_still_carries_activity(self):
        import sources.opencode_go as og
        adapter = og.OpencodeGoAdapter()
        signed_out = og.Result(ok=False, status="unsubscribed", error="403")
        with mock.patch.object(adapter, "_fetch", return_value=signed_out), \
                mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                                  return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=7000), \
                mock.patch.object(og, "opencode_session_activity", return_value=None):
            got = adapter.fetch({"credentials": {"api_key": "k"}})
        self.assertEqual(got.status, "unsubscribed")
        self.assertEqual(got.extras["lastActivityAt"], 7000)

    def test_no_activity_writes_nothing(self):
        import sources.opencode_go as og
        adapter = og.OpencodeGoAdapter()
        result = og.Result(ok=True, status="ok",
                           windows=[{"key": "five_hour", "label": "5小时", "percent": 1}])
        with mock.patch.object(adapter, "_fetch", return_value=result), \
                mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                                  return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=None), \
                mock.patch.object(og, "opencode_session_activity", return_value=None):
            got = adapter.fetch({"credentials": {"api_key": "k"}})
        self.assertNotIn("lastActivityAt", got.extras)
        self.assertNotIn("activitySource", got.extras)

    def test_opencode_go_session_is_newest_source_with_provider_filter(self):
        import sources.opencode_go as og
        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=5000), \
                mock.patch.object(og, "opencode_session_activity",
                                  return_value=8000) as session:
            extras = og.activity_for(self.GO1)
        self.assertEqual(extras["lastActivityAt"], 8000)
        self.assertIn("opencode", extras["activitySource"])
        session.assert_called_once_with(provider_ids=("opencode-go",))

    def test_second_key_ignores_unkeyed_opencode_session(self):
        """opencode 会话日志没有 Key 维度，第二把 Key 的卡片不能借用它。"""
        import sources.opencode_go as og
        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=None), \
                mock.patch.object(og, "opencode_session_activity",
                                  return_value=8000) as session:
            extras = og.activity_for(self.GO2)
        self.assertEqual(extras, {})
        session.assert_not_called()

    def test_gateway_still_wins_when_newer_than_session(self):
        import sources.opencode_go as og
        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=9000), \
                mock.patch.object(og, "opencode_session_activity", return_value=8000):
            extras = og.activity_for()
        self.assertEqual(extras["lastActivityAt"], 9000)
        self.assertIn("LiteLLM", extras["activitySource"])

    def test_session_lookup_failure_falls_back_to_gateway(self):
        import sources.opencode_go as og
        with mock.patch.object(og.litellm_activity, "deployment_ids_by_tag",
                               return_value=self.TAGS), \
                mock.patch.object(og.litellm_activity, "last_activity", return_value=5000), \
                mock.patch.object(og, "opencode_session_activity",
                                  side_effect=RuntimeError("boom")):
            extras = og.activity_for()
        self.assertEqual(extras["lastActivityAt"], 5000)
        self.assertIn("LiteLLM", extras["activitySource"])




class CodexSessionActivityTests(unittest.TestCase):
    """Codex 直连 Token Plan 时，活动只能从客户端 rollout 会话读取。"""

    def _env(self, *, provider="custom", host="token-plan.maas.qianwenaiapi.com"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = root / "config.toml"
        config.write_text(
            f'model_provider = "{provider}"\n\n'
            f'[model_providers.{provider}]\n'
            f'base_url = "https://{host}/compatible-mode/v1"\n',
            encoding="utf-8")
        sessions = root / "sessions"
        sessions.mkdir()
        return config, sessions

    def _rollout(self, sessions, name, *, session_provider, timestamp_ms):
        day = sessions / "2026" / "12" / "04"
        day.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.fromtimestamp(
            timestamp_ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") \
            + f"{timestamp_ms % 1000:03d}Z"
        path = day / f"rollout-{name}.jsonl"
        path.write_text("\n".join([
            json.dumps({"timestamp": stamp, "type": "session_meta",
                        "payload": {"model_provider": session_provider}}),
            json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {}}),
        ]) + "\n", encoding="utf-8")
        os.utime(path, (timestamp_ms / 1000, timestamp_ms / 1000))
        return path

    def test_returns_newest_session_from_current_provider(self):
        import sources as src
        config, sessions = self._env()
        now = src.now_ms()
        matching = now - 60_000
        # 另一供应商的会话文件更新，但不应算到当前来源
        self._rollout(sessions, "other", session_provider="other-vendor",
                      timestamp_ms=now - 10_000)
        self._rollout(sessions, "match", session_provider="custom",
                      timestamp_ms=matching)
        self.assertEqual(
            src.codex_session_activity(
                host_patterns=("token-plan.*maas.qianwenaiapi.com",),
                config_path=config, sessions_dir=sessions),
            matching)

    def test_host_must_match_current_config(self):
        import sources as src
        config, sessions = self._env(host="api.example.com")
        self._rollout(sessions, "match", session_provider="custom",
                      timestamp_ms=src.now_ms() - 60_000)
        self.assertIsNone(src.codex_session_activity(
            host_patterns=("token-plan.*maas.qianwenaiapi.com",),
            config_path=config, sessions_dir=sessions))

    def test_old_sessions_are_outside_the_window(self):
        import sources as src
        config, sessions = self._env()
        self._rollout(sessions, "old", session_provider="custom",
                      timestamp_ms=src.now_ms() - 40 * 86400_000)
        self.assertIsNone(src.codex_session_activity(
            host_patterns=("token-plan.*maas.qianwenaiapi.com",),
            config_path=config, sessions_dir=sessions))

    def test_missing_config_or_sessions_is_none(self):
        import sources as src
        self.assertIsNone(src.codex_session_activity(
            host_patterns=("token-plan.*maas.qianwenaiapi.com",),
            config_path=Path("C:/nope/config.toml"),
            sessions_dir=Path("C:/nope/sessions")))


class OpencodeSessionActivityFilterTests(unittest.TestCase):
    """共享助手的 providerID / 模型过滤是 AND 关系，避免跨来源误归因。"""

    def _db(self, rows):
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

    def test_provider_and_model_filters_are_and(self):
        import sources as src
        path = self._db([
            (1796000000000, "opencode", "deepseek-v4.1-flash-free"),
            (1796000500000, "qianwenai-token-plan", "deepseek-v4.1-flash-1017"),
            (1796000600000, "qianwenai-token-plan", "other-model"),
        ])
        self.assertEqual(
            src.opencode_session_activity(
                path, provider_ids=["qianwenai-token-plan"],
                models=["deepseek-v4.1-flash-1017"]),
            1796000500000)

    def test_contains_filter_isolates_free_models(self):
        import sources as src
        path = self._db([
            (1796000000000, "opencode", "deepseek-v4.1-flash-free"),
            (1796000500000, "opencode", "deepseek-v4.1-flash-paid"),
        ])
        self.assertEqual(
            src.opencode_session_activity(
                path, provider_ids=["opencode"], contains=["-free"]),
            1796000000000)

    def test_no_filter_is_none(self):
        import sources as src
        path = self._db([(1796000000000, "opencode", "m")])
        self.assertIsNone(src.opencode_session_activity(path))


class BigModelActivityTests(unittest.TestCase):
    """ZCode 直连 GLM Coding Plan：官方配额接口不提供调用时间，只能读代理日志。"""

    def setUp(self):
        import sources.bigmodel as bm
        self.bm = bm

    def test_proxy_provider_id_is_used(self):
        bm = self.bm
        with mock.patch.object(bm, "ccswitch_last_activity", return_value=2000) as proxied, \
                mock.patch.object(bm, "gateway_activity", return_value=1000), \
                mock.patch.object(bm, "direct_activity", return_value=[]):
            extras = bm.BigModelPlanAdapter._activity_extras()
        proxied.assert_called_once_with(provider_ids=("account:bigmodel-start-plan",))
        self.assertEqual(extras["lastActivityAt"], 2000)
        self.assertIn("ZCode", extras["activitySource"])

    def test_newer_gateway_call_wins(self):
        bm = self.bm
        with mock.patch.object(bm, "ccswitch_last_activity", return_value=1000), \
                mock.patch.object(bm, "gateway_activity", return_value=2000), \
                mock.patch.object(bm, "direct_activity", return_value=[]):
            extras = bm.BigModelPlanAdapter._activity_extras()
        self.assertEqual(extras["lastActivityAt"], 2000)
        self.assertIn("Gateway", extras["activitySource"])

    def test_direct_client_call_newest_wins(self):
        bm = self.bm
        with mock.patch.object(bm, "ccswitch_last_activity", return_value=1000), \
                mock.patch.object(bm, "gateway_activity", return_value=2000), \
                mock.patch.object(bm, "direct_activity",
                                  return_value=[(3000, "pi 客户端会话日志（provider 精确匹配）")]) as direct:
            extras = bm.BigModelPlanAdapter._activity_extras()
        self.assertEqual(extras["lastActivityAt"], 3000)
        self.assertIn("直连归因", extras["activitySource"])
        self.assertIn("pi 客户端会话日志", extras["activitySource"])
        direct.assert_called_once_with(None)

    def test_direct_lookup_failure_keeps_gateway_activity(self):
        bm = self.bm
        with mock.patch.object(bm, "ccswitch_last_activity", return_value=None), \
                mock.patch.object(bm, "gateway_activity", return_value=2000), \
                mock.patch.object(bm, "direct_activity", side_effect=RuntimeError("boom")):
            extras = bm.BigModelPlanAdapter._activity_extras()
        self.assertEqual(extras["lastActivityAt"], 2000)
        self.assertIn("Gateway", extras["activitySource"])

    def test_direct_activity_uses_coding_plan_host_and_paths(self):
        bm = self.bm
        with mock.patch.object(bm, "client_activity_for_host", return_value=[]) as direct:
            self.assertEqual(bm.direct_activity(), [])
        direct.assert_called_once_with(
            bm.PLAN_ACTIVITY_HOSTS, path_patterns=bm.PLAN_ACTIVITY_PATHS)

    def test_gateway_prefers_tagged_deployments(self):
        bm = self.bm
        tags = {"ZHIPU_CODING_PLAN_API_KEY": ["plan-glm-53-zhipu", "plan-glm-flash-zhipu"]}
        with mock.patch.object(gateway, "deployment_ids_by_tag",
                               return_value=tags) as lookup, \
                mock.patch.object(gateway, "last_activity",
                                  return_value=9000) as last:
            self.assertEqual(bm.gateway_activity(), 9000)
        lookup.assert_called_once_with("key_env", container=None)
        self.assertEqual(last.call_args.args[0], "bigmodel_plan")
        self.assertEqual(last.call_args.kwargs["model_ids"],
                         ["plan-glm-53-zhipu", "plan-glm-flash-zhipu"])

    def test_gateway_missing_key_tags_fails_closed(self):
        bm = self.bm
        with mock.patch.object(gateway, "deployment_ids_by_tag",
                               return_value={}), \
                mock.patch.object(gateway, "last_activity",
                                  return_value=8000) as last:
            self.assertIsNone(bm.gateway_activity())
        last.assert_not_called()

    def test_credit_windows_use_period_names(self):
        """CREDIT_LIMIT 的 unit 3/6 要显示 5小时/7天，不能共用同一个积分标签。"""
        bm = self.bm
        payload = {"code": 200, "success": True, "data": {"level": "lite", "limits": [
            {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "usage": 2000,
             "currentValue": 2002, "remaining": 0, "percentage": 100,
             "nextResetTime": 1797957466224},
            {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "usage": 10000,
             "currentValue": 4079, "remaining": 5920, "percentage": 40,
             "nextResetTime": 1798521362983},
        ]}}
        instance = {"credentials": {"api_key": "k"}, "options": {"region": "china"}}
        with mock.patch.object(bm, "http_json", return_value=(payload, "raw")):
            result = bm.BigModelPlanAdapter()._fetch_coding_plan(instance, "k")
        self.assertEqual([w["label"] for w in result.windows], ["5小时", "7天"])
        self.assertTrue(all(w["unit"] == "积分" for w in result.windows))

    def test_unsubscribed_result_still_carries_activity(self):
        bm = self.bm
        adapter = bm.BigModelPlanAdapter()
        fallback = bm.Result(ok=False, status="unsubscribed", error="未开通")
        with mock.patch.object(adapter, "_fetch", return_value=fallback), \
                mock.patch.object(bm.BigModelPlanAdapter, "_activity_extras",
                                  return_value={"lastActivityAt": 7, "activitySource": "x"}):
            result = adapter.fetch({"credentials": {}})
        self.assertEqual(result.status, "unsubscribed")
        self.assertEqual(result.extras["lastActivityAt"], 7)

    def test_missing_key_is_unconfigured_not_unsubscribed(self):
        """没填 Key 是「未配置」，不能冒充「未开通」账号状态。"""
        bm = self.bm
        adapter = bm.BigModelPlanAdapter()
        with mock.patch.object(bm.BigModelPlanAdapter, "_activity_extras", return_value={}):
            result = adapter.fetch({"credentials": {}})
        self.assertEqual(result.status, "unconfigured")
        self.assertIn("未配置", result.extras["apiNotice"])


class KimiWireActivityTests(unittest.TestCase):
    """Kimi Code 直连上游、不经网关/代理，活动时间只能读客户端会话日志。"""

    def setUp(self):
        import sources as src
        src._WIRE_CACHE.clear()

    def _sessions(self, records, output=800, tools=0):
        """造一个临时 ~/.kimi-code/sessions 结构，返回要 patch 的根目录。

        默认 output=800 / tools>0：代表"真实使用会话"，不会被冒烟判定排除
        （规则：会话无工具活动 + output<=64 才判冒烟）。
        """
        import pathlib
        root = pathlib.Path(tempfile.mkdtemp()) / "sessions"
        session = root / "wd_test" / "session_1" / "agents" / "main"
        session.mkdir(parents=True)
        lines = []
        for _ in range(tools):
            lines.append(json.dumps({"type": "task.started", "agentId": "main",
                                     "time": 0}))
        for ts, model in records:
            lines.append(json.dumps({"type": "usage.record", "agentId": "main",
                                     "model": model, "time": ts,
                                     "usage": {"inputOther": 1, "output": output}}))
        (session / "wire.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return root

    def test_reads_latest_usage_record_matching_hint(self):
        import sources as src
        now = src.now_ms()
        root = self._sessions([(now - 7200_000, "kimi-code/kimi-for-coding"),
                               (now - 60_000, "kimi-code/kimi-for-coding"),
                               (now - 30_000, "cc-switch-volc-api/deepseek")],
                              tools=2)
        with mock.patch.object(src, "KIMI_SESSIONS_DIR", root):
            self.assertEqual(src.kimi_wire_activity(contains=("kimi-code/",)),
                             now - 60_000)
            # 换个前缀只会命中对应来源的调用
            self.assertEqual(src.kimi_wire_activity(contains=("cc-switch-volc-api/",)),
                             now - 30_000)

    def test_smoke_session_is_excluded_from_activity(self):
        """agent 自检（无工具活动 + 输出极短）不能顶新「上次调用」（2026-12-04 用户指令）。"""
        import sources as src
        now = src.now_ms()
        root = self._sessions([(now - 60_000, "cc-switch-volc-api/kimi-k3-1-pro")],
                              output=57, tools=0)
        with mock.patch.object(src, "KIMI_SESSIONS_DIR", root):
            self.assertIsNone(src.kimi_wire_activity(contains=("cc-switch-volc-api/",)))
            records = src.kimi_wire_records(contains=("cc-switch-volc-api/",))
        self.assertTrue(records and records[0]["smoke"])

    def test_short_reply_inside_real_session_is_kept(self):
        """真实会话里的短回复（output 很小但有工具活动）必须保留——别误杀。"""
        import sources as src
        now = src.now_ms()
        root = self._sessions([(now - 60_000, "cc-switch-volc-api/kimi-k3-1-pro")],
                              output=12, tools=3)
        with mock.patch.object(src, "KIMI_SESSIONS_DIR", root):
            self.assertEqual(src.kimi_wire_activity(contains=("cc-switch-volc-api/",)),
                             now - 60_000)

    def test_ignores_records_outside_window_and_missing_dir(self):
        import sources as src
        now = src.now_ms()
        root = self._sessions([(now - 30 * 86400_000, "kimi-code/kimi-for-coding")])
        with mock.patch.object(src, "KIMI_SESSIONS_DIR", root):
            self.assertIsNone(src.kimi_wire_activity(contains=("kimi-code/",), days=7))
        with mock.patch.object(src, "KIMI_SESSIONS_DIR", root / "nope"):
            self.assertIsNone(src.kimi_wire_activity(contains=("kimi-code/",)))

    def test_kimi_adapter_prefers_newer_session_log_over_gateway(self):
        import sources.kimi as km
        now = km.now_ms()
        instance = {"type": "kimi", "options": {}}
        with mock.patch.object(km, "kimi_wire_activity", return_value=now - 60_000), \
                mock.patch.object(km, "gateway_key_activity",
                                  return_value=now - 86400_000), \
                mock.patch.object(km, "client_activity_for_host", return_value=[]):
            extras = km.KimiAdapter._activity_extras(instance)
        self.assertEqual(extras["lastActivityAt"], now - 60_000)
        self.assertIn("会话日志", extras["activitySource"])

    def test_gateway_used_when_session_log_older(self):
        import sources.kimi as km
        now = km.now_ms()
        instance = {"type": "kimi", "options": {}}
        with mock.patch.object(km, "kimi_wire_activity", return_value=now - 86400_000), \
                mock.patch.object(km, "gateway_key_activity",
                                  return_value=now - 60_000), \
                mock.patch.object(km, "client_activity_for_host", return_value=[]):
            extras = km.KimiAdapter._activity_extras(instance)
        self.assertEqual(extras["lastActivityAt"], now - 60_000)
        self.assertIn("Gateway", extras["activitySource"])


class UsageDeltaActivityTests(unittest.TestCase):
    """额度变化只给“无显式调用记录”的来源当活跃度兜底（2026-12-01 规则 117）。

    微型调用会把 AFP 等窗口的 used 顶高 0.05 这类小数，_detect_activity 曾把它
    记成 usage 事件并顶新“上次调用”；有显式调用记录（extras.lastActivityAt，
    网关/会话日志归因）的来源不再走这条路，且启动恢复不得用历史 usage 行覆盖。
    """

    def _monitor(self):
        return Monitor({"instances": [], "alerts": {}}, store=mock.Mock())

    def test_quota_delta_ignored_when_explicit_record_present(self):
        monitor = self._monitor()
        iid = "volc-main"
        prev = {"windows": [{"key": "monthly", "label": "每月",
                             "used": 99999.43, "limit": 100000, "unit": "AFP"}]}
        monitor._snapshot_cache[iid] = [(0, prev), (1, prev)]
        payload = {"extras": {"lastActivityAt": 1000},
                   "windows": [{"key": "monthly", "label": "每月",
                                "used": 99999.48, "limit": 100000, "unit": "AFP"}]}
        monitor._detect_activity({"id": iid}, payload)
        self.assertNotIn(iid, monitor.last_activity)

    def test_quota_delta_still_fallback_without_explicit_record(self):
        monitor = self._monitor()
        iid = "deepseek-main"
        prev = {"balances": [{"label": "余额", "amount": 10.00}]}
        monitor._snapshot_cache[iid] = [(0, prev), (1, prev)]
        payload = {"extras": {},
                   "balances": [{"label": "余额", "amount": 9.50}]}
        monitor._detect_activity({"id": iid}, payload)
        self.assertIn(iid, monitor.last_activity)

    @staticmethod
    def _package(pid, used, limit=None):
        return {"key": "scnet_tp_credits", "label": "套餐额度",
                "used": used, "limit": limit if limit is not None else used,
                "unit": "Credits", "packageId": pid}

    def test_duplicate_window_keys_compare_by_package_id(self):
        # 同一 key 的多个并行套餐：旧实现用 key 建字典，最后一个套餐成为所有
        # 窗口的基线，把套餐间固定差额当成每次新增消耗（实测每 2 分钟 +10000）。
        monitor = self._monitor()
        iid = "scnet-plan"
        prev = {"windows": [self._package("TP-Basic-001", 60000),
                            self._package("TP-Event-022", 50000)]}
        monitor._snapshot_cache[iid] = [(0, prev), (1, prev)]
        monitor._detect_activity({"id": iid}, {"extras": {}, "windows": [
            self._package("TP-Basic-001", 60000),
            self._package("TP-Event-022", 50000)]})
        self.assertNotIn(iid, monitor.last_activity)
        monitor.store.exec.assert_not_called()

    def test_duplicate_key_package_still_detects_real_delta(self):
        monitor = self._monitor()
        iid = "scnet-plan"
        prev = {"windows": [self._package("TP-Event-022", 50000)]}
        monitor._snapshot_cache[iid] = [(0, prev), (1, prev)]
        monitor._detect_activity({"id": iid}, {"extras": {}, "windows": [
            self._package("TP-Event-022", 50010)]})
        self.assertIn(iid, monitor.last_activity)

    def test_restore_prefers_explicit_snapshot_over_history(self):
        monitor = self._monitor()
        iid = "volc-main"
        snapshot = json.dumps({"extras": {"lastActivityAt": 1000}, "windows": []})

        def query(_sql, *args):
            if "FROM activity" in _sql:
                return [{"ts": 9999}]
            return [{"payload": snapshot}]

        monitor.store.query.side_effect = query
        monitor._restore_last_activity(iid)
        self.assertEqual(monitor.last_activity.get(iid), 1000)


class NvidiaActivityTests(unittest.TestCase):
    # 三个用例都是"网关 vs 直连日志"的优先级验证：必须同时隔离本机各客户端真实日志，
    # 否则 client_activity_for_host 会读到真实 opencode/pi 记录而覆盖断言值。
    def test_gateway_actual_deployment_beats_stale_direct_log(self):
        with mock.patch.object(nv, "gateway_key_activity", return_value=300), \
                mock.patch.object(nv, "client_activity_for_host", return_value=[]), \
                mock.patch.object(nv, "agent_last_activity", return_value=200):
            activity, source = nv.activity_for({"options": {}}, ["moonshotai/kimi-k3.1-pro"])
        self.assertEqual(activity, 300)
        self.assertIn("LiteLLM Gateway", source)

    def test_cc_switch_remains_fallback(self):
        with mock.patch.object(nv, "gateway_key_activity", return_value=None), \
                mock.patch.object(nv, "client_activity_for_host", return_value=[]), \
                mock.patch.object(nv, "agent_last_activity", return_value=200):
            activity, source = nv.activity_for({"options": {}}, ["moonshotai/kimi-k3.1-pro"])
        self.assertEqual(activity, 200)
        self.assertIn("cc-switch", source)

    def test_new_direct_call_beats_older_gateway_call(self):
        with mock.patch.object(nv, "gateway_key_activity", return_value=200), \
                mock.patch.object(nv, "client_activity_for_host", return_value=[]), \
                mock.patch.object(nv, "agent_last_activity", return_value=300):
            activity, source = nv.activity_for({"options": {}}, ["moonshotai/kimi-k3.1-pro"])
        self.assertEqual(activity, 300)
        self.assertIn("cc-switch", source)

    def test_client_provider_config_attribution_wins(self):
        # 客户端配置里 baseURL 指向 NVIDIA 的 provider_id 才是硬证据：
        # 同一模型名可能经别的代理转发，模型名匹配只能兜底。
        with mock.patch.object(nv, "gateway_key_activity", return_value=100), \
                mock.patch.object(nv, "client_activity_for_host",
                                  return_value=[(400, "opencode 会话日志（providerID 精确匹配）")]), \
                mock.patch.object(nv, "agent_last_activity", return_value=200):
            activity, source = nv.activity_for({"options": {}}, ["z-ai/glm-5.3-flash"])
        self.assertEqual(activity, 400)
        self.assertIn("opencode", source)

    def test_agent_last_activity_does_not_guess_gateway_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "cc-switch.db"
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE proxy_request_logs (model TEXT, created_at INTEGER)")
            con.executemany(
                "INSERT INTO proxy_request_logs VALUES(?,?)",
                [("moonshotai/kimi-k3.1-pro", 1700000000),
                 ("plan/kimi-k3.1-pro", 1800000000)])
            con.commit()
            con.close()
            instance = {"options": {"db_path": str(path)}}
            self.assertEqual(
                nv.agent_last_activity(instance, ["moonshotai/kimi-k3.1-pro"]),
                1700000000000)


class ClientConfigAttributionTests(unittest.TestCase):
    """规则 138：先读客户端自己的 provider 配置确认 host，再读它的日志。"""

    def _ccswitch(self, rows):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "cc-switch.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE providers (id TEXT, settings_config TEXT)")
        con.execute("CREATE TABLE proxy_request_logs (provider_id TEXT, model TEXT,"
                    " created_at INTEGER)")
        for pid, base, at in rows:
            con.execute("INSERT INTO providers VALUES(?,?)",
                        (pid, json.dumps({"options": {"baseURL": base}})))
            con.execute("INSERT INTO proxy_request_logs VALUES(?,?,?)",
                        (pid, "any-model", at))
        con.commit()
        con.close()
        return path

    def test_ccswitch_provider_ids_resolved_by_base_url(self):
        import sources as src
        path = self._ccswitch([
            ("zcode-nvidia", "https://integrate.api.nvidia.com/v1", 1700000000),
            ("zcode-volc", "https://ark.cn-beijing.volces.com/api/plan", 1700000000),
        ])
        self.assertEqual(
            src.ccswitch_provider_ids_for_host(("integrate.api.nvidia.com",), path),
            {"zcode-nvidia"})
        # 命中该 host 的 provider 才是证据：另一个 provider 的日志时间不能算进来
        self.assertEqual(
            src.ccswitch_last_activity(path, provider_ids=("zcode-nvidia",)),
            1700000000000)

    def test_zcode_config_providers_are_resolved(self):
        # ZCode 的 new-provider-2（"Nvdia OpenAI"）只存在于 ZCode 配置，不在 cc-switch 表
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "provider_config.json"
        config.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [
            {"providerId": "new-provider-2", "providerName": "Nvdia OpenAI",
             "config": {"api": {"type": "openai-chat-completions",
                                "baseUrl": "https://integrate.api.nvidia.com/v1"}}},
            {"providerId": "volc-agent-plan", "providerName": "火山 Agent Plan",
             "config": {"api": {"baseUrl": "https://ark.cn-beijing.volces.com/api/plan"}}},
        ]}}}), encoding="utf-8")
        self.assertEqual(
            src.zcode_provider_ids_for_host(("integrate.api.nvidia.com",), config),
            {"new-provider-2"})

    def test_pi_sessions_filter_by_provider(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        day = root / "2026"
        day.mkdir()

        def write(name, provider, stamp_ms):
            path = day / name
            path.write_text(json.dumps({
                "type": "message",
                "message": {"role": "assistant", "provider": provider,
                            "model": "m", "timestamp": stamp_ms},
            }) + "\n", encoding="utf-8")

        now = src.now_ms()
        write("a.jsonl", "litellm", now - 10_000)
        write("b.jsonl", "deepseek", now - 60_000)
        self.assertEqual(
            src.pi_session_activity({"deepseek"}, sessions_dir=root), now - 60_000)
        self.assertIsNone(src.pi_session_activity({"nope"}, sessions_dir=root))

    def test_kimi_provider_prefixes_from_config(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "config.toml"
        config.write_text(
            '[providers."cc-switch-deep-seek"]\n'
            'type = "openai"\n'
            'base_url = "https://api.deepseek.com/v1"\n\n'
            '[providers.other]\n'
            'base_url = "https://example.com/v1"\n', encoding="utf-8")
        self.assertEqual(src.kimi_provider_prefixes_for_host(("api.deepseek.com",), config),
                         {"cc-switch-deep-seek/"})

    def test_unknown_hosts_yield_nothing(self):
        import sources as src
        self.assertEqual(src.client_activity_for_host(("no-such-host.invalid",)), [])

    def test_pi_activity_not_hidden_by_twenty_newer_sessions(self):
        # 真实的 pi 会话目录里有大量更新的会话文件；只扫最新 20 个会把更早的
        # provider 调用完全漏掉（官方 DeepSeek 直连曾因此时有时无）。
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        now = src.now_ms()
        target = root / "old.jsonl"
        target.write_text(json.dumps({
            "type": "message",
            "message": {"role": "assistant", "provider": "deepseek",
                        "model": "deepseek-flash", "timestamp": now - 60_000},
        }) + "\n", encoding="utf-8")
        os.utime(target, (now / 1000 - 600, now / 1000 - 600))
        for i in range(25):
            path = root / f"new{i:02d}.jsonl"
            path.write_text(json.dumps({
                "type": "message",
                "message": {"role": "assistant", "provider": "litellm",
                            "model": "plan/deepseek-v4.1-flash",
                            "timestamp": now - 1000 + i},
            }) + "\n", encoding="utf-8")
            stamp = now / 1000 - 20 + i
            os.utime(path, (stamp, stamp))
        self.assertEqual(
            src.pi_session_activity({"deepseek"}, sessions_dir=root), now - 60_000)

    def test_orca_session_activity_matches_provider_prefix_only(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        path = root / "agent-session-domain.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE agent_session_records ("
                    "session_id TEXT, record_json TEXT)")
        con.execute("CREATE TABLE journal_provider_activity ("
                    "session_id TEXT, last_activity_at INTEGER)")
        now = src.now_ms()
        records = {
            "s-ds": "deepseek/deepseek-flash",
            "s-litellm": "litellm/plan/deepseek-v4.1-flash",
            "s-noprovider": "plan/deepseek-v4.1-flash",
        }
        for sid, model in records.items():
            con.execute("INSERT INTO agent_session_records VALUES(?,?)",
                        (sid, json.dumps({"options": {"model": model}})))
        con.executemany("INSERT INTO journal_provider_activity VALUES(?,?)", [
            ("s-ds", now - 60_000),
            ("s-litellm", now - 5_000),
            ("s-noprovider", now - 2_000),
        ])
        con.commit()
        con.close()
        self.assertEqual(src.orca_session_activity({"deepseek"}, db_path=path),
                         now - 60_000)
        self.assertEqual(src.orca_session_activity({"litellm"}, db_path=path),
                         now - 5_000)
        self.assertIsNone(src.orca_session_activity({"deepsearch"}, db_path=path))

    def test_orca_activity_used_for_direct_provider_host(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        now = src.now_ms()
        oc_config = root / "opencode.json"
        oc_config.write_text(json.dumps({"provider": {
            "deepseek": {"options": {"baseURL": "https://api.deepseek.com/anthropic/v1"}},
            "litellm": {"options": {"baseURL": "http://127.0.0.1:4000/v1"}},
        }}), encoding="utf-8")
        pi_config = root / "models.json"
        pi_config.write_text(json.dumps({"providers": {
            "deepseek": {"baseUrl": "https://api.deepseek.com/v1"},
        }}), encoding="utf-8")
        db = root / "agent-session-domain.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE agent_session_records (session_id TEXT, record_json TEXT)")
        con.execute("CREATE TABLE journal_provider_activity (session_id TEXT, last_activity_at INTEGER)")
        con.execute("INSERT INTO agent_session_records VALUES(?,?)",
                    ("s1", json.dumps({"options": {"model": "deepseek/deepseek-flash"}})))
        con.execute("INSERT INTO journal_provider_activity VALUES(?,?)",
                    ("s1", now - 30_000))
        con.commit()
        con.close()
        found = src.client_activity_for_host(
            ("api.deepseek.com",), ccswitch_db=root / "missing.db",
            opencode_config=oc_config, opencode_db=root / "missing-oc.db",
            pi_config=pi_config, pi_sessions=root / "empty-pi",
            kimi_config=root / "missing.toml", codex_config=root / "missing.toml",
            zcode_config=root / "missing.json", orca_db=db)
        self.assertTrue(any(at == now - 30_000 and "Orca" in label
                            for at, label in found), found)


class BridgeSupervisorTests(unittest.TestCase):
    """daemon 掉线要能自动拉起；扩展未连只报告，不假装成功。"""

    def _supervisor(self):
        from tm import bridge_supervisor as bs
        return bs, bs.BridgeSupervisor()

    def test_down_triggers_start(self):
        bs, sup = self._supervisor()
        calls = []
        with mock.patch.object(bs, "bridge_status", return_value=None), \
                mock.patch.object(bs, "START_COOLDOWN_S", 0), \
                mock.patch.object(bs, "_start_daemon",
                                  side_effect=lambda: (calls.append(1), (True, "ok"))[1]):
            state, action = sup.check_once()
        self.assertEqual(state, "down")
        self.assertEqual(action, "started")
        self.assertEqual(len(calls), 1)

    def test_start_is_rate_limited(self):
        bs, sup = self._supervisor()
        calls = []
        with mock.patch.object(bs, "bridge_status", return_value=None), \
                mock.patch.object(bs, "_start_daemon",
                                  side_effect=lambda: (calls.append(1), (True, "ok"))[1]):
            sup.check_once()
            sup.check_once()
        self.assertEqual(len(calls), 1)      # 冷却窗口内不重复拉起

    def test_missing_extension_is_not_a_start(self):
        bs, sup = self._supervisor()
        calls = []
        status = {"running": True, "extension_connected": False}
        with mock.patch.object(bs, "bridge_status", return_value=status), \
                mock.patch.object(bs, "START_COOLDOWN_S", 0), \
                mock.patch.object(bs, "_start_daemon",
                                  side_effect=lambda: (calls.append(1), (True, "ok"))[1]):
            state, action = sup.check_once()
        self.assertEqual(state, "no_extension")
        self.assertIsNone(action)
        self.assertEqual(calls, [])

    def test_long_missing_extension_escalates_to_restart(self):
        # 扩展长时间不回来（ws 槽位卡死/进程假活）时才 restart，且只在升级点做一次
        bs, sup = self._supervisor()
        status = {"running": True, "extension_connected": False}
        with mock.patch.object(bs, "bridge_status", return_value=status), \
                mock.patch.object(bs, "START_COOLDOWN_S", 0), \
                mock.patch.object(bs, "_start_daemon", return_value=(True, "ok")) as started, \
                mock.patch.object(bs, "_restart_daemon", return_value=(True, "ok")) as restarted:
            sup.check_once()                     # 记录"扩展开始未连"的起点
            self.assertEqual(restarted.call_count, 0)
            # 把起点往前推过升级阈值，模拟"已经断开很久"
            sup.extension_since_ms -= bs.EXT_ESCALATE_MS + 1000
            state, action = sup.check_once()
        self.assertEqual(state, "no_extension")
        self.assertEqual(action, "restarted")
        self.assertFalse(started.called)      # 扩展未连不代表 daemon 掉线
        self.assertEqual(restarted.call_count, 1)

    def test_healthy_counts_recovery(self):
        bs, sup = self._supervisor()
        ok = {"running": True, "extension_connected": True}
        with mock.patch.object(bs, "bridge_status", side_effect=[None, ok]), \
                mock.patch.object(bs, "START_COOLDOWN_S", 0), \
                mock.patch.object(bs, "_start_daemon", return_value=(True, "ok")):
            sup.check_once()                 # down → start
            state, _ = sup.check_once()      # ok
        self.assertEqual(state, "ok")
        self.assertEqual(sup.recoveries, 1)

    def test_binary_lookup_uses_existing_path(self):
        bs, _sup = self._supervisor()
        with mock.patch.object(bs.os.path, "exists", side_effect=lambda p: p == bs.BINARY_CANDIDATES[1]):
            self.assertEqual(bs._binary(), bs.BINARY_CANDIDATES[1])
        with mock.patch.object(bs.os.path, "exists", return_value=False):
            self.assertIsNone(bs._binary())


class DeepseekActivityTests(unittest.TestCase):
    """DeepSeek 没有用量接口：调用时间必须来自各 agent 的客户端日志。"""

    def test_extras_carry_newest_source_label(self):
        import sources.deepseek as ds
        found = [(1000, "opencode 会话日志（providerID 精确匹配）"),
                 (2000, "Kimi Code 会话日志 usage.record（provider 前缀匹配）")]
        with mock.patch.object(ds, "client_activity_for_host", return_value=found), \
                mock.patch.object(ds, "gateway_key_activity", return_value=None):
            extras = ds.activity_for({"options": {}})
        self.assertEqual(extras["lastActivityAt"], 2000)
        self.assertIn("Kimi Code", extras["activitySource"])
        self.assertIn("opencode", extras["activitySource"])

    def test_gateway_is_included(self):
        import sources.deepseek as ds
        with mock.patch.object(ds, "client_activity_for_host", return_value=[]), \
                mock.patch.object(ds, "gateway_key_activity", return_value=5000):
            extras = ds.activity_for({"options": {}})
        self.assertEqual(extras["lastActivityAt"], 5000)
        self.assertIn("Gateway", extras["activitySource"])

    def test_no_source_writes_nothing(self):
        import sources.deepseek as ds
        with mock.patch.object(ds, "client_activity_for_host", return_value=[]), \
                mock.patch.object(ds, "gateway_key_activity", return_value=None):
            self.assertEqual(ds.activity_for({"options": {}}), {})

    def test_unsubscribed_result_still_carries_activity(self):
        import sources.deepseek as ds
        adapter = ds.DeepseekAdapter()
        signed_out = ds.Result(ok=False, status="unsubscribed", error="401")
        with mock.patch.object(adapter, "_fetch", return_value=signed_out), \
                mock.patch.object(ds, "activity_for",
                                  return_value={"lastActivityAt": 7,
                                                "activitySource": "x"}):
            result = adapter.fetch({"credentials": {}})
        self.assertEqual(result.status, "unsubscribed")
        self.assertEqual(result.extras["lastActivityAt"], 7)


class MiniMaxSubscriptionKeyActivityTests(unittest.TestCase):
    """同一把订阅 Key 被多个客户端配置使用：按 Key 反查 provider 键，再读各自日志。"""

    KEY = "sk-cp-TESTKEY"

    def _opencode_config(self, providers):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        path = root / "opencode.json"
        path.write_text(json.dumps({"provider": providers}), encoding="utf-8")
        return path

    def _pi_config(self, providers):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        path = root / "models.json"
        path.write_text(json.dumps({"providers": providers}), encoding="utf-8")
        return path

    def test_provider_keys_resolved_by_secret(self):
        import sources as src
        oc = self._opencode_config({
            "starter": {"options": {"baseURL": "https://api.minimax.cn/v1",
                                    "apiKey": self.KEY}},
            "payg": {"options": {"baseURL": "https://api.minimaxi.com/v1",
                                 "apiKey": "sk-payg-other"}},
        })
        pi = self._pi_config({"starter": {"baseUrl": "https://api.minimax.cn/v1",
                                          "apiKey": self.KEY}})
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=oc, pi_config=pi, kimi_config=Path("C:/nope/x.toml"),
            zcode_config=Path("C:/nope/z.json"), ccswitch_db=False)
        self.assertEqual(mapping.get("opencode"), {"starter"})
        self.assertEqual(mapping.get("pi"), {"starter"})
        # 按量账户那把不同的 Key 绝不能算进来（它是另一张卡）
        self.assertNotIn("payg", mapping.get("opencode", set()))

    def test_unknown_secret_yields_nothing(self):
        import sources as src
        oc = self._opencode_config({
            "starter": {"options": {"apiKey": self.KEY}}})
        mapping = src.client_provider_keys_for_secret(
            "sk-cp-NOT-PRESENT", opencode_config=oc, pi_config=Path("C:/nope/p.json"),
            kimi_config=Path("C:/nope/k.toml"), zcode_config=Path("C:/nope/z.json"),
            ccswitch_db=False)
        self.assertEqual(mapping, {})

    def test_empty_secret_is_not_scanned(self):
        import sources as src
        self.assertEqual(src.client_provider_keys_for_secret(""), {})
        self.assertEqual(src.subscription_key_activity(""), [])

    def test_kimi_toml_block_resolves_prefix(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "config.toml"
        config.write_text(
            '[providers."cc-switch-mini-max"]\n'
            'type = "openai"\n'
            f'api_key = "{self.KEY}"\n\n'
            '[providers.other]\n'
            'api_key = "sk-different"\n', encoding="utf-8")
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=Path("C:/nope/o.json"),
            pi_config=Path("C:/nope/p.json"), kimi_config=config,
            zcode_config=Path("C:/nope/z.json"), ccswitch_db=False)
        self.assertEqual(mapping.get("kimi"), {"cc-switch-mini-max"})

    def test_adapter_prefers_newer_client_over_local_table(self):
        """用户反馈的场景：opencode 用了 Starter Key，但本机表里没有。"""
        import sources.minimax as mm
        with mock.patch.object(mm, "local_usage_activity", return_value=1000), \
                mock.patch.object(mm, "gateway_activity", return_value=None), \
                mock.patch.object(mm, "subscription_key_activity",
                                  return_value=[(5000, "opencode 会话日志（按订阅 Key 反查 providerID）")]):
            extras = mm.activity_for("sk-cp-x")
        self.assertEqual(extras["lastActivityAt"], 5000)
        self.assertIn("opencode", extras["activitySource"])

    def test_local_table_still_wins_when_newer(self):
        import sources.minimax as mm
        with mock.patch.object(mm, "local_usage_activity", return_value=9000), \
                mock.patch.object(mm, "gateway_activity", return_value=None), \
                mock.patch.object(mm, "subscription_key_activity",
                                  return_value=[(5000, "opencode 会话日志")]):
            extras = mm.activity_for("sk-cp-x")
        self.assertEqual(extras["lastActivityAt"], 9000)

    def test_no_activity_writes_nothing(self):
        import sources.minimax as mm
        with mock.patch.object(mm, "local_usage_activity", return_value=None), \
                mock.patch.object(mm, "gateway_activity", return_value=None), \
                mock.patch.object(mm, "subscription_key_activity", return_value=[]):
            self.assertEqual(mm.activity_for(None), {})

    def test_gateway_plan_call_counts_as_minimax_code_activity(self):
        """2026-12-21：经 LiteLLM plan/minimax-m4 的调用必须计入卡片「上次调用」。"""
        import sources.minimax as mm
        with mock.patch.object(mm, "local_usage_activity", return_value=1000), \
                mock.patch.object(mm, "subscription_key_activity", return_value=[]), \
                mock.patch.object(mm, "gateway_activity", return_value=9000):
            extras = mm.activity_for("sk-cp-x")
        self.assertEqual(extras["lastActivityAt"], 9000)
        self.assertIn("LiteLLM", extras["activitySource"])

    def test_gateway_activity_uses_deployment_key_env_tag(self):
        """按网关 model_info 的 key_env 标签精确过滤部署，不靠 host 猜。"""
        import sources.minimax as mm
        tags = {"MINIMAX_CODE_API_KEY": ["plan-minimax-m4-minimax"]}
        with mock.patch.object(gateway, "deployment_ids_by_tag",
                               return_value=tags) as by_tag, \
                mock.patch.object(gateway, "last_activity",
                                  return_value=9000) as last:
            self.assertEqual(mm.gateway_activity(), 9000)
        by_tag.assert_called_once_with("key_env", container=None)
        self.assertEqual(last.call_args.args[0], "minimax_code")
        self.assertEqual(last.call_args.kwargs["model_ids"],
                         ["plan-minimax-m4-minimax"])

    def test_gateway_activity_missing_key_tags_fails_closed(self):
        import sources.minimax as mm
        with mock.patch.object(gateway, "deployment_ids_by_tag",
                               return_value={}), \
                mock.patch.object(gateway, "last_activity",
                                  return_value=7000) as last:
            self.assertIsNone(mm.gateway_activity())
        last.assert_not_called()

    # --- 2026-12-06 端点校验：同一把 Key 只有落在套餐主机上才算套餐消耗 ---

    def test_host_filter_drops_payg_endpoint(self):
        import sources as src
        oc = self._opencode_config({
            "plan": {"options": {"baseURL": "https://api.minimax.cn/v1",
                                 "apiKey": self.KEY}},
            "payg": {"options": {"baseURL": "https://api.minimaxi.com/v1",
                                 "apiKey": self.KEY}},
        })
        common = dict(opencode_config=oc, pi_config=Path("C:/nope/p.json"),
                      kimi_config=Path("C:/nope/k.toml"),
                      zcode_config=Path("C:/nope/z.json"), ccswitch_db=False)
        both = src.client_provider_keys_for_secret(self.KEY, **common)
        self.assertEqual(both.get("opencode"), {"plan", "payg"})
        gated = src.client_provider_keys_for_secret(
            self.KEY, host_patterns=("api.minimax.cn",), **common)
        self.assertEqual(gated.get("opencode"), {"plan"})

    def test_zcode_template_endpoint_decides_host(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "provider_config.json"
        config.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [
            {"providerId": "mm-plan", "templateId": "minimax-m-plan-cn",
             "config": {"access": {"apiKey": self.KEY}}},
            {"providerId": "mm-payg", "templateId": "minimax",
             "config": {"access": {"apiKey": self.KEY}}},
            {"providerId": "mm-unknown", "templateId": "not-installed",
             "config": {"access": {"apiKey": self.KEY}}},
        ]}}}), encoding="utf-8")
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=Path("C:/nope/o.json"),
            pi_config=Path("C:/nope/p.json"), kimi_config=Path("C:/nope/k.toml"),
            zcode_config=config, ccswitch_db=False,
            host_patterns=("api.minimax.cn",),
            zcode_templates={"minimax-m-plan-cn": "https://api.minimax.cn/anthropic",
                             "minimax": "https://api.minimaxi.com/anthropic"})
        # 模板端点决定归属；模板未知的 provider 不能凭猜测计入
        self.assertEqual(mapping.get("zcode"), {"mm-plan"})

    def test_zcode_explicit_api_beats_template(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "provider_config.json"
        config.write_text(json.dumps({"config": {"providerConfigRules": {"providerRules": [
            {"providerId": "mm-wrong", "templateId": "minimax-m-plan-cn",
             "config": {"access": {"apiKey": self.KEY},
                        "api": {"baseUrl": "https://api.minimaxi.com/anthropic"}}},
        ]}}}), encoding="utf-8")
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=Path("C:/nope/o.json"),
            pi_config=Path("C:/nope/p.json"), kimi_config=Path("C:/nope/k.toml"),
            zcode_config=config, ccswitch_db=False,
            host_patterns=("api.minimax.cn",),
            zcode_templates={"minimax-m-plan-cn": "https://api.minimax.cn/anthropic"})
        self.assertEqual(mapping.get("zcode") or set(), set())

    def test_kimi_host_filter_drops_payg(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        config = root / "config.toml"
        config.write_text(
            '[providers."plan"]\n'
            f'api_key = "{self.KEY}"\n'
            'base_url = "https://api.minimax.cn/v1"\n\n'
            '[providers."payg"]\n'
            f'api_key = "{self.KEY}"\n'
            'base_url = "https://api.minimaxi.com/v1"\n', encoding="utf-8")
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=Path("C:/nope/o.json"),
            pi_config=Path("C:/nope/p.json"), kimi_config=config,
            zcode_config=Path("C:/nope/z.json"), ccswitch_db=False,
            host_patterns=("api.minimax.cn",))
        self.assertEqual(mapping.get("kimi"), {"plan"})

    def test_ccswitch_host_filter_drops_payg(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        db = root / "cc-switch.db"
        connection = sqlite3.connect(str(db))
        connection.execute("CREATE TABLE providers (id TEXT, settings_config TEXT)")
        connection.executemany(
            "INSERT INTO providers VALUES (?, ?)",
            [("plan", json.dumps({"options": {"apiKey": self.KEY,
                                              "baseURL": "https://api.minimax.cn/anthropic"}})),
             ("payg", json.dumps({"options": {"apiKey": self.KEY,
                                              "baseURL": "https://api.minimaxi.com/anthropic"}}))])
        connection.commit()
        connection.close()
        mapping = src.client_provider_keys_for_secret(
            self.KEY, opencode_config=Path("C:/nope/o.json"),
            pi_config=Path("C:/nope/p.json"), kimi_config=Path("C:/nope/k.toml"),
            zcode_config=Path("C:/nope/z.json"), ccswitch_db=db,
            host_patterns=("api.minimax.cn",))
        self.assertEqual(mapping.get("ccswitch"), {"plan"})

    def test_zcode_template_file_parsed_and_refreshed(self):
        import sources as src
        root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: None)
        path = root / "builtin.json"
        template = {"config": {"providerConfigRules": {"templateRules": [
            {"templateId": "minimax", "config": {"api": {
                "baseUrl": "https://api.minimaxi.com/anthropic"}}},
            {"templateId": "minimax-m-plan-cn", "config": {"api": {
                "baseUrl": "https://api.minimax.cn/anthropic"}}},
        ]}}}
        path.write_text(json.dumps(template), encoding="utf-8")
        first = src.zcode_template_base_urls(path)
        self.assertEqual(first["minimax"], "https://api.minimaxi.com/anthropic")
        self.assertEqual(first["minimax-m-plan-cn"], "https://api.minimax.cn/anthropic")
        # 模板文件被程序更新后，缓存必须失效（按 mtime/size 做键）
        template["config"]["providerConfigRules"]["templateRules"][0]["config"]["api"]["baseUrl"] = \
            "https://api.minimax.cn/anthropic"
        path.write_text(json.dumps(template, indent=1), encoding="utf-8")
        second = src.zcode_template_base_urls(path)
        self.assertEqual(second["minimax"], "https://api.minimax.cn/anthropic")

    def test_activity_for_passes_plan_host_filter(self):
        import sources.minimax as mm
        with mock.patch.object(mm, "local_usage_activity", return_value=None), \
                mock.patch.object(mm, "gateway_activity", return_value=None), \
                mock.patch.object(mm, "subscription_key_activity",
                                  return_value=[(5000, "x")]) as patched:
            mm.activity_for("sk-cp-x")
        self.assertEqual(patched.call_args.kwargs.get("host_patterns"),
                         mm.PLAN_ACTIVITY_HOSTS)

    def test_failed_fetch_still_carries_last_activity(self):
        import sources.minimax as mm
        adapter = mm.MinimaxCodeAdapter()
        with mock.patch.object(mm, "local_auth_path", return_value="C:/auth.json"), \
                mock.patch.object(mm, "activity_for",
                                  return_value={"lastActivityAt": 5000,
                                                "activitySource": "x"}), \
                mock.patch.object(adapter, "_fetch_with_key",
                                  side_effect=RuntimeError("boom")), \
                mock.patch.object(adapter, "_fetch_local_quota",
                                  side_effect=RuntimeError("boom2")):
            result = adapter.fetch({"credentials": {"subscription_key": "sk-cp-x"}})
        self.assertFalse(result.ok)
        self.assertEqual(result.extras["lastActivityAt"], 5000)


if __name__ == "__main__":
    unittest.main()
