"""核心逻辑单元测试（stdlib unittest，无第三方依赖）。

运行：python -m unittest discover -s tests
"""
import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources import Result, now_ms                   # noqa: E402
from tm import config as cfgmod                      # noqa: E402
from tm.report import build_report, balance_spend    # noqa: E402
from tm.scheduler import Monitor, health_of      # noqa: E402
from tm.store import RETENTION_DAYS, MAX_RETENTION_DAYS, Store, slim_payload  # noqa: E402


class ConfigTests(unittest.TestCase):
    def test_kimi_requires_any_credential(self):
        inst = cfgmod.default_instance("kimi-t", "kimi")
        self.assertEqual(cfgmod.config_issue(inst), "至少需要填写一项凭据")
        inst["credentials"]["api_key"] = "sk-x"
        self.assertIsNone(cfgmod.config_issue(inst))

    def test_opencode_requires_existing_db(self):
        inst = cfgmod.default_instance("oc-t", "opencode")
        inst["options"]["db_path"] = "/no/such/db.sqlite"
        self.assertIn("找不到", cfgmod.config_issue(inst) or "")
        with tempfile.NamedTemporaryFile(suffix=".sqlite") as fh:
            inst["options"]["db_path"] = fh.name
            self.assertIsNone(cfgmod.config_issue(inst))

    def test_opencode_go_without_key_is_unconfigured(self):
        inst = cfgmod.default_instance("ocg-t", "opencode_go")
        self.assertIn("Go API Key", cfgmod.config_issue(inst) or "")
        inst["credentials"]["api_key"] = "go-key"
        self.assertIsNone(cfgmod.config_issue(inst))

    def test_migration_adds_volc_api_only_once(self):
        cfg = cfgmod.default_config()
        cfg["config_version"] = 1
        cfg["instances"] = [cfgmod.default_instance("volc-main", "volc")]
        cfg["instances"][0]["credentials"] = {"access_key": "ak", "secret_key": "sk"}
        cfgmod.migrate_config(cfg)
        self.assertEqual(cfg["config_version"], cfgmod.CONFIG_VERSION)
        self.assertTrue(any(i["type"] == "volc_api" for i in cfg["instances"]))
        # 用户删掉 volc-api 后重启（版本已是当前值）：不得复活
        cfg["instances"] = [i for i in cfg["instances"] if i["type"] != "volc_api"]
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["type"] == "volc_api" for i in cfg["instances"]))

    def test_migration_drops_legacy_types(self):
        cfg = cfgmod.default_config()
        cfg["config_version"] = 1
        cfg["instances"] = [
            {"id": "old-litellm", "type": "litellm"},
            {"id": "zcode-start", "type": "zcode_snapshot", "name": "ZCode Start Plan",
             "options": {"log_dir": "C:/logs"}},
            {"id": "zc-plan", "type": "bigmodel_plan", "options": {}},
        ]
        cfgmod.migrate_config(cfg)
        types = {i["type"] for i in cfg["instances"]}
        self.assertNotIn("litellm", types)
        self.assertNotIn("zcode_snapshot", types)
        plan = next(i for i in cfg["instances"] if i["type"] == "bigmodel_plan")
        self.assertEqual(plan["options"]["log_dir"], "C:/logs")

    def test_migration_v3_splits_zcode_card(self):
        """v3：bigmodel_plan 拆出独立的 zcode_plan 卡（紧随其后、沿用 log_dir），不重复拆分。"""
        cfg = cfgmod.default_config()
        cfg["config_version"] = 2
        inst = cfgmod.default_instance("zcode-start", "bigmodel_plan")
        inst["credentials"]["api_key"] = "k"
        inst["options"]["log_dir"] = "C:/logs"
        cfg["instances"] = [inst]
        cfgmod.migrate_config(cfg)
        self.assertEqual(cfg["config_version"], cfgmod.CONFIG_VERSION)
        types = [i["type"] for i in cfg["instances"]]
        self.assertEqual(types.count("zcode_plan"), 1)
        zc = next(i for i in cfg["instances"] if i["type"] == "zcode_plan")
        self.assertEqual(zc["id"], "zcode-start-free")
        self.assertEqual(zc["options"]["log_dir"], "C:/logs")
        self.assertEqual(zc["group"], "plan")
        cfgmod.migrate_config(cfg)
        self.assertEqual(len([i for i in cfg["instances"] if i["type"] == "zcode_plan"]), 1)

    def test_default_config_has_only_scnet_account_b(self):
        cfg = cfgmod.default_config()
        scnet = [(i["id"], i["options"]["account"]) for i in cfg["instances"]
                 if str(i["type"]).startswith("scnet")]
        self.assertEqual(scnet, [("scnet-plan-b", "b"), ("scnet-api-b", "b")])
        for inst in cfg["instances"]:
            if str(inst["type"]).startswith("scnet"):
                self.assertEqual(inst["options"]["key_env"], "")

    def test_migration_v7_removes_account_a_keeps_account_b(self):
        cfg = cfgmod.default_config()
        cfg["config_version"] = 6
        a_plan = cfgmod.default_instance("scnet-plan", "scnet_token_plan")
        a_plan["options"]["account"] = "a"
        a_api = cfgmod.default_instance("scnet-api", "scnet")
        a_api["options"]["account"] = "a"
        cfg["instances"][-2:-2] = [a_plan, a_api]
        self.assertEqual(len([i for i in cfg["instances"]
                              if str(i["type"]).startswith("scnet")]), 4)
        cfgmod.migrate_config(cfg)
        self.assertEqual(cfg["config_version"], cfgmod.CONFIG_VERSION)
        scnet = [(i["id"], i["options"]["account"]) for i in cfg["instances"]
                 if str(i["type"]).startswith("scnet")]
        self.assertEqual(scnet, [("scnet-plan-b", "b"), ("scnet-api-b", "b")])
        # 再跑一次不重复建卡/不复活账号 A（幂等）
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["id"] in ("scnet-plan", "scnet-api")
                             for i in cfg["instances"]))
        self.assertEqual(len([i for i in cfg["instances"]
                              if i["id"] == "scnet-api-b"]), 1)

    def test_migration_v6_respects_deleted_account_b_cards(self):
        cfg = cfgmod.default_config()
        cfg["instances"] = [i for i in cfg["instances"]
                            if not i["id"].endswith("-b")]
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["id"].endswith("-b") for i in cfg["instances"]))

    def test_migration_v9_adds_opencode_second_card_once_and_respects_delete(self):
        cfg = cfgmod.default_config()
        cfg["instances"] = [i for i in cfg["instances"] if i["id"] != "opencode-main-2"]
        cfg["config_version"] = 8
        primary = next(i for i in cfg["instances"] if i["id"] == "opencode-main")
        primary["options"]["db_path"] = "C:/tmp/cc.db"
        cfgmod.migrate_config(cfg)
        cards = [i for i in cfg["instances"] if i["type"] == "opencode"]
        self.assertEqual([i["id"] for i in cards], ["opencode-main", "opencode-main-2"])
        second = cards[1]
        self.assertEqual(second["options"]["key_env"], "OPENCODE_GO_API_KEY_2")
        self.assertEqual(second["options"]["db_path"], "C:/tmp/cc.db")
        cfgmod.migrate_config(cfg)
        self.assertEqual(len([i for i in cfg["instances"] if i["id"] == "opencode-main-2"]), 1)
        cfg["instances"] = [i for i in cfg["instances"] if i["id"] != "opencode-main-2"]
        cfgmod.migrate_config(cfg)
        self.assertFalse(any(i["id"] == "opencode-main-2" for i in cfg["instances"]))

    def test_zcode_plan_requires_log_dir(self):
        inst = cfgmod.default_instance("zc-t", "zcode_plan")
        inst["options"]["log_dir"] = "/no/such/dir"
        self.assertIn("找不到 ZCode 日志目录", cfgmod.config_issue(inst) or "")
        inst["options"]["log_dir"] = os.path.dirname(os.path.abspath(__file__))
        self.assertIsNone(cfgmod.config_issue(inst))

    def test_bigmodel_plan_requires_api_key(self):
        inst = cfgmod.default_instance("zm-t", "bigmodel_plan")
        self.assertEqual(cfgmod.config_issue(inst), "缺少必填凭据")
        inst["credentials"]["api_key"] = "k"
        self.assertIsNone(cfgmod.config_issue(inst))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, "t.db"))

    def test_retention_never_exceeds_30_days(self):
        for table, days in RETENTION_DAYS.items():
            self.assertLessEqual(days, MAX_RETENTION_DAYS, table)
            self.assertGreaterEqual(days, 1, table)

    def test_cleanup_tiers(self):
        now = now_ms()
        day = 86_400_000
        for age in (1, 8, 20, 40):
            self.store.exec("INSERT INTO snapshots(instance_id, ts, payload) VALUES(?,?,?)",
                            ("x", now - age * day, "{}"))
            self.store.exec("INSERT INTO heartbeats(instance_id, ts, ok) VALUES(?,?,1)",
                            ("x", now - age * day))
            self.store.exec("INSERT INTO activity(ts, instance_id, kind, detail) VALUES(?,?,?,?)",
                            (now - age * day, "x", "usage", "d"))
        old = (dt.date.today() - dt.timedelta(days=40)).isoformat()
        fresh = (dt.date.today() - dt.timedelta(days=2)).isoformat()
        for date in (old, fresh):
            self.store.exec("INSERT INTO report_daily VALUES(?,?,?,?,0,'{}',0)",
                            ("x", date, "Tokens", 1.0))
        self.store.cleanup(force=True)
        # 快照/心跳 7 天：只剩 1 天前的 1 条；活动 30 天：只剩 1/8/20 天前的 3 条
        self.assertEqual(self.store.query("SELECT COUNT(*) c FROM snapshots")[0]["c"], 1)
        self.assertEqual(self.store.query("SELECT COUNT(*) c FROM heartbeats")[0]["c"], 1)
        self.assertEqual(self.store.query("SELECT COUNT(*) c FROM activity")[0]["c"], 3)
        self.assertEqual(self.store.query("SELECT COUNT(*) c FROM report_daily")[0]["c"], 1)

    def test_slim_payload_strips_raw(self):
        payload = {"ok": True, "status": "ok", "raw": {"big": "x" * 100},
                   "rawText": "y" * 100, "windows": [], "balances": [],
                   "extras": {"lastActivityAt": 1, "quota": {"amount": 1}}}
        slim = slim_payload(payload)
        self.assertNotIn("raw", slim)
        self.assertNotIn("rawText", slim)
        self.assertEqual(slim["extras"], {"lastActivityAt": 1})


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.dir, "t.db"))
        self.cfg = {"instances": [{"id": "kimi-main", "type": "kimi", "name": "Kimi", "enabled": True},
                                  {"id": "volc-api", "type": "volc_api", "name": "火山 API", "enabled": True}]}

    def _insert(self, iid, date, unit, usage):
        self.store.exec("INSERT INTO report_daily VALUES(?,?,?,?,0,'{}',0)",
                        (iid, date, unit, usage))

    def test_report_filters_by_days_not_row_count(self):
        today = dt.date.today()
        for back in range(20):
            date = (today - dt.timedelta(days=back)).isoformat()
            self._insert("kimi-main", date, "Tokens", 1.0)
        self._insert("kimi-main", today.isoformat(), "5小时Tokens", 2.0)
        data = build_report(self.store, self.cfg, 7)
        entries = data["kimi-main"]["entries"]
        dates = sorted({e["date"] for e in entries})
        self.assertEqual(len(dates), 7)
        self.assertGreaterEqual(len(entries), 8)   # 7 天 × 2 个 unit

    def test_volc_api_ignores_report_daily_rows(self):
        self._insert("volc-api", dt.date.today().isoformat(), "Tokens", 1234.0)
        data = build_report(self.store, self.cfg, 7)
        self.assertNotIn("volc-api", data)   # 无余额变化时不产出报表块

    def test_topup_is_reported_not_dropped(self):
        today = dt.date.today()
        self.store.exec(
            "INSERT INTO balance_daily VALUES(?,?,?,?,?,?,?)",
            ("volc-api", (today - dt.timedelta(days=1)).isoformat(), "API 可用余额", 100.0, 40.0, 1, 2))
        self.store.exec(
            "INSERT INTO balance_daily VALUES(?,?,?,?,?,?,?)",
            ("volc-api", today.isoformat(), "API 可用余额", 40.0, 100.0, 3, 4))
        data = build_report(self.store, self.cfg, 7)
        entries = data["volc-api"]["entries"]
        kinds = {e["unit"] for e in entries}
        self.assertIn("API 可用余额充值", kinds)
        self.assertTrue(any(e["usage"] == 60.0 for e in entries if e["unit"].endswith("充值")))

    def test_balance_spend_clamps_days(self):
        entries = balance_spend(self.store, "volc-api", 999)
        self.assertIsInstance(entries, list)


