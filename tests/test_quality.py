"""质量闸门：资源版本、展示契约、缓存、脱敏写回、错误整形。"""
import io
import json
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import sources.volc as volc  # noqa: E402
from scripts import assets  # noqa: E402
from sources import Result, fmt_error, make_window, now_ms  # noqa: E402
from tm import config as cfgmod  # noqa: E402
from tm import quota  # noqa: E402
from tm.alerts import AlertEngine  # noqa: E402
from tm.scheduler import Monitor, display_view, health_of  # noqa: E402
from tm.web import apply_config_update  # noqa: E402




def _css_contexts(css):
    """展开 CSS 并记录每条规则所处的媒体上下文：[(context, selector, declarations)]。

    "同一选择器只允许一处定义"必须在同一上下文内判断——同一选择器出现在不同
    @media 断点里是合法的（分档），出现在同一断点里才是互相打架。
    """
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out = []

    def walk(src, ctx):
        i, buf = 0, ""
        while i < len(src):
            char = src[i]
            if char == "{":
                prelude = " ".join(buf.split())
                buf = ""
                depth, j = 1, i + 1
                while j < len(src) and depth:
                    if src[j] == "{":
                        depth += 1
                    elif src[j] == "}":
                        depth -= 1
                    j += 1
                body = src[i + 1:j - 1]
                if prelude.startswith("@"):
                    walk(body, ctx + [prelude])
                elif body.strip():
                    out.append((" ".join(ctx), prelude, body))
                i = j
            elif char == "}":
                i += 1
            else:
                buf += char
                i += 1

    walk(css, [])
    return out

class AssetVersionTests(unittest.TestCase):
    def test_index_version_matches_source_hash(self):
        self.assertEqual(assets.index_version(), assets.source_hash())

    def test_legacy_was_built_from_current_app(self):
        head = assets.LEGACY.read_text(encoding="utf-8")[:300]
        self.assertIn(f"appSha256={assets.app_hash()}", head)

    def test_frontend_version_parser_accepts_content_hash(self):
        source = (assets.WEB / "app.js").read_text(encoding="utf-8")
        self.assertIn(r"app(?:\.legacy)?|boot)\.js\?v=([0-9a-f]+)", source)
        self.assertNotIn(r"app(?:\.legacy)?|boot)\.js\?v=(\d+)", source)


def _css_rules(css):
    """展开 CSS（含 @media 内的规则）：返回 [(selector, declarations)]。"""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    rules, stack, buf = [], [], []
    for char in css:
        if char == "{":
            stack.append("".join(buf).strip())
            buf = []
        elif char == "}":
            if stack:
                selector, declarations = stack.pop(), "".join(buf).strip()
                if declarations:
                    rules.append((selector, declarations))
            buf = []
        else:
            buf.append(char)
    return rules


def _metrics_for(rules, selector_tail):
    """同一类元素在所有断点/主题下声明的字号等度量值。"""
    props = ("font-size", "line-height", "letter-spacing", "font-weight")
    found = {prop: set() for prop in props}
    for selector, declarations in rules:
        for part in selector.split(","):
            if not part.strip().endswith(selector_tail):
                continue
            for prop in props:
                match = re.search(rf"(?:^|;)\s*{prop}\s*:\s*([^;]+)", declarations)
                if match:
                    found[prop].add(match.group(1).strip())
    return found


class AmountTypographyContractTests(unittest.TestCase):
    """余额与速率是同一级金额：字号/字距/行高/单位必须永远共用一套口径。"""

    @classmethod
    def setUpClass(cls):
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.rules = _css_rules(cls.css)

    def test_amount_numbers_share_metrics_across_breakpoints_and_themes(self):
        self.assertEqual(_metrics_for(self.rules, ".wallet-amt"),
                         _metrics_for(self.rules, ".rate-amt"))

    def test_amount_labels_share_metrics(self):
        self.assertEqual(_metrics_for(self.rules, ".wallet-label"),
                         _metrics_for(self.rules, ".rate-label"))

    def test_currency_and_unit_suffixes_share_metrics(self):
        self.assertEqual(_metrics_for(self.rules, ".wallet-amt .cur"),
                         _metrics_for(self.rules, ".rate-amt .cur"))

    def test_wallet_labels_are_single_line_so_paired_amounts_share_baseline(self):
        self.assertIn(
            ".wallet-label { display: flex; align-items: center; gap: 6px; min-width: 0; }",
            self.css)
        self.assertIn(
            ".wallet-label .wl-text { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }",
            self.css)
        self.assertIn('<span class="wl-text">', self.app)

    def test_compact_wallet_keeps_content_height_against_first_child_rule(self):
        self.assertIn(
            ".dash-grid.compact .wallet-stack > .wallet:first-child { flex: none; }",
            self.css)


class RingLayoutContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")

    def test_reset_and_burn_share_the_third_ring_row(self):
        gauge = self.app[self.app.index("function gaugeParts("):self.app.index("function burnHtml(")]
        self.assertIn('class="rs-meta${reset ? " has-reset" : ""}', gauge)
        self.assertIn("${reset}${burn}", gauge)
        self.assertNotIn("${reset}\n        ${burn}", gauge)
        self.assertIn(".ring-side > .rs-meta { display: flex;", self.css)
        self.assertIn(".ring-side > * { flex: none; }", self.css)

    def test_ipad_body_uses_deterministic_safari_spacing(self):
        self.assertIn(".dash-grid .card-body { padding-top: 4px; gap: 0; }", self.css)
        self.assertIn(".dash-grid .card-body > * + * { margin-top: 6px; }", self.css)

    def test_kiosk_has_no_kimi_specific_layout_offsets(self):
        self.assertNotIn('html.kiosk .dash-grid .card[data-type="kimi"] .card-secondary', self.css)
        self.assertNotIn('html.kiosk .dash-grid .card[data-type="kimi"] .win-mini', self.css)
        self.assertNotIn('html.kiosk .dash-grid .card[data-type="kimi"] .info-line.hb-line', self.css)

    def test_compact_kiosk_ring_matches_three_row_side(self):
        self.assertIn(
            "html.kiosk .dash-grid.compact .gauge-zone { flex: none; height: 69px; min-height: 69px; max-height: 69px; }",
            self.css)
        self.assertIn(
            "html.kiosk .dash-grid.compact .gauge-zone .ring { width: 69px; height: 69px; }",
            self.css)
        self.assertIn(
            "html.kiosk .dash-grid.compact .ring-side { align-self: stretch; justify-content: center; }",
            self.css)

    def test_eink_does_not_erase_svg_progress(self):
        rules = [line for line in self.css.splitlines()
                 if 'data-theme="eink"' in line and ".ring-fill" in line]
        self.assertTrue(rules)
        self.assertFalse(any("stroke-dasharray" in line for line in rules), rules)

    def test_ring_text_keeps_raw_percentage_while_arc_is_clamped(self):
        gauge = self.app[self.app.index("function gaugeParts("):self.app.index("function burnHtml(")]
        self.assertIn("const rawPercent = hasPercent ? Number(w.percent) : 0;", gauge)
        self.assertIn("const p = clamp(rawPercent, 0, 100);", gauge)
        # 环内数字由 ringNumber() 统一格式化（最多两个阿拉伯数字，含小数位）
        self.assertIn("const ringFmt = ringNumber(rawPercent);", gauge)

    def test_ring_number_is_integer_only_like_kimi(self):
        # 与 Kimi/OpenCode 等卡一致：环内只显示整数，不保留小数位
        fmt = self.app[self.app.index("function ringNumber("):self.app.index("function roundPercentNull(")]
        self.assertIn("Math.min(100, Math.round(v))", fmt)
        self.assertIn("decimals: 0", fmt)
        self.assertNotIn("toFixed(1)", fmt)

    def test_ring_font_shrinks_when_100(self):
        # 100% 三字符会贴住圆环，必须比其它数值小一档
        gauge = self.app[self.app.index("function gaugeParts("):self.app.index("function burnHtml(")]
        self.assertIn('const numFont = ringFmt.text === "100" ? 26 : 28;', gauge)

    def test_remainder_shares_ring_decimals_so_pair_sums_to_100(self):
        gauge = self.app[self.app.index("function gaugeParts("):self.app.index("function burnHtml(")]
        # 环侧用与环内相同的小数位，且数值 = 100 − 环内值
        self.assertIn("const remainDecimals = ringFmt.decimals;", gauge)
        self.assertIn("100 - shownUsed", gauge)

    def test_confirmed_exhaustion_is_not_colored_green_by_estimated(self):
        # 2026-12-10 用户反馈：OpenCode Go Free 到 100% 环仍是绿色。
        # estimated=true 只对"低置信度估算"强制 ok；"今日已确认耗尽"
        # （currentDayExhausted，规则 98 锁 100%）是确凿事实，必须走 pctClass 变红。
        self.assertIn("function gaugeClass(w, p) {", self.app)
        self.assertIn("if (w.estimated && !w.currentDayExhausted) return \"ok\";", self.app)
        gauge = self.app[self.app.index("function gaugeParts("):self.app.index("function burnHtml(")]
        self.assertIn("const cls = gaugeClass(w, p || 0);", gauge)
        # mini 条与环共用同一判定，不许再出现 estimated 直通 ok 的旁路
        self.assertIn('wm-fill ${gaugeClass(w, p)}', self.app)
        self.assertNotIn('wm-fill ${w.estimated ? "ok"', self.app)


class EinkGraphContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")

    def test_safari_12_gradients_use_single_position_color_stops(self):
        self.assertNotIn("#000 0 5px", self.css)
        self.assertNotIn("#fff 5px 8px", self.css)
        self.assertNotIn("#fff 0 2px", self.css)
        self.assertNotIn("transparent 2px 5px", self.css)
        self.assertIn("#000 0, #000 5px, #fff 5px, #fff 8px", self.css)
        self.assertIn("#fff 0, #fff 2px, transparent 2px, transparent 5px", self.css)

    def test_ipad_cannot_reintroduce_blue_eink_tracks(self):
        self.assertIn(':root[data-theme="eink"] .dash-grid .card .wm-bar { background: #f1f1f1; }', self.css)
        self.assertIn(':root[data-theme="eink"] .dash-grid .card .ring-track { stroke: #c7c7c7; }', self.css)

    def test_empty_and_exhausted_bar_combinations_are_deterministic(self):
        eink = self.css[self.css.index("/* ---------- 墨水屏增强"):
                        self.css.index("/* ---------- 一屏仪表盘")]
        self.assertLess(eink.index(".oc-bar.today"), eink.index(".oc-bar.empty"))
        self.assertLess(eink.index(".oc-bar.peak"), eink.index(".oc-bar.exhausted"))
        self.assertIn(".oc-bar.exhausted { background-color: #444; background-image: none; }", eink)
        self.assertIn(".oc-bar.empty { background-color: #cfcfcf; background-image: none;", eink)

    def test_critical_health_dot_is_not_missing(self):
        self.assertIn(".dot.crit { background: var(--crit); }", self.css)
        self.assertIn(':root[data-theme="eink"] .dot.crit { background: #fff; border: 2px solid #000; }', self.css)

    def test_zero_history_cannot_emit_nan_height_and_tooltips_keep_both_facts(self):
        chart = self.app[self.app.index("function combinedHistoryHtml("):self.app.index("function hbLineHtml(")]
        self.assertIn("const peak = Math.max(1,", chart)
        self.assertIn('const notes = [isPeak ? "近期峰值" : "", d === exDay ? "上次耗尽当日" : ""]', chart)
        self.assertIn("const todayKey = extras.currentDay || keyOf(serverNow());", chart)


class NvidiaTabletLayoutContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")
        start = cls.app.index('if (reach.length && inst.type === "nvidia" && opts.tablet)')
        end = cls.app.index('} else if (reach.length && inst.type !== "opencode")', start)
        cls.tablet = cls.app[start:end]

    def test_all_models_share_one_fixed_table(self):
        self.assertIn('<table class="data-table reach-compact-table">', self.tablet)
        self.assertIn("<colgroup>", self.tablet)
        self.assertIn("<tbody>", self.tablet)
        self.assertNotIn('class="rc-item"', self.tablet)
        self.assertNotIn('class="rc-meta"><span', self.tablet)
        self.assertIn(".card table.data-table { width: 100%; table-layout: fixed;", self.css)

    def test_http_ttft_and_rate_have_stable_semantic_columns(self):
        self.assertIn('<td class="rhttp">', self.tablet)
        self.assertIn('<td class="rperf"', self.tablet)
        self.assertIn('<td class="rtps">', self.tablet)
        self.assertIn('<td colspan="4" class="rc-name"', self.tablet)

    def test_tablet_alignment_does_not_depend_on_flex_space_or_gap(self):
        self.assertNotIn("justify-content: space-between", self.tablet)
        self.assertNotIn(".reach-compact .rc-meta { display: flex", self.css)
        self.assertNotIn(".reach-compact .rc-meta > * + * { margin-left:", self.css)
        self.assertNotIn(".rc-meta > * + * { margin-left:", self.css)
        self.assertNotIn(".dash-grid .reach-compact { gap:", self.css)

    def test_compact_table_fonts_override_the_global_table_font(self):
        self.assertIn(
            ".dash-grid .card .reach-compact-table .rc-name { font-size: 14px; line-height: 1.35; }",
            self.css)
        self.assertIn(
            ".dash-grid .card .reach-compact-table .rc-meta td { font-size: 12.5px; line-height: 1.35; }",
            self.css)
        self.assertIn(
            ".dash-grid .card .reach-compact-table .rc-meta td { font-size: 11.5px; line-height: 1.35; }",
            self.css)


