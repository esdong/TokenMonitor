"""调度到期提醒的单元测试：快照解析、路径解析、状态合并。"""
import json
import os
import tempfile
import unittest
from unittest import mock

from tm import order_schedule
from tm.scheduler import Monitor


def _write_state(path, policies):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"generated_at": "2026-12-25T03:03:00+08:00",
                   "timezone": "Asia/Shanghai", "policies": policies}, fh,
                  ensure_ascii=False)


class OrderScheduleTests(unittest.TestCase):
    def test_missing_file_returns_empty(self):
        path = os.path.join(tempfile.mkdtemp(), "missing.json")
        self.assertEqual(order_schedule.load_state(path=path), {})
        self.assertEqual(order_schedule.expired_alerts(path=path), [])

    def test_broken_file_returns_empty(self):
        path = os.path.join(tempfile.mkdtemp(), "broken.json")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("{not json")
        self.assertEqual(order_schedule.expired_alerts(path=path), [])

    def test_only_expired_policies_become_alerts(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        _write_state(path, [
            {"id": "promo", "description": "限时 5 折",
             "expires_at_label": "2026-12-24 23:59",
             "expires_at_ms": 1766591940000, "active": False, "expired": True},
            {"id": "future", "description": "夜间免费",
             "expires_at_label": "2026-12-31 23:59",
             "expires_at_ms": 1767196740000, "active": True, "expired": False},
        ])
        alerts = order_schedule.expired_alerts(path=path)
        self.assertEqual(len(alerts), 1)
        alert = alerts[0]
        self.assertEqual(alert["id"], "order-schedule:promo:expired")
        self.assertEqual(alert["level"], "warn")
        self.assertEqual(alert["label"], "调度到期")
        self.assertEqual(alert["ts"], 1766591940000)
        self.assertIn("限时 5 折", alert["message"])
        self.assertIn("2026-12-24 23:59", alert["message"])
        self.assertIn("请确认是否续期", alert["message"])

    def test_expired_derived_when_flag_absent(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        _write_state(path, [
            {"id": "old", "description": "旧策略", "expires_at": "2026-12-01T00:00:00+08:00",
             "expires_at_ms": 1000, "active": False},
        ])
        alerts = order_schedule.expired_alerts(path=path)
        self.assertEqual([a["id"] for a in alerts], ["order-schedule:old:expired"])

    def test_alerts_sorted_by_expiry(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        _write_state(path, [
            {"id": "later", "description": "B", "expires_at_label": "2026-12-31 23:59",
             "expires_at_ms": 2000, "expired": True},
            {"id": "earlier", "description": "A", "expires_at_label": "2026-12-24 23:59",
             "expires_at_ms": 1000, "expired": True},
        ])
        ids = [a["id"] for a in order_schedule.expired_alerts(path=path)]
        self.assertEqual(ids, ["order-schedule:earlier:expired",
                               "order-schedule:later:expired"])

    def test_resolve_path_precedence(self):
        absolute = os.path.abspath(os.path.join(tempfile.mkdtemp(), "s.json"))
        self.assertEqual(order_schedule.resolve_state_path({"order_schedule_state": absolute}), absolute)
        relative = order_schedule.resolve_state_path({"order_schedule_state": "data/s.json"})
        self.assertEqual(relative, os.path.normpath(
            os.path.join(order_schedule.BASE_DIR, "data", "s.json")))
        with mock.patch.dict(os.environ, {order_schedule.ENV_VAR: absolute}):
            self.assertEqual(order_schedule.resolve_state_path({}), absolute)
        default = order_schedule.resolve_state_path({})
        self.assertTrue(default.endswith("order_schedule_state.json"))

    def test_monitor_puts_schedule_alerts_first(self):
        path = os.path.join(tempfile.mkdtemp(), "state.json")
        _write_state(path, [
            {"id": "promo", "description": "限时 5 折",
             "expires_at_label": "2026-12-24 23:59",
             "expires_at_ms": 1766591940000, "expired": True},
        ])
        quota_alert = {"id": "kimi-main:window:5h:warn", "level": "warn",
                       "message": "额度告警", "ts": 1}
        alerts = mock.Mock()
        alerts.active_alert_list.return_value = [quota_alert]
        alerts.event_tail.return_value = []
        monitor = Monitor({"instances": [], "alerts": {},
                           "order_schedule_state": path},
                          store=mock.Mock(), alerts=alerts)
        monitor.store.query.return_value = []
        status = monitor._build_status()
        self.assertEqual(status["alerts"][0]["id"], "order-schedule:promo:expired")
        self.assertEqual(status["alerts"][1]["id"], quota_alert["id"])


if __name__ == "__main__":
    unittest.main()