class HealthTests(unittest.TestCase):
    def base(self, **kw):
        entry = {"configured": True, "state": {"ok": True, "status": "ok", "windows": []}}
        entry.update(kw)
        return entry

    def test_levels(self):
        self.assertEqual(health_of({"configured": False})["level"], "idle")
        self.assertEqual(health_of(self.base(state=None))["level"], "idle")
        self.assertEqual(health_of(self.base(state={"ok": False, "status": "error"}))["level"], "err")
        self.assertEqual(health_of(self.base(state={"ok": False, "status": "unconfigured"}))["level"], "idle")
        self.assertEqual(health_of(self.base(state={"ok": True, "status": "partial", "windows": []}))["level"], "warn")

    def test_thresholds_follow_config(self):
        st = {"ok": True, "status": "ok", "windows": [{"percent": 70}]}
        self.assertEqual(health_of({"configured": True, "state": st},
                                  warn_pct=60, crit_pct=90)["level"], "warn")
        self.assertEqual(health_of({"configured": True, "state": st},
                                  warn_pct=80, crit_pct=95)["level"], "ok")
        st["windows"][0]["percent"] = 92
        self.assertEqual(health_of({"configured": True, "state": st},
                                  warn_pct=60, crit_pct=90)["level"], "crit")

    def test_exhausted_package_excluded_from_health(self):
        """SCNet：已耗尽的包不再把健康度顶到 crit（口径同卡片百分比）。"""
        st = {"ok": True, "status": "ok", "windows": [
            {"percent": 100, "packageExhausted": True},
            {"percent": 10}]}
        self.assertEqual(health_of({"configured": True, "state": st})["level"], "ok")
        st["windows"][1]["percent"] = 99
        self.assertEqual(health_of({"configured": True, "state": st})["level"], "crit")

    def test_all_exhausted_packages_still_crit(self):
        st = {"ok": True, "status": "ok", "windows": [
            {"percent": 100, "packageExhausted": True}]}
        self.assertEqual(health_of({"configured": True, "state": st})["level"], "crit")


