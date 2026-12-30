"""适配器层 DRY 收敛后的公共助手契约（2026-12-01 审计遗留项 1）。

这四个助手把 8 个适配器里的同一套样板收敛成一处：
    attach_activity       —— "最近调用时间 + 来源" 的 8 处写入样板
    ccswitch_last_activity—— cc-switch 只读查询的 3 处样板（IN 与 LIKE 语义不同，不能合并）
    make_percent_window   —— 百分比口径窗口的 4 处构造样板
    TtlCache              —— 3 套 TTL 缓存样板
契约写在这里，是为了让"以后又散开"在测试阶段就暴露，而不是靠人盯。
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources import (TtlCache, attach_activity, ccswitch_last_activity,  # noqa: E402
                     make_percent_window)


class AttachActivityTests(unittest.TestCase):
    def test_writes_time_and_source(self):
        extras = attach_activity({}, 1700000000000, "cc-switch 请求日志")
        self.assertEqual(extras["lastActivityAt"], 1700000000000)
        self.assertEqual(extras["activitySource"], "cc-switch 请求日志")

    def test_source_is_optional(self):
        extras = attach_activity({}, 1700000000000)
        self.assertEqual(extras["lastActivityAt"], 1700000000000)
        self.assertNotIn("activitySource", extras)

    def test_no_time_writes_nothing(self):
        extras = attach_activity({"plan": "x"}, None, "来源")
        self.assertEqual(extras, {"plan": "x"})
        self.assertNotIn("lastActivityAt", extras)
        self.assertNotIn("activitySource", extras)

    def test_returns_same_object(self):
        extras = {"a": 1}
        self.assertIs(attach_activity(extras, 5, "s"), extras)


class CcSwitchLastActivityTests(unittest.TestCase):
    def _db(self, rows):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "cc-switch.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE proxy_request_logs (model TEXT, created_at INTEGER)")
        con.executemany("INSERT INTO proxy_request_logs VALUES(?,?)", rows)
        con.commit()
        con.close()
        self.addCleanup(tmp.cleanup)
        return path

    def test_exact_model_match(self):
        path = self._db([("m1", 1700000000), ("m1-extra", 1800000000)])
        self.assertEqual(ccswitch_last_activity(path, models=["m1"]), 1700000000000)

    def test_contains_is_substring_and_may_hit_other_vendors(self):
        # LIKE 语义：%flash% 会命中同名的其它厂商模型，所以只能按片段归因时用
        path = self._db([("m1", 1700000000), ("vendor-x-flash", 1800000000)])
        self.assertEqual(ccswitch_last_activity(path, contains=["flash"]), 1800000000000)

    def test_seconds_are_promoted_to_ms(self):
        path = self._db([("m1", 1700000000)])
        self.assertEqual(ccswitch_last_activity(path, models=["m1"]), 1700000000000)

    def test_milliseconds_pass_through(self):
        path = self._db([("m1", 1700000000000)])
        self.assertEqual(ccswitch_last_activity(path, models=["m1"]), 1700000000000)

    def test_no_filter_is_none(self):
        path = self._db([("m1", 1700000000)])
        self.assertIsNone(ccswitch_last_activity(path))

    def test_missing_db_is_none(self):
        self.assertIsNone(ccswitch_last_activity(Path("C:/nope/does-not-exist.db"),
                                                models=["m1"]))

    def test_no_match_is_none(self):
        path = self._db([("other", 1700000000)])
        self.assertIsNone(ccswitch_last_activity(path, models=["m1"]))

    def test_models_and_contains_are_joined(self):
        path = self._db([("m1", 1700000000), ("vendor-x-flash", 1800000000)])
        self.assertEqual(
            ccswitch_last_activity(path, models=["m1"], contains=["flash"]),
            1800000000000)


class CcSwitchProviderIdTests(unittest.TestCase):
    """provider_id 是比模型名更硬的来源标识：ZCode 的 Coding Plan 调用只靠它归因。"""

    def _db(self, rows):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "cc-switch.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE proxy_request_logs (provider_id TEXT, model TEXT, created_at INTEGER)")
        con.executemany("INSERT INTO proxy_request_logs VALUES(?,?,?)", rows)
        con.commit()
        con.close()
        self.addCleanup(tmp.cleanup)
        return path

    def test_exact_provider_id_match(self):
        path = self._db([
            ("account:bigmodel-start-plan", "GLM-5.3-Flash", 1700000000),
            ("account:bigmodel-start-plan-old", "GLM-5.3-Flash", 1800000000),
        ])
        self.assertEqual(
            ccswitch_last_activity(path, provider_ids=["account:bigmodel-start-plan"]),
            1700000000000)

    def test_provider_ids_or_with_models(self):
        path = self._db([
            ("account:bigmodel-start-plan", "GLM-5.3-Flash", 1700000000),
            ("litellm", "qwen4-max", 1800000000),
        ])
        self.assertEqual(
            ccswitch_last_activity(path, provider_ids=["account:bigmodel-start-plan"],
                                   models=["qwen4-max"]),
            1800000000000)

    def test_missing_provider_column_is_none_not_crash(self):
        tmp = tempfile.TemporaryDirectory()
        path = Path(tmp.name) / "cc-switch.db"
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE proxy_request_logs (model TEXT, created_at INTEGER)")
        con.execute("INSERT INTO proxy_request_logs VALUES('m1', 1700000000)")
        con.commit()
        con.close()
        self.addCleanup(tmp.cleanup)
        self.assertIsNone(ccswitch_last_activity(path, provider_ids=["p1"]))


class MakePercentWindowTests(unittest.TestCase):
    def test_shape_matches_manual_construction(self):
        win = make_percent_window("k", "5小时", 19.0)
        self.assertEqual(win["key"], "k")
        self.assertEqual(win["label"], "5小时")
        self.assertEqual(win["unit"], "%")
        self.assertEqual(win["used"], 19.0)
        self.assertEqual(win["limit"], 100)
        self.assertEqual(win["percent"], 19.0)
        self.assertEqual(win["remaining"], 81.0)

    def test_remaining_is_clamped_at_zero(self):
        win = make_percent_window("k", "label", 120.0)
        self.assertEqual(win["percent"], 120.0)
        self.assertEqual(win["remaining"], 0.0)

    def test_clamp_can_be_disabled_for_parity(self):
        win = make_percent_window("k", "label", 120.0, clamp=False)
        self.assertEqual(win["remaining"], -20.0)

    def test_reset_at_is_normalized_to_ms(self):
        win = make_percent_window("k", "label", 10.0, reset_at=1700000000)
        self.assertEqual(win["resetAt"], 1700000000000)

    def test_none_percent_has_no_remaining(self):
        win = make_percent_window("k", "label", None)
        self.assertIsNone(win["percent"])
        self.assertIsNone(win["remaining"])


class TtlCacheTests(unittest.TestCase):
    def setUp(self):
        self.clock = {"now": 1000}
        self.cache = TtlCache(clock=lambda: self.clock["now"])

    def test_hit_within_ttl(self):
        calls = []
        for _ in range(3):
            self.cache.get_or_set("k", 500, lambda: calls.append(1) or "v")
        self.assertEqual(len(calls), 1)

    def test_expires(self):
        calls = []
        self.cache.get_or_set("k", 500, lambda: calls.append(1) or "v")
        self.clock["now"] += 501
        self.cache.get_or_set("k", 500, lambda: calls.append(1) or "v")
        self.assertEqual(len(calls), 2)

    def test_none_is_not_cached_by_default(self):
        calls = []

        def producer():
            calls.append(1)
            return None

        self.assertIsNone(self.cache.get_or_set("k", 500, producer))
        self.assertIsNone(self.cache.get_or_set("k", 500, producer))
        self.assertEqual(len(calls), 2, "失败结果不该被缓存，否则不再重试")

    def test_cache_none_keeps_failure_quiet(self):
        calls = []

        def producer():
            calls.append(1)
            return None

        self.cache.get_or_set("k", 500, producer, cache_none=True)
        self.cache.get_or_set("k", 500, producer, cache_none=True)
        self.assertEqual(len(calls), 1, "缓存住失败结果，避免每轮都打坏接口")

    def test_callable_ttl_depends_on_result(self):
        calls = []
        ttl = lambda value: 5000 if value else 100  # noqa: E731
        self.cache.get_or_set("k", ttl, lambda: calls.append(1) or "v")
        self.clock["now"] += 200
        self.cache.get_or_set("k", ttl, lambda: calls.append(1) or "v")
        self.assertEqual(len(calls), 1)
        self.clock["now"] += 5000
        self.cache.get_or_set("k", ttl, lambda: calls.append(1) or "v")
        self.assertEqual(len(calls), 2)

    def test_clear_resets_state(self):
        calls = []
        self.cache.get_or_set("k", 500, lambda: calls.append(1) or "v")
        self.cache.clear()
        self.cache.get_or_set("k", 500, lambda: calls.append(1) or "v")
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