class DisplayViewTests(unittest.TestCase):
    def test_volc_api_prefers_quota(self):
        display = display_view(
            {"type": "volc_api"}, {"balances": []},
            {"quota": {"amount": 17937.99, "currency": "CNY"}})
        self.assertEqual(display["coreValue"], "¥17,937.99")
        self.assertFalse(display["hasProbe"])

    def test_nvidia_reachability_summary(self):
        display = display_view(
            {"type": "nvidia"}, {}, {"reachability": [
                {"reachable": True}, {"reachable": True}, {"reachable": False}]})
        self.assertEqual(display["coreValue"], "可达 2/3")
        self.assertTrue(display["hasProbe"])
        self.assertEqual(display["probeLabel"], "测速")

    def test_zcode_usage_ratio(self):
        """拆卡后 ZCode 免费额度卡沿用额度桶比例作核心值。"""
        display = display_view(
            {"type": "zcode_plan"}, {}, {"currentIssue": {"usageRatio": 0.326}})
        self.assertEqual(display["coreValue"], "已用 33%")

    def test_bigmodel_core_follows_first_window(self):
        """智谱 GLM 卡核心值取官方配额窗口（第一个=最先重置），不再读 ZCode 额度桶。"""
        display = display_view({"type": "bigmodel_plan"}, {"windows": [{"percent": 43.6}]}, {})
        self.assertEqual(display["coreValue"], "已用 44%")
        # 没有窗口时按账号状态给文案；未知状态/采集故障不能冒充「未开通」
        display = display_view({"type": "bigmodel_plan"}, {"windows": []}, {})
        self.assertEqual(display["coreValue"], "—")
        display = display_view(
            {"type": "bigmodel_plan"}, {"status": "unsubscribed", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未开通")
        display = display_view(
            {"type": "bigmodel_plan"}, {"status": "unconfigured", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未配置")
        display = display_view(
            {"type": "bigmodel_plan"}, {"status": "error", "windows": []}, {})
        self.assertEqual(display["coreValue"], "—")

    def test_kimi_and_volc_core_use_most_constrained_window(self):
        """多窗口来源的聚合核心值取最紧窗口，与 health_of 判定同源。"""
        display = display_view({"type": "kimi"}, {"windows": [
            {"percent": 0.0}, {"percent": 78.64}, {"percent": 38.4}]}, {})
        self.assertEqual(display["coreValue"], "已用 79%")
        display = display_view({"type": "volc"}, {"windows": [
            {"percent": 0.0}, {"percent": 0.0}, {"percent": 100.0}]}, {})
        self.assertEqual(display["coreValue"], "已用 100%")
        # 低置信度估算窗口（alertable=False）不参与汇总
        display = display_view({"type": "kimi"}, {"windows": [
            {"percent": 12.0}, {"percent": 90.0, "alertable": False}]}, {})
        self.assertEqual(display["coreValue"], "已用 12%")
        display = display_view(
            {"type": "kimi"}, {"status": "unsubscribed", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未订阅")

    def test_other_multi_window_sources_use_most_constrained_window(self):
        """同一原则适用于智谱/MiniMax/OpenCode Go：聚合卡不能只报最短周期窗口。"""
        for itype in ("bigmodel_plan", "minimax_code", "opencode_go"):
            display = display_view({"type": itype}, {"windows": [
                {"percent": 10.0}, {"percent": 88.0}]}, {})
            self.assertEqual(display["coreValue"], "已用 88%", itype)
        # opencode 的观测峰值是估算窗口（alertable=False），但它就是该卡唯一指标：
        # 不能因为不可告警就退化成「—」。
        display = display_view({"type": "opencode"}, {"windows": [
            {"percent": 134.0, "alertable": False}]}, {})
        self.assertEqual(display["coreValue"], "已用 134%")

    def test_zcode_plan_without_issue_is_not_labelled_unsubscribed(self):
        display = display_view({"type": "zcode_plan"}, {"status": "blocked"}, {})
        self.assertEqual(display["coreValue"], "—")

    def test_minimax_code_core_follows_window_or_status(self):
        display = display_view(
            {"type": "minimax_code"}, {"windows": [{"percent": 55.2}]}, {})
        self.assertEqual(display["coreValue"], "已用 55%")
        display = display_view({"type": "minimax_code"}, {"status": "error"}, {})
        self.assertEqual(display["coreValue"], "—")
        display = display_view({"type": "minimax_code"}, {"status": "unconfigured"}, {})
        self.assertEqual(display["coreValue"], "未配置")

    def test_aliyun_core_values(self):
        display = display_view(
            {"type": "aliyun_coding"}, {"windows": [{"percent": 12.4, "remaining": 900}]}, {})
        self.assertEqual(display["coreValue"], "已用 12%")
        display = display_view(
            {"type": "aliyun_coding"}, {"windows": [{"percent": None, "remaining": 54000}]}, {})
        self.assertEqual(display["coreValue"], "剩 54000")
        # 没有窗口时按状态给文案；未知状态/采集故障不能冒充「未开通」
        display = display_view({"type": "aliyun_coding"}, {"windows": []}, {})
        self.assertEqual(display["coreValue"], "—")
        display = display_view(
            {"type": "aliyun_coding"}, {"status": "unsubscribed", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未开通")
        display = display_view(
            {"type": "aliyun_coding"}, {"status": "unconfigured", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未配置")
        # 有套餐 Key 但额度还没从千问平台同步到：显示「待同步」而不是误判「未开通」
        display = display_view(
            {"type": "aliyun_coding"}, {"windows": []}, {"subscriptionUnknown": True})
        self.assertEqual(display["coreValue"], "待同步")

    def test_opencode_capabilities(self):
        display = display_view(
            {"type": "opencode"}, {"windows": [{"percent": 43.6}]}, {})
        self.assertEqual(display["coreValue"], "已用 44%")
        self.assertTrue(display["hasProbe"])
        self.assertTrue(display["trackActivity"])

    def test_opencode_go_capabilities(self):
        display = display_view(
            {"type": "opencode_go"}, {"windows": [{"percent": 43.6}]}, {})
        self.assertEqual(display["coreValue"], "已用 44%")
        self.assertFalse(display["hasProbe"])
        self.assertTrue(display["trackActivity"])
        # 账号状态为未订阅/未配置时才给对应文案；空状态不再硬编码「未订阅」
        display = display_view(
            {"type": "opencode_go"}, {"status": "unsubscribed", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未订阅")
        display = display_view(
            {"type": "opencode_go"}, {"status": "unconfigured", "windows": []}, {})
        self.assertEqual(display["coreValue"], "未配置")
        display = display_view({"type": "opencode_go"}, {}, {})
        self.assertEqual(display["coreValue"], "—")

    def test_idle_account_state_ignores_stale_heartbeat_rows(self):
        """账号状态不是采集：切换前的失败心跳不能继续冒充「24h 0%」。"""
        store = mock.Mock()
        store.query.return_value = []
        monitor = Monitor({"instances": [], "alerts": {}}, store=store)
        heartbeat = {"success24h": 0.0, "avgLatencyMs": 158}
        idle = monitor._state_view(
            "x", {"type": "bigmodel_plan", "options": {}},
            {"status": "unsubscribed", "windows": []}, None, {}, {}, heartbeat)
        self.assertNotIn("heartbeat", idle["extras"])
        live = monitor._state_view(
            "x", {"type": "bigmodel_plan", "options": {}},
            {"status": "ok", "windows": []}, None, {}, {}, heartbeat)
        self.assertEqual(live["extras"]["heartbeat"]["success24h"], 0.0)


class MissingCredentialStatusTests(unittest.TestCase):
    """缺凭据 = 「未配置」（用户可修），不能冒充接口故障反复报红/退避。"""

    def test_deepseek_missing_key_is_unconfigured(self):
        from sources import deepseek
        with mock.patch.object(deepseek, "activity_for", return_value={}):
            result = deepseek.DeepseekAdapter().fetch({"credentials": {}})
        self.assertEqual(result.status, "unconfigured")

    def test_volc_missing_credentials_are_unconfigured(self):
        from sources import volc as volc_mod
        self.assertEqual(volc_mod.VolcAdapter().fetch({"credentials": {}}).status,
                         "unconfigured")
        self.assertEqual(volc_mod.VolcApiAdapter().fetch({"credentials": {}}).status,
                         "unconfigured")

    def test_nvidia_missing_key_or_models_is_unconfigured(self):
        from sources.nvidia import NvidiaAdapter
        adapter = NvidiaAdapter()
        self.assertEqual(
            adapter.fetch({"credentials": {}, "options": {"models": "a/b"}}).status,
            "unconfigured")
        self.assertEqual(
            adapter.fetch({"credentials": {"api_key": "k"}, "options": {"models": ""}}).status,
            "unconfigured")

    def test_kimi_missing_credentials_with_cli_off_is_unconfigured(self):
        from sources.kimi import KimiAdapter
        result = KimiAdapter().fetch({
            "credentials": {},
            "options": {"use_cli_usage": "off"},
        })
        self.assertEqual(result.status, "unconfigured")

    def test_opencode_missing_database_is_unconfigured(self):
        from sources.opencode_local import OpencodeLocalAdapter
        result = OpencodeLocalAdapter().fetch({
            "credentials": {},
            "options": {"db_path": os.path.join(tempfile.gettempdir(), "tm-no-such.db"),
                        "opencode_db": os.path.join(tempfile.gettempdir(), "tm-no-such-opencode.db")},
        })
        self.assertEqual(result.status, "unconfigured")


class FormattingTests(unittest.TestCase):
    def test_http_error_includes_status_and_body(self):
        exc = urllib.error.HTTPError(
            "http://example", 429, "Too Many Requests", {},
            io.BytesIO(b'{"error":"limit"}'))
        text = fmt_error(exc)
        self.assertIn("HTTP 429", text)
        self.assertIn("limit", text)

    def test_generic_error_is_wrapped(self):
        self.assertEqual(fmt_error(RuntimeError("boom")), "请求失败: boom")


class QuotaAtomicTests(unittest.TestCase):
    def test_save_load_and_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "quota.json")
            with mock.patch.object(quota, "QUOTA_PATH", path):
                quota.save_quota({"amount": 1.5, "currency": "CNY"})
                self.assertEqual(quota.load_quota()["amount"], 1.5)
                self.assertFalse(os.path.exists(path + ".tmp"))
                with open(path, encoding="utf-8") as fh:
                    self.assertEqual(json.load(fh)["currency"], "CNY")

    def test_corrupt_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "quota.json")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with mock.patch.object(quota, "QUOTA_PATH", path):
                self.assertIsNone(quota.load_quota())


class MaskedConfigTests(unittest.TestCase):
    def test_mask_detection(self):
        self.assertTrue(cfgmod.is_masked_secret(cfgmod.MASK))
        self.assertTrue(cfgmod.is_masked_secret("****"))
        self.assertTrue(cfgmod.is_masked_secret("abcd****wxyz"))
        self.assertFalse(cfgmod.is_masked_secret("real-secret-value"))

    def test_masked_import_preserves_existing_values(self):
        cfg = {
            "theme": "dark", "ordering": "activity", "manual_order": [],
            "alerts": {"enabled": True, "bark_url": "real-bark", "webhook_url": ""},
            "instances": [{
                "id": "kimi-1", "type": "kimi", "name": "Kimi", "group": "plan",
                "enabled": True, "interval": 120,
                "credentials": {"api_key": "real-key", "web_token": ""},
                "options": {},
            }],
        }
        patch = {
            "instances": [{"id": "kimi-1", "type": "kimi",
                           "credentials": {"api_key": "abcd****wxyz"}}],
            "alerts": {"bark_url": "http****wxyz"},
        }
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cfgmod, "CONFIG_PATH", os.path.join(tmp, "config.json")):
                apply_config_update(None, cfg, patch)
        self.assertEqual(cfg["instances"][0]["credentials"]["api_key"], "real-key")
        self.assertEqual(cfg["alerts"]["bark_url"], "real-bark")


class VolcCacheTests(unittest.TestCase):
    def test_cached_value_expires_and_none_is_not_cached(self):
        clock = {"now": 1000}
        calls = []

        def producer():
            calls.append(1)
            return len(calls)

        with mock.patch.object(volc, "now_ms", side_effect=lambda: clock["now"]):
            self.assertEqual(volc._cached("k", 1000, producer), 1)
            clock["now"] = 1500
            self.assertEqual(volc._cached("k", 1000, producer), 1)
            clock["now"] = 2500
            self.assertEqual(volc._cached("k", 1000, producer), 2)
            self.assertIsNone(volc._cached("none", 1000, lambda: None))
            self.assertIsNone(volc._cached("none", 1000, lambda: None))

    def test_wire_stats_merges_and_invalidates_by_mtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = root / "session"
            session.mkdir()
            wire = session / "wire.jsonl"
            first = now_ms() - 120_000
            # 带一条工具事件 = 真实使用会话，不会被冒烟判定（无工具 + output<=64）排除
            wire.write_text(
                json.dumps({"time": first, "type": "task.started", "agentId": "main"}) + "\n" +
                json.dumps({"time": first, "type": "usage.record", "provider": "cc-switch-volc-api/x",
                            "usage": {"inputOther": 10, "output": 5}}) + "\n" +
                json.dumps({"time": first, "type": "usage.record", "provider": "other",
                            "usage": {"inputOther": 999}}) + "\n",
                encoding="utf-8")
            with mock.patch.object(volc, "KIMI_SESSIONS_DIR", root), \
                    mock.patch.object(volc, "_WIRE_FILE_CACHE", {}):
                stats = volc._kimi_wire_stats()
                self.assertEqual(stats["latest"], first)
                self.assertEqual(stats["tokens24"], 15)
                self.assertEqual(stats["tokens7"], 15)
                second = now_ms() - 60_000
                with wire.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps({
                        "time": second, "type": "usage.record", "provider": "cc-switch-volc-api/x",
                        "usage": {"inputOther": 7}}) + "\n")
                stats = volc._kimi_wire_stats()
                self.assertEqual(stats["latest"], second)
                self.assertEqual(stats["tokens24"], 22)

    def test_wire_stats_excludes_smoke_only_sessions(self):
        """只跑过连通性自检的会话：不产出活跃度，但 latestAny 保留诊断线索。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = root / "session"
            session.mkdir()
            stamp = now_ms() - 60_000
            (session / "wire.jsonl").write_text(
                json.dumps({"time": stamp, "type": "usage.record",
                            "model": "cc-switch-volc-api/kimi-k3-1-pro-261024",
                            "usage": {"inputOther": 15091, "output": 57}}) + "\n",
                encoding="utf-8")
            with mock.patch.object(volc, "KIMI_SESSIONS_DIR", root), \
                    mock.patch.object(volc, "_WIRE_FILE_CACHE", {}):
                stats = volc._kimi_wire_stats()
        self.assertTrue(stats["smokeOnly"])
        self.assertIsNone(stats["latest"])
        self.assertEqual(stats["latestAny"], stamp)
        self.assertEqual(stats["hours"], 0)

    def test_wire_stats_keeps_short_reply_when_tools_present(self):
        """真实会话最后一句只有十几个 token，仍必须计入活跃（别误杀）。"""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = root / "session"
            session.mkdir()
            stamp = now_ms() - 60_000
            (session / "wire.jsonl").write_text(
                json.dumps({"time": stamp - 5000, "type": "task.started"}) + "\n" +
                json.dumps({"time": stamp, "type": "usage.record",
                            "model": "cc-switch-volc-api/x",
                            "usage": {"inputOther": 900, "output": 12}}) + "\n",
                encoding="utf-8")
            with mock.patch.object(volc, "KIMI_SESSIONS_DIR", root), \
                    mock.patch.object(volc, "_WIRE_FILE_CACHE", {}):
                stats = volc._kimi_wire_stats()
        self.assertFalse(stats.get("smokeOnly"))
        self.assertEqual(stats["latest"], stamp)


class StaleHealthTests(unittest.TestCase):
    def test_snapshot_stale_is_warn_but_not_error(self):
        entry = {"configured": True, "state": {
            "ok": True, "status": "ok", "windows": [], "extras": {"snapshotStale": True}}}
        health = health_of(entry)
        self.assertEqual(health["level"], "warn")
        self.assertEqual(health["label"], "快照陈旧")


class SchedulerTests(unittest.TestCase):
    def test_next_due_is_in_future_and_within_interval(self):
        monitor = Monitor({"instances": [], "alerts": {}}, store=mock.Mock())
        before = now_ms()
        due = monitor._next_due("some-instance", 300)
        self.assertGreater(due, before)
        # 稳定相位最多再加 60s，因此上限是 interval + 60s
        self.assertLessEqual(due - before, 365_000)


class ResultContractTests(unittest.TestCase):
    def test_result_and_window_shape(self):
        result = Result(ok=True, status="ok", windows=[{"key": "k"}], extras={"a": 1})
        payload = result.to_dict()
        for key in ("ok", "status", "windows", "balances", "extras", "fetchedAt", "quality"):
            self.assertIn(key, payload)
        window = make_window("k", "label", used=25, limit=100, unit="AFP", reset_at=0)
        self.assertEqual(window["percent"], 25.0)
        self.assertEqual(window["remaining"], 75.0)
        self.assertIsNone(window["resetAt"])


class TopbarSummaryContractTests(unittest.TestCase):
    """顶栏只放状态类摘要：不再显示"最高窗口"与"今日消耗"（所有分辨率一致）。

    2026-12-01 用户指令：项目页面顶部标题栏去掉这两个框。
    两个数在各自卡片里都有（窗口百分比在环与 bar 上，消耗在钱包块下方），
    顶栏再挂一份只是重复信息，还白占一行横向空间。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")

    @classmethod
    def _summary_body(cls):
        start = cls.app.index("function renderSummary(")
        return cls.app[start:cls.app.index("\n}", start)]

    @classmethod
    def _chip_lines(cls):
        # 只看真正 push 进顶栏的行：函数里的说明注释会提到被移除的词名，
        # 那是文档，不是界面内容，不能拿来判定。
        body = cls._summary_body()
        return "\n".join(line for line in body.splitlines() if "chips.push" in line)

    def test_topbar_drops_max_window_and_today_spend_chips(self):
        chips = self._chip_lines()
        self.assertNotIn("最高窗口", chips)
        self.assertNotIn("今日消耗", chips)

    def test_removed_chips_leave_no_dead_computation(self):
        body = self._summary_body()
        for name in ("maxPct", "maxName", "todaySpend"):
            self.assertNotIn(name, body)

    def test_status_chips_are_kept(self):
        body = self._summary_body()
        for label in ("近期活跃", "接近上限", "异常"):
            self.assertIn(label, body)

    def test_card_level_spend_line_is_untouched(self):
        # 卡片钱包块下方的"今日消耗"保留，只删顶栏那一份
        self.assertIn("wallet-spend", self.app)
        self.assertIn("今日消耗", self.app)


class PollFreshnessContractTests(unittest.TestCase):
    """页面数据要"活着"：墨水屏样式与后台冻结都不能让面板停在旧快照上。

    历史问题：墨水屏样式下 stopPolling() 停掉了 60s 轮询，只剩 10 分钟一次的
    整页重载；iOS Safari 冻结后台标签页定时器后回到前台也不补拉。
    两者叠加，iPad 上表现为"MiniMax 卡片长期不刷新"、与桌面数字对不上。
    """

    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")

    def test_eink_theme_does_not_stop_polling(self):
        self.assertNotIn('if (next === "eink") stopPolling();', self.app)
        self.assertNotIn("if (!isEink) startPolling();", self.app)

    def test_theme_switch_keeps_polling_running(self):
        start = self.app.index("function bindThemeSwitch(")
        switch = self.app[start:self.app.index("function startEinkReload(", start)]
        self.assertIn("startPolling();", switch)
        self.assertIn("pollOnce();", switch)

    def test_page_always_starts_polling(self):
        start = self.app.index("async function init()")
        init = self.app[start:self.app.index("setInterval(advanceAlert", start)]
        self.assertIn("startPolling();", init)

    def test_returning_to_foreground_polls_immediately(self):
        self.assertIn("function resumeRefresh()", self.app)
        self.assertIn('document.addEventListener("visibilitychange"', self.app)
        self.assertIn("window.addEventListener(\"pageshow\", resumeRefresh);", self.app)
        self.assertIn("window.addEventListener(\"focus\", resumeRefresh);", self.app)
        body = self.app[self.app.index("function resumeRefresh()"):][:400]
        self.assertIn("pollOnce()", body)


class StatusCacheGenerationTests(unittest.TestCase):
    """/api/status 缓存的代次机制：构建期间发生失效时，旧结果不能写回。

    没有代次时，build_status() 在锁外构建数据；若构建期间轮询写入触发
    _invalidate_status()，随后旧构建结果照常写回缓存，这次失效就被吞掉，
    接口会多返回一段（最长 20s）旧数据。
    """

    def _monitor(self):
        monitor = Monitor({"instances": [], "alerts": {}}, store=mock.Mock())
        monitor.alerts = mock.Mock()
        monitor.alerts.active_alert_list.return_value = []
        monitor.alerts.event_tail.return_value = []
        monitor.store.query.return_value = []
        return monitor

    def test_invalidate_during_build_is_not_swallowed(self):
        monitor = self._monitor()

        def invalidate_then_return():
            monitor._invalidate_status()   # 模拟构建途中轮询写入
            return []

        monitor.alerts.active_alert_list.side_effect = invalidate_then_return
        monitor.build_status()
        self.assertIsNone(monitor._status_cache["data"],
                          "构建期间发生失效时，旧构建结果不应写回缓存")

    def test_cache_is_filled_again_on_next_build(self):
        monitor = self._monitor()
        monitor.build_status()
        self.assertIsNotNone(monitor._status_cache["data"])
        monitor._invalidate_status()
        self.assertIsNone(monitor._status_cache["data"])


class DeadCodeContractTests(unittest.TestCase):
    """死代码清理的回归护栏：下面的东西一旦被重新引入，说明清理被回退了。"""

    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")

    def test_no_dead_js_helpers(self):
        # stopPolling：墨水屏改成照常轮询后已无调用方
        self.assertNotIn("function stopPolling", self.app)
        self.assertNotIn("stopPolling(", self.app)
        # renderServerTime：服务器时间早已不在页面展示，函数体是空的
        self.assertNotIn("renderServerTime", self.app)

    def test_no_dead_css_rules(self):
        # .server-time：页面早已没有服务器时间元素；.ring-sub：圆环里不再有"剩"字后缀
        self.assertNotIn(".server-time", self.css)
        self.assertNotIn(".ring-sub", self.css)

    def test_heartbeat_summary_has_no_unused_recent_payload(self):
        store = mock.Mock()
        store.query.return_value = []
        monitor = Monitor({"instances": [], "alerts": {}}, store=store)
        summary = monitor._heartbeat_summary("x")
        self.assertNotIn("recent", summary)
        self.assertIn("success24h", summary)
        self.assertIn("avgLatencyMs", summary)


class AlertSemanticsTests(unittest.TestCase):
    """告警判定语义：阈值边界、关闭开关、落盘次数、去重表。"""

    def _engine(self, alerts):
        tmp = tempfile.mkdtemp()
        engine = AlertEngine({"alerts": alerts},
                              state_path=os.path.join(tmp, "alert_state.json"))
        self.addCleanup(engine.stop)
        return engine

    def test_zero_balance_threshold_means_disabled_not_crit(self):
        # 旧实现是 float(cfg.get("balance_below", 10) or 1e18)：填 0 会被当成"未设置"，
        # 于是所有余额一律判 crit。0 的语义应是"关闭余额告警"。
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 0})
        engine.evaluate({"id": "x", "name": "X", "type": "deepseek"},
                        {"ok": True, "status": "ok", "windows": [],
                         "balances": [{"label": "余额", "amount": 0.01, "currency": "CNY"}],
                         "extras": {}})
        self.assertEqual(engine.active, [])

    def test_balance_below_threshold_warns(self):
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 10})
        engine.evaluate({"id": "x", "name": "X", "type": "deepseek"},
                        {"ok": True, "status": "ok", "windows": [],
                         "balances": [{"label": "余额", "amount": 5.0, "currency": "CNY"}],
                         "extras": {}})
        self.assertEqual([a["level"] for a in engine.active], ["warn"])

    def test_exhausted_package_window_does_not_alert(self):
        # SCNet：多个并行套餐里已耗尽的包不再按 100% 告警（口径同卡片百分比）
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 10})
        engine.evaluate({"id": "x", "name": "X", "type": "scnet_token_plan"},
                        {"ok": True, "status": "ok", "windows": [
                            {"key": "scnet_tp_credits", "label": "套餐额度",
                             "percent": 100.0, "packageExhausted": True},
                            {"key": "scnet_tp_credits", "label": "套餐额度",
                             "percent": 10.0}],
                         "balances": [], "extras": {}})
        self.assertEqual(engine.active, [])

    def test_disabled_alerts_do_not_emit_clear_events(self):
        # 关闭告警后不该再产出"已恢复"事件（此前 _prune 跑在 enabled 判断之前）。
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 10})
        engine.evaluate({"id": "x", "name": "X", "type": "kimi"},
                        {"ok": True, "status": "ok",
                         "windows": [{"key": "five_hour", "label": "5小时", "percent": 90.0}],
                         "balances": [], "extras": {}})
        self.assertTrue(engine.active)
        engine.cfg["alerts"]["enabled"] = False
        engine.evaluate({"id": "x", "name": "X", "type": "kimi"},
                        {"ok": True, "status": "ok", "windows": [], "balances": [],
                         "extras": {}})
        self.assertEqual([e for e in engine.events if e["event"] == "clear"], [])

    def test_edge_only_persists_when_state_changes(self):
        # 告警每轮对所有窗口/余额各判一次，无条件写盘会把 alert_state.json 写爆 IO。
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 10})
        with mock.patch.object(engine, "_save") as save:
            engine._edge("x", "X", "window:five_hour", "warn", "命中")
            self.assertEqual(save.call_count, 1)
            engine._edge("x", "X", "window:five_hour", "warn", "命中")
            self.assertEqual(save.call_count, 1)

    def test_forget_clears_dedup_entries(self):
        # 实例删掉又用同一 id 重建时，旧的 24h 去重记录会把新告警静默压掉。
        engine = self._engine({"enabled": True, "warn_pct": 80, "crit_pct": 95,
                               "balance_below": 10})
        engine.notified["x:window:five_hour:warn"] = now_ms()
        engine.forget("x")
        self.assertNotIn("x:window:five_hour:warn", engine.notified)


