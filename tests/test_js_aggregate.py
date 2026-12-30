# -*- coding: utf-8 -*-
"""前端窗口聚合口径（SCNet 多账号/多套餐）。

回归点（2026-12-14）：`aggregateWindowStates` 必须先按实例应用
“分母只算有余量套餐包”的规则，再跨实例合并。若先合并再过滤，账号 A
全部耗尽、账号 B 有余额时，A 的 100% 会被当成历史包丢掉，整卡显示成
B 的 0%，看起来像“没有任何消耗”。
"""
import json
import os
import shutil
import subprocess
import unittest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(BASE, "web", "app.js")
NODE = shutil.which("node")


def _function_source(source, name):
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        char = source[index]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"unbalanced function: {name}")


def _window(used, limit, exhausted, key="scnet_tp_credits"):
    return {
        "key": key,
        "label": "套餐额度",
        "used": used,
        "limit": limit,
        "unit": "Credits",
        "percent": round(used / limit * 10000) / 100 if limit else 0,
        "remaining": limit - used,
        "resetAt": 1799510399000,
        "packageExhausted": exhausted,
    }


@unittest.skipUnless(NODE, "node not installed")
class AggregateWindowStatesTests(unittest.TestCase):
    def _aggregate(self, cases):
        with open(APP, encoding="utf-8") as handle:
            source = handle.read()
        functions = "\n".join([
            _function_source(source, "sumNumbers"),
            _function_source(source, "aggregateWindowStates"),
        ])
        script = functions + "\n" + (
            "const cases = " + json.dumps(cases) + ";\n"
            "const out = cases.map((c) => {\n"
            "  const w = aggregateWindowStates(c.states)[0];\n"
            "  return {used: w.used, limit: w.limit, remaining: w.remaining,\n"
            "          percent: w.percent, exhausted: w.packageExhausted,\n"
            "          resetAt: w.resetAt};\n"
            "});\n"
            "console.log(JSON.stringify(out));\n")
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_exhausted_account_stays_in_group_total(self):
        # 账号 A 两个包全部耗尽；账号 B 一个 50k 包未用。
        # 逐实例池：A 退回全部（100%），B 保留；合并 = 110000 / 160000。
        out = self._aggregate([{"states": [
            {"windows": [_window(60000, 60000, True), _window(50000, 50000, True)]},
            {"windows": [_window(0, 50000, False)]},
        ]}])[0]
        self.assertEqual(out["used"], 110000)
        self.assertEqual(out["limit"], 160000)
        self.assertEqual(out["remaining"], 50000)
        self.assertAlmostEqual(out["percent"], 68.75)
        self.assertNotIn("exhausted", out)

    def test_active_package_replaces_exhausted_history_within_account(self):
        out = self._aggregate([{"states": [
            {"windows": [_window(100, 100, True), _window(10, 50, False)]},
        ]}])[0]
        self.assertEqual(out["used"], 10)
        self.assertEqual(out["limit"], 50)
        self.assertEqual(out["percent"], 20)

    def test_all_packages_exhausted_is_100_percent(self):
        out = self._aggregate([{"states": [
            {"windows": [_window(100, 100, True)]},
        ]}])[0]
        self.assertEqual(out["used"], 100)
        self.assertEqual(out["limit"], 100)
        self.assertEqual(out["percent"], 100)
        self.assertTrue(out["exhausted"])

    def test_windows_without_flag_keep_old_summing(self):
        out = self._aggregate([{"states": [
            {"windows": [_window(30, 100, False)]},
            {"windows": [_window(0, 50, False)]},
        ]}])[0]
        self.assertEqual(out["used"], 30)
        self.assertEqual(out["limit"], 150)
        self.assertEqual(out["percent"], 20)

    def test_reset_at_takes_min_across_instances(self):
        # 2026-12-24：`for (const field of ("resetAt", ...))` 是逗号表达式，
        # 只会遍历 "fetchedAt" 的单个字符，resetAt 实际沿用 items[0]（B 账号）。
        # 数组写法后，合并窗口取各实例最小值（A 仍有余额的包 12/30 优先）。
        first = _window(100, 100, True)
        second = _window(0, 50, False)
        first["resetAt"] = 2000
        second["resetAt"] = 1000
        out = self._aggregate([{"states": [
            {"windows": [first]},
            {"windows": [second]},
        ]}])[0]
        self.assertEqual(out["resetAt"], 1000)