class NvidiaProbeTests(unittest.TestCase):
    """首包 90 秒未返回时补测一次，两次都失败就交给下一轮（不无限重试）。"""

    def test_probe_retries_once_then_reports_attempts(self):
        import sources.nvidia as nv
        ok = {"ttftMs": 1200, "tokensPerSec": 12}
        with mock.patch.object(nv, "_probe_once", side_effect=[None, ok]) as m:
            perf = nv.probe_perf("key", "model")
            self.assertEqual(m.call_count, 2)
        self.assertEqual(perf["ttftMs"], 1200)
        self.assertEqual(perf["attempts"], 2)

    def test_probe_gives_up_after_two_attempts(self):
        import sources.nvidia as nv
        with mock.patch.object(nv, "_probe_once", return_value=None) as m:
            self.assertIsNone(nv.probe_perf("key", "model"))
            self.assertEqual(m.call_count, nv.PERF_ATTEMPTS)
        self.assertEqual(nv.PERF_TIMEOUT_S, 90)


class RefreshTierTests(unittest.TestCase):
    """卡片刷新档位（2026-12-06）：近期活跃 2 分钟 / 桌面主卡 5 分钟 / 聚合与其余 10 分钟。"""

    def _monitor(self, count=9, *, ordering="activity", manual_order=None):
        instances = [{"id": f"i{i}", "type": f"t{i}", "name": f"T{i}",
                      "group": "plan", "enabled": True, "interval": 300,
                      "credentials": {}, "options": {}} for i in range(count)]
        cfg = {"instances": instances, "alerts": {},
               "ordering": ordering, "manual_order": manual_order or []}
        return Monitor(cfg, store=mock.Mock())

    def test_active_card_refreshes_every_two_minutes(self):
        from sources import now_ms
        mon = self._monitor(3)
        mon.last_activity = {"i2": now_ms() - 60_000}
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("i2"), 120)
            # 未活跃但还在前 7 张主卡 → 5 分钟
            self.assertEqual(mon.refresh_interval("i0"), 300)
            self.assertEqual(mon.refresh_interval("i1"), 300)

    def test_eighth_card_and_beyond_refresh_every_ten_minutes(self):
        mon = self._monitor(9)
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            for iid in ("i0", "i6"):
                self.assertEqual(mon.refresh_interval(iid), 300)
            for iid in ("i7", "i8"):
                self.assertEqual(mon.refresh_interval(iid), 600)

    def test_exactly_eight_groups_are_all_visible_main_cards(self):
        # 前端仅超过 8 张才生成聚合卡：恰好 8 张时 8 张全可见，都应走 5 分钟档。
        mon = self._monitor(8)
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            for i in range(8):
                self.assertEqual(mon.refresh_interval(f"i{i}"), 300)

    def test_non_scnet_same_type_keys_are_separate_cards(self):
        # 非 SCNet 来源每个实例独立成卡：一把 Key 活跃不能把同 type 另一把的轮询提到 2 分钟。
        from sources import now_ms
        mon = self._monitor(8)
        extra = {"id": "i0b", "type": "t0", "name": "T0b", "group": "plan",
                 "enabled": True, "interval": 300, "credentials": {}, "options": {}}
        mon.cfg["instances"].append(extra)
        mon.last_activity = {"i0": now_ms() - 60_000}
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("i0"), 120)
            self.assertEqual(mon.refresh_interval("i0b"), 600)  # 第 9 张卡落入聚合档

    def test_scnet_same_type_keeps_one_card_tier(self):
        # SCNet 两张卡按设计合并显示：任一成员活跃，整张卡都按 2 分钟刷新。
        from sources import now_ms
        mon = self._monitor(8)
        mon.cfg["instances"][0]["type"] = "scnet"
        extra = {"id": "sc1", "type": "scnet", "name": "SC1", "group": "api",
                 "enabled": True, "interval": 300, "credentials": {}, "options": {}}
        mon.cfg["instances"].append(extra)
        mon.last_activity = {"i0": now_ms() - 60_000}
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("i0"), 120)
            self.assertEqual(mon.refresh_interval("sc1"), 120)

    @staticmethod
    def _opencode_go(iid):
        return {"id": iid, "type": "opencode_go", "name": iid, "group": "plan",
                "enabled": True, "interval": 300, "credentials": {}, "options": {}}

    def _monitor_with(self, instances):
        cfg = {"instances": instances, "alerts": {},
               "ordering": "activity", "manual_order": []}
        return Monitor(cfg, store=mock.Mock())

    def test_opencode_go_keys_are_separate_cards(self):
        # 独立订阅按实例拆卡：一把 Key 活跃不能把另一把的轮询也提到 2 分钟。
        from sources import now_ms
        mon = self._monitor_with([self._opencode_go("go-a"), self._opencode_go("go-b")])
        mon.last_activity = {"go-a": now_ms() - 60_000}
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("go-a"), 120)
            self.assertEqual(mon.refresh_interval("go-b"), 300)

    def test_split_cards_count_toward_desktop_limit(self):
        # 9 把独立订阅 Key = 9 张卡：前 7 张主卡 5 分钟，后 2 张聚合档 10 分钟。
        mon = self._monitor_with([self._opencode_go(f"go{i}") for i in range(9)])
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            for i in range(7):
                self.assertEqual(mon.refresh_interval(f"go{i}"), 300)
            for i in (7, 8):
                self.assertEqual(mon.refresh_interval(f"go{i}"), 600)

    def test_manual_ordering_decides_main_cards(self):
        # 桌面端用"最近使用"排序时按活跃度，用手动排序时按 manual_order。
        mon = self._monitor(9, ordering="manual",
                            manual_order=[f"i{i}" for i in range(7, 9)] + [f"i{i}" for i in range(7)])
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("i7"), 300)
            self.assertEqual(mon.refresh_interval("i8"), 300)
            self.assertEqual(mon.refresh_interval("i5"), 600)
            self.assertEqual(mon.refresh_interval("i6"), 600)

    def test_activity_beats_aggregate_tier(self):
        from sources import now_ms
        mon = self._monitor(9)
        mon.last_activity = {"i8": now_ms() - 2 * 60_000}
        with mock.patch.object(cfgmod, "is_configured", return_value=True):
            self.assertEqual(mon.refresh_interval("i8"), 120)


