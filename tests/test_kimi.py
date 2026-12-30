# -*- coding: utf-8 -*-
"""Kimi Coding Plan 窗口解析：只展示官方比例窗口，配额占位窗口不能冒充用量。"""
import os
import sys
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from sources.kimi import KimiAdapter  # noqa: E402


class KimiWindowParseTests(unittest.TestCase):
    def test_quota_only_legacy_windows_are_not_rendered(self):
        # 2026-12-24 实测响应：usages 不含 limit_7d，usage/limits 只有 limit+remaining
        # 没有 used（percent 无法计算）；之前被渲染成「会员周期 0.0%」并带出
        # 「已用 — / 共 100 配额」明细行。
        data = {
            "usage": {"limit": "100", "remaining": "100",
                      "resetTime": "2026-12-26T10:51:27.472797Z"},
            "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "100", "remaining": "100",
                                   "resetTime": "2026-12-24T13:51:27.472797Z"}}],
            "usages": {
                "limit_5h": {"used_ratio": 0, "reset_time": "2026-12-24T13:51:26Z"},
                "limit_month_total": {"used_ratio": 0.8958,
                                      "reset_time": "2026-12-25T10:51:27Z"},
                "limit_month_code": {"used_ratio": 0.8691,
                                     "reset_time": "2026-12-25T10:51:27Z"},
            },
        }
        result = KimiAdapter()._parse_api_usage(data, None, 0)
        self.assertEqual([w["key"] for w in result.windows],
                         ["five_hour", "monthly_total"])
        self.assertEqual([w["label"] for w in result.windows], ["5小时", "每月"])
        self.assertTrue(all(w["unit"] == "%" for w in result.windows))

    def test_ratio_windows_include_weekly_when_api_returns_it(self):
        data = {"usages": {
            "limit_5h": {"used_ratio": 0.1, "reset_time": "2026-12-24T13:51:26Z"},
            "limit_7d": {"used_ratio": 0.466, "reset_time": "2026-12-26T10:51:26Z"},
            "limit_month_total": {"used_ratio": 0.893,
                                  "reset_time": "2026-12-25T10:51:27Z"},
        }}
        result = KimiAdapter()._parse_api_usage(data, None, 0)
        self.assertEqual([w["label"] for w in result.windows],
                         ["5小时", "7天", "每月"])

    def test_legacy_windows_still_used_when_they_have_used_values(self):
        data = {
            "usage": {"used": 20, "limit": 100, "remaining": 80,
                      "resetTime": "2026-12-26T10:51:27.472797Z"},
            "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"used": 10, "limit": 100, "remaining": 90,
                                   "resetTime": "2026-12-24T13:51:27.472797Z"}}],
        }
        result = KimiAdapter()._parse_api_usage(data, None, 0)
        self.assertEqual([w["key"] for w in result.windows], ["member_cycle", "short_0"])
        self.assertEqual([w["percent"] for w in result.windows], [20.0, 10.0])


if __name__ == "__main__":
    unittest.main()