@unittest.skipUnless(NODE, "node not installed")
class AggregateCoreValueTests(unittest.TestCase):
    """聚合行核心值必须与"整卡合并窗口"同源（2026-12-14）。

    服务端 display.coreValue 是单实例口径。SCNet A 两个包全耗尽、B 还有
    50000 未用时，主卡环按合并窗口显示 69%，聚合行若照抄 A 的 coreValue
    会显示 100%，同一张卡出现两个数字。
    """

    def _core(self, cases):
        with open(APP, encoding="utf-8") as handle:
            source = handle.read()
        functions = "\n".join([
            _function_source(source, "sumNumbers"),
            _function_source(source, "aggregateWindowStates"),
            _function_source(source, "displayOf"),
            _function_source(source, "ringNumber"),
            _function_source(source, "aggCoreValue"),
        ])
        script = functions + "\n" + (
            "const cases = " + json.dumps(cases) + ";\n"
            "const out = cases.map((c) => {\n"
            "  const state = {windows: aggregateWindowStates(c.states)};\n"
            "  if (c.coreValue !== undefined) {\n"
            "    state.extras = {display: {coreValue: c.coreValue}};\n"
            "  }\n"
            "  return aggCoreValue({state});\n"
            "});\n"
            "console.log(JSON.stringify(out));\n")
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_uses_merged_windows_not_one_member_core(self):
        out = self._core([{
            "coreValue": "已用 100%",
            "states": [
                {"windows": [_window(60000, 60000, True),
                             _window(50000, 50000, True)]},
                {"windows": [_window(0, 50000, False)]},
            ],
        }])[0]
        self.assertEqual(out, "已用 69%")

    def test_money_core_is_kept(self):
        out = self._core([
            {"coreValue": "¥17,895.47",
             "states": [{"windows": [_window(100, 100, False)]}]},
            {"coreValue": "可达 4/4", "states": [{"windows": []}]},
            {"coreValue": "未开通", "states": [{"windows": []}]},
        ])
        self.assertEqual(out, ["¥17,895.47", "可达 4/4", "未开通"])

    def test_non_alertable_estimate_keeps_server_core(self):
        # opencode 的"观测峰值"是估算窗口（alertable=False），不能覆盖核心值。
        out = self._core([{
            "coreValue": "已用 46%",
            "states": [{"windows": [{"key": "observed_peak", "label": "今日",
                                     "used": 45.59, "limit": 100, "unit": "%",
                                     "percent": 45.59, "remaining": 54.41,
                                     "alertable": False}]}],
        }])[0]
        self.assertEqual(out, "已用 46%")

    def test_multi_window_takes_tightest(self):
        out = self._core([{
            "coreValue": "已用 35%",
            "states": [{"windows": [
                _window(0, 100, False, key="five_hour"),
                _window(0, 100, False, key="weekly"),
                _window(35, 100, False, key="monthly"),
            ]}],
        }])[0]
        self.assertEqual(out, "已用 35%")


@unittest.skipUnless(NODE, "node not installed")
class ScnetTotalRemainingTests(unittest.TestCase):
    """A/B 合并卡只汇总 tokens 剩余量；百分比/其它单位不参与。"""

    def _total(self, windows):
        with open(APP, encoding="utf-8") as handle:
            source = handle.read()
        functions = _function_source(source, "scnetTotalRemaining")
        script = functions + "\n" + (
            "const windows = " + json.dumps(windows) + ";\n"
            "console.log(JSON.stringify(scnetTotalRemaining({windows})));\n")
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_sums_tokens_across_accounts(self):
        self.assertEqual(self._total([
            {"unit": "tokens", "remaining": 88700308},
            {"unit": "tokens", "remaining": 0},
            {"unit": "%", "remaining": 50},
        ]), 88700308)

    def test_returns_null_without_remaining(self):
        self.assertIsNone(self._total([{"unit": "%", "remaining": 50}]))


def _const_source(source, name):
    start = source.index(f"const {name} =")
    end = source.index("\n", start)
    return source[start:end]