class CallActivityClassificationTests(unittest.TestCase):
    """窗口重置/手动探测不是调用，不能顶替“上次调用”时间。"""

    def _monitor(self):
        from tm.scheduler import Monitor
        store = Store(os.path.join(tempfile.mkdtemp(), "t.db"))
        return Monitor({"instances": [], "alerts": {}}, store=store), store

    def test_restore_uses_only_real_call_activity(self):
        mon, store = self._monitor()
        for ts, kind in ((3000, "reset"), (2000, "probe"), (1000, "usage")):
            store.exec(
                "INSERT INTO activity(ts, instance_id, kind, detail) VALUES(?,?,?,?)",
                (ts, "volc-main", kind, kind))
        mon._restore_last_activity("volc-main")
        self.assertEqual(mon.last_activity["volc-main"], 1000)

    def test_restore_ignores_database_with_only_synthetic_events(self):
        mon, store = self._monitor()
        for ts, kind in ((3000, "reset"), (2000, "probe")):
            store.exec(
                "INSERT INTO activity(ts, instance_id, kind, detail) VALUES(?,?,?,?)",
                (ts, "volc-main", kind, kind))
        mon._restore_last_activity("volc-main")
        self.assertNotIn("volc-main", mon.last_activity)

    def test_manual_probe_does_not_become_last_call(self):
        from tm.registry import ADAPTERS
        mon, store = self._monitor()
        instance = {
            "id": "probe-test", "type": "deepseek", "name": "Probe",
            "group": "api", "enabled": True, "interval": 300,
            "credentials": {"api_key": "x"}, "options": {},
        }

        class ProbeAdapter:
            @staticmethod
            def probe(_instance):
                return Result(ok=True, status="ok")

        with mock.patch.dict(ADAPTERS, {"deepseek": ProbeAdapter()}), \
                mock.patch.object(cfgmod, "is_configured", return_value=True):
            result = mon.poll_instance(instance, probe=True)
        self.assertTrue(result.ok)
        self.assertNotIn("probe-test", mon.last_activity)
        rows = store.query("SELECT kind FROM activity WHERE instance_id=?", ("probe-test",))
        self.assertEqual([row["kind"] for row in rows], ["probe"])

    def test_unsubscribed_state_still_records_explicit_activity(self):
        # 账号"未开通"不代表没被调用：ZCode 客户端已在使用、配额接口却返回未订阅，
        # 若因 status=unsubscribed 直接返回，卡片永远停在旧的“上次调用”。
        from tm.registry import ADAPTERS
        mon, _store = self._monitor()
        instance = {
            "id": "zcode-state", "type": "deepseek", "name": "Unsubscribed",
            "group": "plan", "enabled": True, "interval": 300,
            "credentials": {"api_key": "x"}, "options": {},
        }

        class UnsubscribedAdapter:
            @staticmethod
            def fetch(_instance):
                return Result(ok=False, status="unsubscribed",
                              extras={"lastActivityAt": 4321,
                                      "activitySource": "cc-switch 请求日志"})

        with mock.patch.dict(ADAPTERS, {"deepseek": UnsubscribedAdapter()}), \
                mock.patch.object(cfgmod, "is_configured", return_value=True):
            result = mon.poll_instance(instance)
        self.assertEqual(result.status, "unsubscribed")
        self.assertEqual(mon.last_activity.get("zcode-state"), 4321)

    def test_window_reset_does_not_become_last_call(self):
        mon, store = self._monitor()
        previous = {"windows": [{"key": "weekly", "label": "7天",
                                 "used": 100, "unit": "AFP"}]}
        current = {"windows": [{"key": "weekly", "label": "7天",
                                "used": 0, "unit": "AFP"}]}
        with mock.patch.object(mon, "_prev_snapshot", return_value=previous):
            mon._detect_activity({"id": "volc-main"}, current)
        self.assertNotIn("volc-main", mon.last_activity)
        rows = store.query("SELECT kind FROM activity WHERE instance_id=?", ("volc-main",))
        self.assertEqual([row["kind"] for row in rows], ["reset"])

    def test_usage_still_updates_last_call(self):
        mon, _store = self._monitor()
        previous = {"windows": [{"key": "weekly", "label": "7天",
                                 "used": 10, "unit": "AFP"}]}
        current = {"windows": [{"key": "weekly", "label": "7天",
                                "used": 11, "unit": "AFP"}]}
        with mock.patch.object(mon, "_prev_snapshot", return_value=previous):
            mon._detect_activity({"id": "volc-main"}, current)
        self.assertGreater(mon.last_activity["volc-main"], 0)


