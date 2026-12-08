"""规则文件与计算引擎的测试（不联网，全部用自造数据）。

运行：python3 -m unittest discover -s skills/stock-hunter/tests
"""

import copy
import json
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import engine, rules as rules_mod  # noqa: E402

RULES = rules_mod.load_rules()


def make_bars(closes, volume=1_000_000.0, start_day=0):
    """按收盘价序列造日线；开高低都取收盘价附近，日期按顺序递增。"""
    bars = []
    for i, c in enumerate(closes):
        day = start_day + i
        bars.append(
            {
                "date": _date(day),
                "open": c,
                "high": c * 1.01,
                "low": c * 0.99,
                "close": c,
                "volume": volume,
            }
        )
    return bars


def _date(day_index):
    # 用序号生成可排序的日期字符串，不追求真实日历
    year = 2015 + day_index // 360
    month = 1 + (day_index % 360) // 30
    dom = 1 + day_index % 30
    return "{:04d}-{:02d}-{:02d}".format(year, month, dom)


class RulesFileTest(unittest.TestCase):
    def test_loads_and_has_core_sections(self):
        for key in ("quality", "patterns", "trend", "relative", "market_selloff",
                    "triage", "vix", "sector_etfs", "track", "data"):
            self.assertIn(key, RULES)

    def test_eleven_sector_etfs(self):
        self.assertEqual(len(RULES["sector_etfs"]), 11)

    def test_pullback_pattern_removed(self):
        self.assertEqual(sorted(RULES["patterns"].keys()), ["sharp_drop", "v2"])

    def test_missing_section_is_rejected(self):
        broken = copy.deepcopy(RULES)
        del broken["quality"]
        with self.assertRaises(rules_mod.RulesError):
            rules_mod.validate_rules(broken)

    def test_explanation_is_chinese_and_quotes_numbers(self):
        text = rules_mod.explain_rules(RULES)
        for needle in ("标普 500", "急跌型", "v2 型", "5%", "8%", "1.5", "10%", "25", "40",
                       "200", "突然跌", "长期走弱", "被拖累", "自己跌", "混合", "（次日）开盘"):
            self.assertIn(needle, text)
        self.assertNotIn("回调型", text)
        self.assertIn("急跌型看触发的那 1 天或 3 天", text)
        self.assertIn("不含 30", text)


class ReviewFixesRulesTest(unittest.TestCase):
    """独立复查（2026-12-07）提出的规则文件和讲解问题。"""

    def test_track_and_backtest_sections_both_explain_20d_dedupe(self):
        text = rules_mod.explain_rules(RULES)
        track = [l for l in text.splitlines() if l.startswith("【战绩】")][0]
        bt = [l for l in text.splitlines() if l.startswith("【历史验证】")][0]
        self.assertIn("不重复计入", track)
        self.assertIn("不重复计入", bt)
        self.assertIn("买入当天算第 1 天", track)
        self.assertIn("下一个交易日", track)

    def test_explanation_covers_all_rules_in_plan_section_three(self):
        text = rules_mod.explain_rules(RULES)
        for needle in ("分析师", "财报", "单只体检", "不在猎手范围", "只用规则、不改规则", "查不到",
                       "名单变动", "两种形态同时命中"):
            self.assertIn(needle, text)

    def test_regime_labels_follow_thresholds(self):
        text = rules_mod.explain_rules(RULES)
        self.assertIn("10%", [l for l in text.splitlines() if l.startswith("【历史验证】")][0])
        self.assertNotIn("regime_labels_zh", json.dumps(RULES))

    def test_no_dead_settings(self):
        """规则文件里不能有程序根本不读的设置（改了不生效会误导人）。"""
        self.assertNotIn("entry", RULES["track"])
        self.assertNotIn("refresh", RULES["universe"])
        self.assertNotIn("universe_refresh", RULES["data"])
        self.assertNotIn("lookback_days", RULES["trend"])

    def test_validation_catches_inconsistent_settings(self):
        for mutate in (lambda r: r.pop("backtest"),
                       lambda r: r["track"].__setitem__("primary_horizon_days", 30),
                       lambda r: r["vix"].__setitem__("tense_at_or_above", 40.0)):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)


class ZeroPriceGuardTest(unittest.TestCase):
    def test_zero_low_in_window_does_not_crash(self):
        bars = make_bars([100.0] * 80)
        bars[10]["low"] = 0.0
        m = engine.measure("Z", bars, RULES)
        self.assertEqual(m["status"], "ok")