class SchedulerSafetyTests(unittest.TestCase):
    """调度器：状态构建 single-flight、缓存失效漏点、内存缓存不被撑大。"""

    def _monitor(self, cfg=None):
        monitor = Monitor(cfg or {"instances": [], "alerts": {}}, store=mock.Mock())
        monitor.alerts = mock.Mock()
        monitor.alerts.active_alert_list.return_value = []
        monitor.alerts.event_tail.return_value = []
        monitor.store.query.return_value = []
        return monitor

    def test_status_build_is_single_flight(self):
        # 多个客户端同时打 /api/status 时只应构建一次（否则重复查询 + 后写覆盖先写）。
        monitor = self._monitor()
        calls = []
        original = monitor._build_status

        def slow():
            calls.append(1)
            time.sleep(0.15)
            return original()

        monitor._build_status = slow
        results = []
        threads = [threading.Thread(target=lambda: results.append(monitor.build_status()))
                   for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(results), 4)

    def test_unconfigured_poll_invalidates_status_cache(self):
        # 未配置分支直接改写 states 却不失效缓存：卡片会继续显示旧数据（最长 20s）。
        cfg = {"instances": [{"id": "x", "type": "kimi", "name": "X", "group": "plan",
                              "enabled": True, "interval": 300,
                              "credentials": {}, "options": {}}],
               "alerts": {}}
        monitor = self._monitor(cfg)
        monitor.states["x"] = {"ok": True, "status": "ok"}
        monitor._status_cache = {"at": now_ms(), "data": {"instances": []}}
        monitor._perf_running = True   # 别让测试真的起测速线程（那是真实推理）
        monitor._poll_due()
        self.assertIsNone(monitor._status_cache["data"])

    def test_history_query_does_not_bloat_snapshot_cache(self):
        # /api/history?hours=168 会拉 7 天数据，不能把 3 小时的燃速缓存撑成两千行。
        monitor = self._monitor()
        now = now_ms()
        monitor.store.query.return_value = [
            {"ts": now - i * 3600_000, "payload": json.dumps({"windows": []})}
            for i in range(200)]
        monitor._window_series("x", hours=168)
        cached = monitor._snapshot_cache["x"]
        self.assertTrue(cached)
        self.assertTrue(all(row[0] >= now - monitor.SNAPSHOT_WINDOW_MS for row in cached))

    def test_disabled_instance_alerts_are_cleared(self):
        # 停用实例不再被轮询，告警永远等不到"恢复"→ 面板上留幽灵告警。
        monitor = self._monitor()
        monitor.sync_instances([{"id": "x", "type": "kimi", "name": "X", "group": "plan",
                                 "enabled": False, "interval": 300,
                                 "credentials": {}, "options": {}}])
        monitor.alerts.forget.assert_called_with("x")