@unittest.skipUnless(NODE, "node not installed")
class CardGroupingTests(unittest.TestCase):
    """非 SCNet 来源每个实例独立成卡；SCNet 两卡仍按设计合并显示（2026-12-23）。

    旧行为把所有同 type 实例并成一张卡并把 used/limit 相加：Go 1 月额度
    100/100 + Go 2 0/100 → 50%，看起来"还有余额"，把已耗尽的 Key 掩盖掉。
    未来每个 provider 都可能接入第二把 API Key，因此统一按实例拆卡，仅 SCNet
    保持原来的合并显示。"""

    @staticmethod
    def _entry(iid, itype="opencode_go", used=100):
        return {
            "id": iid, "type": itype, "name": iid, "group": "plan", "enabled": True,
            "configured": True, "interval": 300, "lastActivityAt": None, "nextDueIn": 0,
            "health": {"level": "ok"},
            "state": {
                "ok": True, "status": "ok", "latencyMs": 1, "fetchedAt": 1,
                "usages": [], "balances": [],
                "windows": [{"key": "monthly", "label": "每月", "used": used,
                             "limit": 100, "unit": "%", "percent": used, "remaining": 100 - used}],
            },
        }

    def _groups(self, entries):
        with open(APP, encoding="utf-8") as handle:
            source = handle.read()
        functions = "\n".join([
            _const_source(source, "MERGED_CARD_TYPES"),
            _const_source(source, "HEALTH_RANK"),
            "function tabletLayout() { return false; }",
            "function periodMinutes() { return 0; }",
            _function_source(source, "sumNumbers"),
            _function_source(source, "aggregateWindowStates"),
            _function_source(source, "aggregateUsageStates"),
            _function_source(source, "sumTokenFields"),
            _function_source(source, "aggregateBalanceStates"),
            _function_source(source, "worstHealth"),
            _function_source(source, "cardKeyOf"),
            _function_source(source, "groupInstances"),
        ])
        script = functions + "\n" + (
            "const entries = " + json.dumps(entries) + ";\n"
            "const out = groupInstances(entries).map((g) => ({\n"
            "  id: g.id, type: g.type, count: g.instanceCount,\n"
            "  monthly: (g.state.windows.find((w) => w.key === 'monthly') || {}).percent,\n"
            "}));\n"
            "console.log(JSON.stringify(out));\n")
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    def test_opencode_go_keys_get_one_card_each(self):
        out = self._groups([self._entry("go-1", used=100), self._entry("go-2", used=0)])
        self.assertEqual([g["id"] for g in out], ["go-1", "go-2"])
        self.assertEqual([g["count"] for g in out], [1, 1])
        # 不再相加：旧口径会得出 (100+0)/(100+100) = 50%
        self.assertEqual([g["monthly"] for g in out], [100, 0])
        self.assertEqual([g["type"] for g in out], ["opencode_go", "opencode_go"])

    def test_other_types_also_get_one_card_per_key(self):
        out = self._groups([self._entry("k1", "kimi", used=100),
                            self._entry("k2", "kimi", used=0)])
        self.assertEqual([g["id"] for g in out], ["k1", "k2"])
        self.assertEqual([g["count"] for g in out], [1, 1])
        # 不再相加：旧口径会得出 (100+0)/(100+100) = 50%
        self.assertEqual([g["monthly"] for g in out], [100, 0])

    def test_scnet_cards_stay_merged_by_type(self):
        out = self._groups([self._entry("sc1", "scnet", used=100),
                            self._entry("sc2", "scnet", used=0)])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "scnet")
        self.assertEqual(out[0]["count"], 2)
        self.assertEqual(out[0]["monthly"], 50)  # SCNet 按设计合并显示，保持原口径