class IndicatorTest(unittest.TestCase):
    def test_pct_change(self):
        self.assertAlmostEqual(engine.pct_change([100, 90], 1), -10.0)
        self.assertAlmostEqual(engine.pct_change([100, 50, 80, 90], 3), -10.0)

    def test_sma(self):
        self.assertAlmostEqual(engine.sma([1, 2, 3, 4], 2), 3.5)
        self.assertIsNone(engine.sma([1, 2], 3))

    def test_rsi_extremes(self):
        self.assertEqual(engine.rsi_wilder(list(range(1, 30)), 14), 100.0)
        self.assertEqual(engine.rsi_wilder([5.0] * 30, 14), 50.0)
        self.assertEqual(engine.rsi_wilder(list(range(30, 1, -1)), 14), 0.0)
        self.assertIsNone(engine.rsi_wilder([1, 2, 3], 14))

    def test_rsi_known_value(self):
        # 交替涨 2 跌 1：初始窗口 7 涨 7 跌，avg_gain=1.0，avg_loss=0.5，RSI=66.67
        closes = [100.0]
        for i in range(14):
            closes.append(closes[-1] + (2.0 if i % 2 == 0 else -1.0))
        self.assertAlmostEqual(engine.rsi_wilder(closes, 14), 100 - 100 / 3, places=6)

    def test_volume_ratio_excludes_latest_day(self):
        vols = [100.0] * 20 + [300.0]
        self.assertAlmostEqual(engine.volume_ratio(vols, 20), 3.0)


class PatternRuleTest(unittest.TestCase):
    def sharp(self, d1, d3, vr):
        return engine.is_sharp_drop({"change_1d_pct": d1, "change_3d_pct": d3, "volume_ratio": vr}, RULES)

    def v2(self, d10, rsi):
        return engine.is_v2({"change_10d_pct": d10, "rsi14": rsi}, RULES)

    def test_sharp_drop_boundaries(self):
        self.assertTrue(self.sharp(-5.0, 0.0, 1.5))
        self.assertFalse(self.sharp(-4.99, 0.0, 1.5))
        self.assertFalse(self.sharp(-6.0, 0.0, 1.49))
        self.assertTrue(self.sharp(-1.0, -8.0, 2.0))
        self.assertFalse(self.sharp(-1.0, -7.99, 2.0))

    def test_v2_boundaries(self):
        self.assertFalse(self.v2(-10.0, 30))      # 正好跌 10% 不算（要跌超 10%）
        self.assertTrue(self.v2(-10.01, 30))
        self.assertTrue(self.v2(-12, 25.0))
        self.assertTrue(self.v2(-12, 40.0))
        self.assertFalse(self.v2(-12, 24.99))
        self.assertFalse(self.v2(-12, 40.01))


class QualityGateTest(unittest.TestCase):
    def crash_series(self, last_close, volume):
        closes = [last_close * 1.2] * 79 + [last_close]   # 最后一天急跌约 16.7%
        bars = make_bars(closes, volume=volume)
        bars[-1]["volume"] = volume * 3
        return bars

    def test_price_floor(self):
        self.assertIsNone(engine.evaluate("LOW", self.crash_series(9.99, 50_000_000), RULES))
        self.assertIsNotNone(engine.evaluate("OK", self.crash_series(10.0, 50_000_000), RULES))

    def test_dollar_volume_floor(self):
        # 最近 20 天平均成交额 = 收盘价 × 成交量，含最后一天
        self.assertIsNone(engine.evaluate("THIN", self.crash_series(20.0, 100_000), RULES))

    def test_minimum_history(self):
        bars = self.crash_series(50.0, 5_000_000)[-59:]
        self.assertIsNone(engine.evaluate("NEW", bars, RULES))
        m = engine.measure("NEW", bars, RULES)
        self.assertEqual(m["status"], "insufficient_history")