class Safari12CompatibilityTests(unittest.TestCase):
    """iPad mini 2 = Safari 12：不支持的语法/特性必须自带回退或被替换掉。"""

    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.legacy = (assets.WEB / "app.legacy.js").read_text(encoding="utf-8")
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")

    def test_no_object_from_entries_anywhere(self):
        # Safari 12.0 没有 Object.fromEntries，esbuild 只转译语法、不注入内置 API，
        # iOS 12.0 上点"新增来源"会直接抛 TypeError。
        self.assertNotIn("Object.fromEntries(", self.app)
        self.assertNotIn("Object.fromEntries", self.legacy)

    def test_map_entries_replacement_exists(self):
        self.assertIn("function mapEntries(", self.app)

    def test_fixed_overlays_declare_inset_fallback(self):
        # inset 在 Safari 12 不支持：整条声明会被丢弃，遮罩不铺满视口。
        overlays = [(sel, decls) for _ctx, sel, decls in _css_contexts(self.css)
                    if "inset" in decls and "position: fixed" in decls]
        self.assertTrue(overlays)
        for sel, decls in overlays:
            for prop in ("top: 0", "right: 0", "bottom: 0", "left: 0"):
                self.assertIn(prop, decls, f"{sel} 缺少 {prop} 前置回退")

    def test_dead_front_end_symbols_stay_gone(self):
        for token in ("S.failCount", "const remainPercent", "function stopPolling",
                      "renderServerTime"):
            self.assertNotIn(token, self.app)

    def test_dead_css_classes_stay_gone(self):
        for token in (".modal", ".modal-head", ".reach-summary", ".oc-plot",
                      ".status-text", ".rs-used b"):
            self.assertNotIn(token, self.css)

    def test_no_conflicting_duplicate_declarations(self):
        # 同一断点内同一选择器的同一属性不允许出现两个不同取值（后者静默覆盖前者）。
        seen = {}
        for ctx, selector, decls in _css_contexts(self.css):
            props = {}
            for prop, value in re.findall(r"([-\w]+)\s*:\s*([^;]+)", decls):
                props[prop] = value.strip()
            for part in selector.split(","):
                sel = " ".join(part.split())
                for prop, value in props.items():
                    key = (ctx, sel, prop)
                    if key in seen:
                        self.assertEqual(
                            seen[key], value,
                            f"{ctx or 'base'} 下 {sel} 的 {prop} 被重复定义且取值不同")
                    seen[key] = value