@unittest.skipUnless(NODE, "node not installed")
class AggregateSwapGroupingTests(unittest.TestCase):
    """聚合卡点来源名称换入最后一张主卡（2026-12-26）。

    桌面 7 主卡 + 聚合、iPad 3 主卡 + 聚合；点击聚合成员后它替换最后一张
    主卡，原最后一张主卡回到聚合卡（按最近调用排序）；来源自然进入主卡、
    消失或来源数不足时清空换入选择，避免钉住过期 id。
    """

    def _dashboard(self, case):
        with open(APP, encoding="utf-8") as handle:
            source = handle.read()
        functions = "\n".join([
            _function_source(source, "sortAggMembers"),
            _function_source(source, "aggregateGroup"),
            _function_source(source, "dashboardGroups"),
        ])
        script = functions + "\n" + (
            "const c = " + json.dumps(case) + ";\n"
            "const out = dashboardGroups(c.ordered, c.limit, c.promotedId, c.expanded,\n"
            "  c.fxOutId, c.maxRows);\n"
            "const agg = out.groups.find((g) => g.type === '__aggregate');\n"
            "console.log(JSON.stringify({ ids: out.groups.map((g) => g.id),\n"
            "  promotedId: out.promotedId, expanded: out.expanded,\n"
            "  members: agg ? agg.members.map((m) => m.id) : [] }));\n")
        completed = subprocess.run([NODE, "-e", script], capture_output=True,
                                   text=True, encoding="utf-8", errors="replace",
                                   timeout=30, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout)

    @staticmethod
    def _ordered(count):
        return [{"id": f"g{i}", "type": "kimi", "instanceIds": [f"g{i}"],
                 "lastActivityAt": 1000 - i} for i in range(1, count + 1)]

    def test_clicked_member_replaces_last_main_and_displaced_row_is_first(self):
        out = self._dashboard({
            "ordered": self._ordered(9), "limit": 7, "promotedId": "g8",
            "expanded": False, "fxOutId": "g7", "maxRows": 4})
        self.assertEqual(out["ids"], ["g1", "g2", "g3", "g4", "g5", "g6", "g8", "__aggregate"])
        self.assertEqual(out["promotedId"], "g8")
        # 原最后一张主卡 g7 的最近调用时间高于 g9，回到聚合卡后排在首行
        self.assertEqual(out["members"], ["g7", "g9"])

    def test_second_click_cycles_previous_promoted_back_to_aggregate(self):
        out = self._dashboard({
            "ordered": self._ordered(9), "limit": 7, "promotedId": "g9",
            "expanded": False, "fxOutId": "g7", "maxRows": 4})
        self.assertEqual(out["ids"], ["g1", "g2", "g3", "g4", "g5", "g6", "g9", "__aggregate"])
        self.assertEqual(out["members"], ["g7", "g8"])

    def test_promoted_member_already_in_main_clears_selection(self):
        out = self._dashboard({
            "ordered": self._ordered(9), "limit": 7, "promotedId": "g3",
            "expanded": False, "fxOutId": None, "maxRows": 4})
        self.assertIsNone(out["promotedId"])
        self.assertEqual(out["ids"], [f"g{i}" for i in range(1, 8)] + ["__aggregate"])
        self.assertEqual(out["members"], ["g8", "g9"])

    def test_missing_promoted_member_or_too_few_groups_clears_selection(self):
        gone = self._dashboard({
            "ordered": self._ordered(9), "limit": 7, "promotedId": "gone",
            "expanded": False, "fxOutId": None, "maxRows": 4})
        self.assertIsNone(gone["promotedId"])
        self.assertEqual(gone["members"], ["g8", "g9"])
        few = self._dashboard({
            "ordered": self._ordered(8), "limit": 7, "promotedId": "g8",
            "expanded": False, "fxOutId": None, "maxRows": 4})
        self.assertIsNone(few["promotedId"])
        self.assertEqual(few["ids"], [f"g{i}" for i in range(1, 9)])
        self.assertEqual(few["members"], [])

    def test_ipad_limit_is_three_main_cards(self):
        out = self._dashboard({
            "ordered": self._ordered(5), "limit": 3, "promotedId": "g5",
            "expanded": False, "fxOutId": "g3", "maxRows": 6})
        self.assertEqual(out["ids"], ["g1", "g2", "g5", "__aggregate"])
        self.assertEqual(out["members"], ["g3", "g4"])

    def test_hidden_displaced_row_expands_aggregate(self):
        ordered = self._ordered(13)
        ordered[6]["lastActivityAt"] = 1   # g7 是最后一张主卡但活跃度最低
        out = self._dashboard({
            "ordered": ordered, "limit": 7, "promotedId": "g13",
            "expanded": False, "fxOutId": "g7", "maxRows": 4})
        self.assertTrue(out["expanded"])
        self.assertEqual(out["members"][-1], "g7")