class TrendLabelTest(unittest.TestCase):
    def test_sudden_drop_after_uptrend(self):
        closes = [50 + i * 0.2 for i in range(260)] + [90.0]  # 一路上涨后最后一天急跌
        t = engine.classify_trend(make_bars(closes), lookback=3, rules=RULES)
        self.assertEqual(t["label"], "sudden")
        self.assertTrue(t["above_ma_before_drop"])

    def test_long_term_decline(self):
        closes = [150 - i * 0.3 for i in range(260)] + [60.0]
        t = engine.classify_trend(make_bars(closes), lookback=3, rules=RULES)
        self.assertEqual(t["label"], "long_term")
        self.assertFalse(t["above_ma_before_drop"])
        self.assertGreater(t["pct_below_high_before_drop"], 40)

    def test_unknown_when_history_short(self):
        t = engine.classify_trend(make_bars([100.0] * 150), lookback=3, rules=RULES)
        self.assertEqual(t["label"], "unknown")


class RelativeLabelTest(unittest.TestCase):
    def rel(self, stock, sector, spy=-1.0):
        return engine.classify_relative(stock, sector, spy, RULES)

    def test_three_bands(self):
        self.assertEqual(self.rel(-10, -6)["label"], "dragged")
        self.assertEqual(self.rel(-10, -5)["label"], "dragged")   # 正好一半算被拖累
        self.assertEqual(self.rel(-10, -3)["label"], "mixed")
        self.assertEqual(self.rel(-10, -2.5)["label"], "mixed")   # 正好四分之一算混合
        self.assertEqual(self.rel(-10, -2)["label"], "own")
        self.assertEqual(self.rel(-10, 1.0)["label"], "own")

    def test_differences_reported(self):
        r = self.rel(-10, -6, -2)
        self.assertAlmostEqual(r["vs_sector_pct"], -4.0)
        self.assertAlmostEqual(r["vs_benchmark_pct"], -8.0)
        self.assertEqual(r["basis"], "sector")

    def test_falls_back_to_benchmark(self):
        r = self.rel(-10, None, -6)
        self.assertEqual(r["basis"], "benchmark")
        self.assertEqual(r["label"], "dragged")

    def test_unknown_without_references(self):
        self.assertEqual(self.rel(-10, None, None)["label"], "unknown")


class MarketContextTest(unittest.TestCase):
    def test_vix_bands(self):
        self.assertEqual(engine.vix_label(19.99, RULES), "calm")
        self.assertEqual(engine.vix_label(20.0, RULES), "tense")
        self.assertEqual(engine.vix_label(29.99, RULES), "tense")
        self.assertEqual(engine.vix_label(30.0, RULES), "panic")
        self.assertEqual(engine.vix_label(None, RULES), "unknown")

    def test_selloff_day(self):
        self.assertTrue(engine.is_selloff_day(-2.0, 3, RULES))
        self.assertFalse(engine.is_selloff_day(-1.99, 14, RULES))
        self.assertTrue(engine.is_selloff_day(-0.5, 15, RULES))
        self.assertFalse(engine.is_selloff_day(None, 2, RULES))


class EvaluateIntegrationTest(unittest.TestCase):
    def test_candidate_carries_labels_and_window_changes(self):
        closes = [50 + i * 0.2 for i in range(261)]
        closes[-1] = closes[-2] * 0.92                           # 一路上涨后单日跌 8%
        bars = make_bars(closes, volume=2_000_000)
        bars[-1]["volume"] = 5_000_000
        bench = make_bars([400.0] * 260 + [392.0])               # 大盘同日 -2%
        sector = make_bars([200.0] * 260 + [190.0])              # 行业同日 -5%
        c = engine.evaluate("ABC", bars, RULES, benchmark_bars=bench, sector_bars=sector)
        self.assertIsNotNone(c)
        self.assertEqual(c["patterns"], ["sharp_drop"])
        self.assertEqual(c["trend"]["label"], "sudden")
        self.assertEqual(c["relative"]["window_days"], 1)
        self.assertAlmostEqual(c["relative"]["sector_change_pct"], -5.0)
        self.assertEqual(c["relative"]["label"], "dragged")      # 行业跌 5%，占个股跌幅 8% 的 62.5%
        self.assertEqual(c["data_date"], bars[-1]["date"])

    def test_no_candidate_on_quiet_stock(self):
        bars = make_bars([100.0 + (i % 3) for i in range(300)], volume=2_000_000)
        self.assertIsNone(engine.evaluate("CALM", bars, RULES))