class AggregateSwapContractTests(unittest.TestCase):
    """聚合卡点来源名称 ↔ 最后一张主卡交换（2026-12-26）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = (assets.WEB / "app.js").read_text(encoding="utf-8")
        cls.css = (assets.WEB / "style.css").read_text(encoding="utf-8")

    def test_aggregate_names_are_clickable_buttons(self):
        self.assertIn('<button class="agg-name" type="button" data-agg-pick=', self.app)
        self.assertIn('class="agg-row" data-agg-member=', self.app)
        self.assertIn("promoteAggregateSource(el.dataset.aggPick)", self.app)
        self.assertIn("点名称换入主卡", self.app)

    def test_swap_selection_survives_polling_and_storage_failure(self):
        self.assertIn("aggPromotedId: readAggPromotedId()", self.app)
        self.assertIn("sessionStorage.setItem(AGG_PROMOTED_KEY", self.app)
        self.assertIn("try {", self.app[self.app.index("function readAggPromotedId("):])
        self.assertIn("promoted: S.aggPromotedId", self.app)

    def test_button_reset_keeps_row_metrics_and_click_affordance(self):
        block = self.css[self.css.index(".agg-name {"):]
        block = block[:block.index("}")]
        for decl in ("background: none", "border: 0", "padding: 0", "margin: 0",
                     "font-family: inherit", "font-size: inherit", "cursor: pointer"):
            self.assertIn(decl, block)
        self.assertIn(".agg-name:hover { color: var(--accent); text-decoration: underline; }", self.css)

    def test_swap_animation_is_transform_only_and_disabled_for_reduced_motion(self):
        self.assertIn("@keyframes cardSwapIn", self.css)
        self.assertIn("@keyframes aggRowSwapIn", self.css)
        self.assertIn("@keyframes aggCardPulse", self.css)
        self.assertIn(".card.swap-in { animation: cardSwapIn", self.css)
        self.assertIn(".card.aggregate.swap-pulse { animation: aggCardPulse", self.css)
        self.assertIn(".agg-row.swap-out { animation: aggRowSwapIn", self.css)
        self.assertIn(
            "@media (prefers-reduced-motion: reduce) {\n"
            "  .card.swap-in, .card.aggregate.swap-pulse, .agg-row.swap-out { animation: none; }\n}",
            self.css)

    def test_swap_fx_cleaned_after_animation(self):
        self.assertIn("function applyAggSwapFx(root)", self.app)
        self.assertIn("S.aggSwapFx = null;", self.app)
        self.assertIn('classList.remove("swap-in", "swap-pulse", "swap-out")', self.app)

    def test_ipad_win_row_pins_em_base_against_eink_body_font(self):
        # .wm-amount 用 0.92em 继承 .win-row 字号：eink body 15px 会让它从
        # 12.88px 涨到 13.8px，iPad 748 下 bigmodel_plan 换入主卡时 secondary 溢出 2px
        self.assertIn(".dash-grid .win-row { font-size: 14px; }", self.css)

    def test_glm_peak_strip_is_bottom_on_every_layout(self):
        # 智谱 GLM 忙/闲时条在桌面与 iPad 都渲染在 card-secondary 之后（卡片底部），
        # 不得再按 options.tablet 放到卡片顶部，否则 iPad 上圆环区会被挤低。
        self.assertNotIn("peakTop", self.app)
        self.assertNotIn("peakBottom", self.app)
        card = self.app[self.app.index("function cardHtml("):self.app.index("/* 环形仪表（主窗口）")]
        self.assertIn(
            'body = `<div class="card-body">${parts.zone}<div class="card-secondary">'
            '${parts.minis}${walletHtml(st)}${providerDetailsHtml(st, inst, '
            '{ tablet: options.tablet || options.shortDesktop })}</div>${peak}</div>`;',
            card)
        self.assertNotIn("options.tablet ? peak", card)


if __name__ == "__main__":
    unittest.main()