class BillSpendWindowTests(unittest.TestCase):
    """火山"近 24 小时"必须来自官方按量账单的 5 分钟明细段，而不是自然日合计或估算。"""

    def _rows(self):
        return [
            {"ExpenseBeginTime": "2026-11-26 12:40:00", "PayableAmount": "1.25"},
            {"ExpenseBeginTime": "2026-11-26 12:45:00", "PayableAmount": "0.80"},
            {"ExpenseBeginTime": "2026-11-26 13:10:00", "PayableAmount": "2.00"},
            {"ExpenseBeginTime": "2026-11-25 20:00:00", "PayableAmount": "9.99"},   # 窗口外
            {"ExpenseBeginTime": "", "TradeTime": "2026-11-26 13:30:00", "PayableAmount": "0.15"},
            {"ExpenseBeginTime": "bad", "PayableAmount": "5.00"},                   # 无法解析
            {"ExpenseBeginTime": "2026-11-26 12:40:00", "PayableAmount": None},
        ]

    def test_segment_time_is_local_epoch(self):
        import sources.volc as volc
        stamp = volc.bill_segment_ms("2026-11-26 12:40:00")
        expect = int(dt.datetime(2026, 11, 26, 12, 40).timestamp() * 1000)
        self.assertEqual(stamp, expect)
        self.assertIsNone(volc.bill_segment_ms(""))
        self.assertIsNone(volc.bill_segment_ms("2026-11-26"))

    def test_window_sums_only_segments_inside(self):
        import sources.volc as volc
        since = int(dt.datetime(2026, 11, 25, 18, 0).timestamp() * 1000)
        got = volc.sum_bill_window(self._rows(), since)
        # 前一天 20:00 那条也在 24h 窗口内；PayableAmount 为空的行按 0 元计入段数
        self.assertEqual(got["rows"], 6)
        self.assertAlmostEqual(got["amount"], 14.19, places=2)
        self.assertEqual(got["hours"], 3)

    def test_window_excludes_older_segments(self):
        import sources.volc as volc
        since = int(dt.datetime(2026, 11, 26, 12, 0).timestamp() * 1000)
        got = volc.sum_bill_window(self._rows(), since)
        self.assertEqual(got["rows"], 5)
        self.assertAlmostEqual(got["amount"], 4.2, places=2)
        self.assertEqual(got["hours"], 2)     # 12 点段 + 13 点段