class T5TiersAndSplitSuspectTest(unittest.TestCase):
    """T5 新增：两档分档与排序优先级、疑似未调整拆股标注、规则校验与讲解。"""

    def test_rules_have_tiers_and_split_suspect_and_explain_them(self):
        self.assertIn("tiers", RULES["triage"])
        self.assertIn("focus", RULES["triage"]["tiers"])
        self.assertIn("reference", RULES["triage"]["tiers"])
        self.assertIn("split_suspect", RULES)
        text = rules_mod.explain_rules(RULES)
        for needle in ("重点档", "参考档", "只在重点档", "待核实", "拆股"):
            self.assertIn(needle, text)

    def test_validation_rejects_broken_tiers_or_split_suspect(self):
        def drop_v2_from_tiers(r):
            r["triage"]["tiers"]["focus"]["pattern_order"] = ["sharp_drop+v2"]

        def dup_pattern_in_tiers(r):
            r["triage"]["tiers"]["reference"]["pattern_order"] = ["sharp_drop", "v2"]

        def bad_split_tol(r):
            r["split_suspect"]["tolerance_pct"] = 0

        for mutate in (drop_v2_from_tiers, dup_pattern_in_tiers, bad_split_tol):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)

    def test_classify_tier_and_rank_order(self):
        def mk(ticker, patterns, rel_label, stock_chg):
            return {
                "ticker": ticker,
                "patterns": patterns,
                "relative": {"label": rel_label, "stock_change_pct": stock_chg},
            }

        raw = [
            mk("REF_OWN", ["sharp_drop"], "own", -12.0),
            mk("V2_DRAG", ["v2"], "dragged", -15.0),
            mk("V2_OWN_B", ["v2"], "own", -11.0),
            mk("V2_OWN_A", ["v2"], "own", -16.0),
            mk("BOTH_MIX", ["sharp_drop", "v2"], "mixed", -10.0),
            mk("BOTH_OWN", ["sharp_drop", "v2"], "own", -9.0),
            mk("REF_DRAG", ["sharp_drop"], "dragged", -8.0),
        ]
        ranked = engine.rank_candidates(raw, RULES)
        self.assertEqual(
            [c["ticker"] for c in ranked],
            ["BOTH_OWN", "BOTH_MIX", "V2_OWN_A", "V2_OWN_B", "V2_DRAG", "REF_OWN", "REF_DRAG"],
        )
        by_t = {c["ticker"]: c for c in ranked}
        self.assertEqual(by_t["BOTH_OWN"]["tier"], "focus")
        self.assertTrue(by_t["BOTH_OWN"]["deep_check"])
        self.assertEqual(by_t["V2_DRAG"]["tier"], "focus")
        self.assertTrue(by_t["V2_DRAG"]["deep_check"])
        self.assertEqual(by_t["REF_OWN"]["tier"], "reference")
        self.assertFalse(by_t["REF_OWN"]["deep_check"])

    def test_deep_check_cap_only_in_focus_tier(self):
        raw = [
            {"ticker": "F{:02d}".format(i), "patterns": ["v2"],
             "relative": {"label": "own", "stock_change_pct": -11.0 - i}}
            for i in range(10)
        ] + [
            {"ticker": "R01", "patterns": ["sharp_drop"],
             "relative": {"label": "own", "stock_change_pct": -20.0}},
        ]
        ranked = engine.rank_candidates(raw, RULES)
        deep = [c["ticker"] for c in ranked if c["deep_check"]]
        self.assertEqual(len(deep), RULES["triage"]["max_deep_checks"])
        self.assertNotIn("R01", deep)
        # 重点档只有 2 只时，参考档也不会顶进细查
        small = raw[:2] + [raw[-1]]
        ranked_small = engine.rank_candidates(small, RULES)
        self.assertEqual([c["ticker"] for c in ranked_small if c["deep_check"]], ["F01", "F00"])

    def test_split_suspect_flags_common_split_drops_only(self):
        # 3 拆 2（单日跌 33.3%）、2 拆 1（50%）、3 拆 1（66.7%）、5 拆 1（80%）都应标待核实
        for mult, name in ((2 / 3.0, "3 拆 2"), (0.5, "2 拆 1"), (1 / 3.0, "3 拆 1"), (0.2, "5 拆 1")):
            closes = [120.0] * 79 + [120.0 * mult]
            bars = make_bars(closes, volume=2_000_000)
            bars[-1]["volume"] = 5_000_000
            flag, reason = engine.detect_split_suspect(bars, lookback_days=3, rules=RULES)
            self.assertTrue(flag, name)
            self.assertIn("拆", reason)
        # 隔夜开盘跳空 3 拆 2，盘中反弹一点（收盘 -29%，但开盘 -33.3%）也应检出
        bars_gap = make_bars([120.0] * 79 + [85.0], volume=2_000_000)
        bars_gap[-1]["open"] = 80.0
        flag, _ = engine.detect_split_suspect(bars_gap, lookback_days=3, rules=RULES)
        self.assertTrue(flag)
        # 正常 8% 急跌不标待核实
        bars_normal = make_bars([100.0] * 79 + [92.0], volume=2_000_000)
        flag, reason = engine.detect_split_suspect(bars_normal, lookback_days=3, rules=RULES)
        self.assertFalse(flag)
        self.assertEqual(reason, "")
        # 10 天每天跌 4%，累计跌约 33.5%，但每天都是正常跌幅，不能误判为拆股
        closes_gradual = [100.0] * 70
        for _ in range(10):
            closes_gradual.append(closes_gradual[-1] * 0.96)
        bars_gradual = make_bars(closes_gradual, volume=2_000_000)
        flag, _ = engine.detect_split_suspect(bars_gradual, lookback_days=10, rules=RULES)
        self.assertFalse(flag)
        # 2 天前发生 2 拆 3，今天触发 3 日急跌，也能被窗口检出
        bars_prev = make_bars([120.0] * 77 + [80.0, 81.0, 80.5], volume=2_000_000)
        flag, _ = engine.detect_split_suspect(bars_prev, lookback_days=3, rules=RULES)
        self.assertTrue(flag)

    def test_evaluate_v2_detects_early_split_in_10d_window(self):
        """v2 型（10 天窗口）中靠前几天发生拆股，evaluate 端到端应标待核实。"""
        closes = [120.0]
        for i in range(1, 250):
            closes.append(closes[-1] * (1.012 if i % 2 == 0 else 0.992))
        # 第 -7 天（10 天窗口靠前）出现 2 拆 3（跌 33.3%），之后略微震荡使 RSI 回到 25-40 且 10 日跌超 10%
        c0 = closes[-1]
        closes.append(c0 * 1.005)
        closes.append(c0 * 1.008)
        closes.append(closes[-1] * (2 / 3.0))
        for mult in (1.03, 1.02, 1.02, 1.015, 1.02, 1.015, 1.01):
            closes.append(closes[-1] * mult)
        bars = make_bars(closes, volume=2_000_000)
        m = engine.measure("SPV2", bars, RULES)
        self.assertTrue(engine.is_v2(m, RULES), "造数应命中 v2: 10d={}, rsi={}".format(m["change_10d_pct"], m["rsi14"]))
        cand = engine.evaluate("SPV2", bars, RULES)
        self.assertIsNotNone(cand)
        self.assertTrue(cand["needs_verification"])
        self.assertIn("2 拆 3", cand["verify_reason_zh"])

    def test_custom_tiers_order_drives_ranking_and_explanation_without_hardcoding(self):
        custom = copy.deepcopy(RULES)
        custom["triage"]["tiers"]["focus"]["pattern_order"] = ["v2", "sharp_drop+v2"]
        raw = [
            {"ticker": "B", "patterns": ["sharp_drop", "v2"], "relative": {"label": "own", "stock_change_pct": -12.0}},
            {"ticker": "V", "patterns": ["v2"], "relative": {"label": "own", "stock_change_pct": -11.0}},
        ]
        ranked = engine.rank_candidates(raw, custom)
        self.assertEqual([c["ticker"] for c in ranked], ["V", "B"])
        text = rules_mod.explain_rules(custom)
        self.assertIn("v2 型 → 急跌型与v2 型同时命中", text)

    def test_validation_rejects_nan_and_empty_priority(self):
        for mutate in (
            lambda r: r["split_suspect"].__setitem__("tolerance_pct", float("nan")),
            lambda r: r["split_suspect"]["ratios"][0].__setitem__("drop_pct", float("inf")),
            lambda r: r["triage"].__setitem__("priority", []),
        ):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)

    def test_zero_price_guard_in_pct_change_and_window_change(self):
        self.assertIsNone(engine.pct_change([0.0, 100.0], 1))
        bars = make_bars([100.0, 100.0])
        bars[0]["close"] = 0.0
        self.assertIsNone(engine.window_change_on_date(bars, bars[-1]["date"], 1))


if __name__ == "__main__":
    unittest.main()
