"""ZCode 官方额度接口、计划 entitlement 与日志回退测试。"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources import zcode_snapshot as zs  # noqa: E402


def plan_payload(*, used=None, total=300_000_000, bucket_id=None,
                 starts_at=None, ends_at=None, effective_at=None, status="active"):
    now = int(time.time())
    starts_at = starts_at or now - 3600
    ends_at = ends_at or now + 86_400
    effective_at = effective_at or now - 1800
    payload = {
        "server_time": now,
        "plans": [{
            "user_plan_id": "upl-test", "plan_id": "zcode-weekend-test",
            "name": "ZCODE WEEKEND BUILD", "status": status,
            "starts_at": starts_at, "ends_at": ends_at,
            "entitlements": [{
                "entitlement_id": "ent-test", "show_name": "GLM-5.3-Flash",
                "unit_type": "token", "capabilities": ["model:glm-5.3-flash"],
                "grant_units": total, "period": "one_time",
                "effective_at": effective_at,
            }],
        }],
        "balances": [],
    }
    if used is not None:
        payload["balances"].append({
            "bucket_id": bucket_id or "bucket-test", "user_plan_id": "upl-test",
            "plan_id": "zcode-weekend-test", "entitlement_id": "ent-test",
            "show_name": "GLM-5.3-Flash", "unit_type": "token",
            "capabilities": ["model:glm-5.3-flash"],
            "total_units": total, "used_units": used,
            "remaining_units": total - used, "available_units": total - used,
            "expires_at": ends_at,
        })
    return payload


def snapshot(payload, source="log", server_epoch=None):
    return {
        "server_epoch": server_epoch or payload["server_time"],
        "observed_at": "2026-11-28T12:00:00Z",
        "payload": payload, "source": source,
    }


class IssueParsingTests(unittest.TestCase):
    def test_plan_entitlement_without_balance_is_not_lost(self):
        issues = zs._issues([snapshot(plan_payload())])
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["planName"], "ZCODE WEEKEND BUILD")
        self.assertEqual(issue["model"], "GLM-5.3-Flash")
        self.assertEqual(issue["total"], 300_000_000)
        self.assertEqual(issue["used"], 0)
        self.assertEqual(issue["remaining"], 300_000_000)
        self.assertIsNone(issue["bucketId"])

    def test_balance_overrides_plan_grant_without_duplicate(self):
        issues = zs._issues([snapshot(plan_payload(used=12_500_000))])
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["total"], 300_000_000)
        self.assertEqual(issue["used"], 12_500_000)
        self.assertEqual(issue["remaining"], 287_500_000)
        self.assertEqual(issue["bucketId"], "bucket-test")

    def test_expired_plan_is_normalized(self):
        now = int(time.time())
        issues = zs._issues([snapshot(plan_payload(starts_at=now - 7200,
                                                   ends_at=now - 3600),
                                      server_epoch=now)])
        self.assertEqual(issues[0]["planStatus"], "expired")


class AdapterFetchTests(unittest.TestCase):
    def setUp(self):
        zs._API_HISTORY.clear()

    def test_api_snapshot_is_preferred_and_not_stale(self):
        api_payload = plan_payload(used=0)
        api_snapshot = snapshot(api_payload, source="api")
        api_snapshot["app_version"] = "4.0.0"
        with mock.patch.object(zs, "_read_history", return_value=[]), \
                mock.patch.object(zs, "_fetch_api_snapshot",
                                  return_value=(api_snapshot, None)), \
                mock.patch.object(zs, "_api_history", return_value=[api_snapshot]):
            result = zs.ZcodeSnapshotAdapter().fetch({"options": {"stale_minutes": 15}})
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.extras["snapshotSource"], "api")
        self.assertFalse(result.extras["snapshotStale"])
        self.assertEqual(result.extras["currentIssue"]["planName"], "ZCODE WEEKEND BUILD")
        self.assertEqual(len(result.windows), 1)
        self.assertEqual(result.windows[0]["limit"], 300_000_000)
        self.assertEqual(result.windows[0]["percent"], 0.0)
        self.assertEqual(result.quality["level"], "official_api_exact")

    def test_api_failure_falls_back_to_log_and_exposes_reason(self):
        log_payload = plan_payload(used=0)
        log_snapshot = snapshot(log_payload, source="log")
        with mock.patch.object(zs, "_read_history", return_value=[log_snapshot]), \
                mock.patch.object(zs, "_fetch_api_snapshot",
                                  return_value=(None, "HTTP 400: Bad Request")), \
                mock.patch.object(zs, "_api_history", return_value=[]):
            result = zs.ZcodeSnapshotAdapter().fetch({"options": {"stale_minutes": 15}})
        self.assertTrue(result.ok)
        self.assertEqual(result.extras["snapshotSource"], "log")
        self.assertIn("HTTP 400", result.extras["snapshotApiError"])
        self.assertIn("官方接口刷新失败", result.error)
        self.assertEqual(result.quality["level"], "official_client_snapshot")
        self.assertEqual(result.windows[0]["limit"], 300_000_000)

    def test_usage_increase_sets_last_activity_and_source(self):
        now = int(time.time())
        older = snapshot(plan_payload(used=100, starts_at=now - 7200, ends_at=now + 86_400),
                         source="log", server_epoch=now - 600)
        newer = snapshot(plan_payload(used=200, starts_at=now - 7200, ends_at=now + 86_400),
                         source="api", server_epoch=now - 60)
        with mock.patch.object(zs, "_read_history", return_value=[older]), \
                mock.patch.object(zs, "_fetch_api_snapshot",
                                  return_value=(None, "HTTP 400: Bad Request")), \
                mock.patch.object(zs, "_api_history", return_value=[newer]):
            result = zs.ZcodeSnapshotAdapter().fetch({"options": {"stale_minutes": 15}})
        self.assertEqual(result.extras["lastActivityAt"], (now - 60) * 1000)
        self.assertIn("ZCode", result.extras["activitySource"])

    def test_no_history_reports_api_error(self):
        with mock.patch.object(zs, "_read_history", return_value=[]), \
                mock.patch.object(zs, "_fetch_api_snapshot",
                                  return_value=(None, "未找到 ZCode 登录凭据")), \
                mock.patch.object(zs, "_api_history", return_value=[]):
            result = zs.ZcodeSnapshotAdapter().fetch({"options": {}})
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "blocked")
        self.assertIn("官方接口刷新失败", result.error)


class CredentialExtractionTests(unittest.TestCase):
    def test_token_is_read_from_leveldb_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            leveldb = Path(tmp) / "zcode-coding-plan" / "Local Storage" / "leveldb"
            leveldb.mkdir(parents=True)
            token = "eyJhbGciOiJIUzI1NiJ9.eyJ1c2VyX2lkIjoiMSJ9.signature"
            (leveldb / "000003.log").write_bytes(
                b'zcodejwttoken\xcd\x01\x01' + token.encode("ascii") + b"\x00")
            self.assertEqual(zs._credential_token(tmp), token)

    def test_device_mid_prefers_telemetry_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "telemetry-state.json").write_text(
                json.dumps({"deviceMid": "ea815b40-921e-4169-8c79-89182a62950a"}),
                encoding="utf-8")
            self.assertEqual(zs._device_mid(state_dir=tmp, partitions=tmp),
                             "ea815b40-921e-4169-8c79-89182a62950a")


if __name__ == "__main__":
    unittest.main()