class QuotaScrapeScheduleTests(unittest.TestCase):
    """quota 现在跟随卡片刷新档位（静默抓取后不再限制 08:00 / 20:00 时段）。"""

    def _due(self, age_seconds, tier=300):
        import tm.quota_scrape as qs
        monitor = mock.Mock()
        monitor.refresh_interval.return_value = tier
        scraper = qs.DailyQuotaScraper(monitor)
        quota = {"fetchedAt": now_ms() - int(age_seconds * 1000)}
        with mock.patch.object(qs, "load_quota", return_value=quota):
            return scraper.due()

    def test_follows_card_tier(self):
        self.assertFalse(self._due(60, tier=300))      # 1 分钟前抓过，5 分钟档未到
        self.assertTrue(self._due(360, tier=300))       # 6 分钟前抓过，超过 5 分钟档
        self.assertFalse(self._due(60, tier=120))
        self.assertTrue(self._due(150, tier=120))

    def test_no_time_window_anymore(self):
        # 静默抓取随时可做，不再区分 08:00/20:00 与深夜
        self.assertTrue(self._due(3600, tier=300))


class QuotaBrowserTests(unittest.TestCase):
    def test_browser_name_prefers_edge_over_chrome(self):
        import tm.quota_scrape as qs
        chrome = "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36"
        edge = "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36 Edg/158.0.0.0"
        self.assertEqual(qs.browser_name(chrome), "Chrome")
        self.assertEqual(qs.browser_name(edge), "Edge")
        self.assertIsNone(qs.browser_name(""))

    def test_direct_read_returns_available_balance(self):
        import tm.quota_scrape as qs
        from tm import direct_http
        body = json.dumps({"Result": {"AvailableBalance": "17928.62"}})
        response = direct_http.Response(200, "https://console.volcengine.com/api/x",
                                        body, {})
        with mock.patch.object(qs.direct_http, "request", return_value=response):
            amount, error, auth, _headers = qs._read_direct("a=1")
        self.assertEqual(amount, 17928.62)
        self.assertIsNone(error)
        self.assertFalse(auth)

    def test_direct_read_reports_console_error(self):
        import tm.quota_scrape as qs
        from tm import direct_http
        body = json.dumps({"ResponseMetadata": {"Error": {
            "Code": "InvalidCSRFToken", "Message": "无效的 CSRF Token。"}}})
        response = direct_http.Response(200, "https://console.volcengine.com/api/x",
                                        body, {})
        with mock.patch.object(qs.direct_http, "request", return_value=response):
            amount, error, auth, _headers = qs._read_direct("a=1")
        self.assertIsNone(amount)
        self.assertIn("InvalidCSRFToken", error)
        self.assertTrue(auth)

    def test_signin_redirect_is_reported_as_login_problem(self):
        import tm.quota_scrape as qs
        from tm import direct_http
        response = direct_http.Response(
            200, "https://signin.volcengine.com/auth/login", "<html></html>", {})
        with mock.patch.object(qs.direct_http, "request", return_value=response):
            amount, error, auth, _headers = qs._read_direct("a=1")
        self.assertIsNone(amount)
        self.assertTrue(auth)
        self.assertIn("登录", error)


if __name__ == "__main__":
    unittest.main()
