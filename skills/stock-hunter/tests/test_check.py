"""单只股票体检（T7）的测试：规则明细与差距、与扫描一致性、标普外按需拉取与规则开关、不存在代码。

全部用自造数据与模拟网络，不联网。
"""

import copy
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import checker, data, engine, ledger, rules as rules_mod, scanner  # noqa: E402
from test_data import FakeNet, no_sleep, yahoo_payload  # noqa: E402
from test_engine import make_bars  # noqa: E402
from test_scan import _both_pattern_bars, _quiet_bars, _sharp_drop_bars, _v2_only_bars, _write_universe  # noqa: E402

RULES = rules_mod.load_rules()


class DiagnoseEngineTest(unittest.TestCase):
    def test_diagnose_candidate_and_non_candidate_gaps(self):
        # 1) 命中的股票（v2 型）
        v2_bars = _v2_only_bars()
        d_hit = engine.diagnose("V2A", v2_bars, RULES)
        self.assertEqual(d_hit["status"], "ok")
        self.assertTrue(d_hit["is_candidate"])
        self.assertEqual(d_hit["patterns"], ["v2"])
        self.assertEqual(d_hit["tier"], "focus")
        self.assertTrue(d_hit["checks"]["quality"]["passed"])
        self.assertTrue(d_hit["checks"]["v2"]["passed"])
        self.assertFalse(d_hit["checks"]["sharp_drop"]["passed"])

        # 2) 未命中的股票：验证每条规则给出当前值、门槛和离触发差多少
        quiet = make_bars([100.0] * 259 + [98.0], volume=2_000_000.0)    # 1d/3d/10d 均为 -2%，量比 1.0
        d_miss = engine.diagnose("CALM", quiet, RULES)
        self.assertFalse(d_miss["is_candidate"])
        self.assertTrue(d_miss["checks"]["quality"]["passed"])
        sd = d_miss["checks"]["sharp_drop"]
        self.assertFalse(sd["passed"])
        self.assertAlmostEqual(sd["drop_1d"]["current"], -2.0)
        self.assertAlmostEqual(sd["drop_1d"]["threshold"], -5.0)
        self.assertAlmostEqual(sd["drop_1d"]["gap_pct_points"], 3.0)     # 离 -5% 还差跌 3 个百分点
        self.assertAlmostEqual(sd["drop_3d"]["gap_pct_points"], 6.0)     # 离 -8% 还差跌 6 个百分点
        self.assertAlmostEqual(sd["volume_ratio"]["current"], 1.0)
        self.assertAlmostEqual(sd["volume_ratio"]["gap"], 0.5)           # 离 1.5 倍还差 0.5 倍

        v2 = d_miss["checks"]["v2"]
        self.assertFalse(v2["passed"])
        self.assertAlmostEqual(v2["drop_10d"]["current"], -2.0)
        self.assertAlmostEqual(v2["drop_10d"]["gap_pct_points"], 8.0)    # 离跌超 10% 差 8 个百分点
        self.assertEqual(v2["rsi"]["zone"], "below")                     # 前期横盘无涨最后跌 2%，RSI=0 低于 25

        # 3) 正好跌 10.0% 的 v2 边界：必须标未达标且说明“需跌超 10%”
        exact10 = make_bars([100.0] * 250 + [99, 98, 97, 96, 95, 94, 93, 92, 91, 90.0], volume=2_000_000.0)
        d_eq = engine.diagnose("EQ10", exact10, RULES)
        self.assertFalse(d_eq["checks"]["v2"]["drop_10d"]["passed"])
        self.assertIn("正好", d_eq["checks"]["v2"]["drop_10d"]["detail_zh"])

        # 4) 质量门槛未过（收盘价 < 10 且成交额不够）时即使形态命中也不是候选
        cheap = make_bars([5.0] * 259 + [4.0], volume=500_000.0)
        cheap[-1]["volume"] = 2_000_000.0
        d_cheap = engine.diagnose("PENNY", cheap, RULES)
        self.assertFalse(d_cheap["is_candidate"])
        self.assertFalse(d_cheap["checks"]["quality"]["passed"])
        self.assertFalse(d_cheap["checks"]["quality"]["price"]["passed"])
        self.assertFalse(d_cheap["checks"]["quality"]["dollar_volume"]["passed"])

    def test_diagnose_rsi_below_min_and_above_max_zones(self):
        # 一路暴跌让 RSI < 25
        falling = make_bars([200.0 - i * 0.5 for i in range(260)], volume=2_000_000.0)
        d_low = engine.diagnose("LOWRSI", falling, RULES)
        self.assertEqual(d_low["checks"]["v2"]["rsi"]["zone"], "below")
        self.assertFalse(d_low["checks"]["v2"]["rsi"]["passed"])
        self.assertIn("过冷", d_low["checks"]["v2"]["rsi"]["detail_zh"])

        # 一路上涨让 RSI > 40
        rising = make_bars([50.0 + i * 0.5 for i in range(260)], volume=2_000_000.0)
        d_hi = engine.diagnose("HIRSI", rising, RULES)
        self.assertEqual(d_hi["checks"]["v2"]["rsi"]["zone"], "above")
        self.assertFalse(d_hi["checks"]["v2"]["rsi"]["passed"])
        self.assertIn("偏高", d_hi["checks"]["v2"]["rsi"]["detail_zh"])


class CheckerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._env_patch = mock.patch.dict("os.environ", {"FINNHUB_API_KEY": "", "MASSIVE_API_KEY": ""})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self.tmp.cleanup()

    def _seed_universe_and_prices(self):
        members = [
            {"ticker": "BOTH", "name": "Both Corp", "sector": "Information Technology"},
            {"ticker": "V2A", "name": "V2 Corp", "sector": "Financials"},
            {"ticker": "SDA", "name": "Sharp Corp", "sector": "Information Technology"},
            {"ticker": "CALM", "name": "Calm Corp", "sector": "Health Care"},
            {"ticker": "BRK.B", "name": "Berkshire", "sector": "Financials"},
        ]
        _write_universe(self.home, members)
        data.save_prices(self.home, "BOTH", _both_pattern_bars())
        data.save_prices(self.home, "V2A", _v2_only_bars())
        data.save_prices(self.home, "SDA", _sharp_drop_bars(drop_pct=-8.0))
        data.save_prices(self.home, "CALM", _quiet_bars())
        data.save_prices(self.home, "BRK.B", _quiet_bars(base=400.0))
        data.save_prices(self.home, "SPY", make_bars([400.0] * 259 + [396.0], volume=10_000_000.0))
        data.save_prices(self.home, "XLK", make_bars([200.0] * 259 + [190.0], volume=5_000_000.0))
        data.save_prices(self.home, "XLF", make_bars([100.0] * 260, volume=5_000_000.0))
        data.save_prices(self.home, "^VIX", make_bars([18.0] * 259 + [24.0], volume=0.0))

    def test_consistency_with_scan_on_same_date(self):
        """同一天数据，扫描出的每只候选做体检都符合，非候选都不符合，两边数字逐项一致。"""
        self._seed_universe_and_prices()
        scan_res = scanner.run_scan(self.home, RULES, env={}, enrich_enabled=False)
        day = scan_res["data_date"]
        by_t = {c["ticker"]: c for c in scan_res["candidates"]}

        for ticker in ("BOTH", "V2A", "SDA"):
            ck = checker.run_check(self.home, ticker, RULES, target_date=day, env={}, enrich_enabled=False, no_fetch=True)
            self.assertTrue(ck["ok"], ck)
            self.assertTrue(ck["in_universe"])
            self.assertTrue(ck["is_candidate"])
            self.assertEqual(ck["data_date"], day)
            self.assertEqual(ck["patterns"], by_t[ticker]["patterns"])
            self.assertEqual(ck["tier"], by_t[ticker]["tier"])
            self.assertAlmostEqual(ck["close"], by_t[ticker]["close"])
            self.assertAlmostEqual(ck["change_10d_pct"], by_t[ticker]["change_10d_pct"])
            self.assertAlmostEqual(ck["rsi14"], by_t[ticker]["rsi14"])
            self.assertEqual(ck["relative"]["label"], by_t[ticker]["relative"]["label"])
            self.assertEqual(ck["trend"]["label"], by_t[ticker]["trend"]["label"])

        for ticker in ("CALM", "BRK.B"):
            ck = checker.run_check(self.home, ticker, RULES, target_date=day, env={}, enrich_enabled=False, no_fetch=True)
            self.assertTrue(ck["ok"])
            self.assertTrue(ck["in_universe"])
            self.assertFalse(ck["is_candidate"])
            self.assertIn("不符合", ck["summary_zh"])

        # 输入 BRK-B 也能自动匹配标普名单里的 BRK.B
        ck_dash = checker.run_check(self.home, "brk-b", RULES, target_date=day, env={}, enrich_enabled=False, no_fetch=True)
        self.assertTrue(ck_dash["ok"])
        self.assertEqual(ck_dash["ticker"], "BRK.B")
        self.assertTrue(ck_dash["in_universe"])

    def test_outside_universe_stock_fetched_on_demand_labeled_and_not_saved_to_prices_or_ledger(self):
        """标普以外股票：按需拉数据、标明'不在猎手范围，仅供参考'、不写进 prices/ 和台账。"""
        self._seed_universe_and_prices()
        net = FakeNet([("finance.yahoo.com", (200, yahoo_payload(n=80, close=150.0)))])
        ck = checker.run_check(self.home, "TSM", RULES, fetch=net, sleep=no_sleep, env={}, enrich_enabled=False)
        self.assertTrue(ck["ok"], ck)
        self.assertFalse(ck["in_universe"])
        self.assertEqual(ck["outside_label_zh"], RULES["single_check"]["outside_label_zh"])
        self.assertFalse(ck["count_in_track"])
        self.assertIn("不在猎手范围", ck["summary_zh"])
        # 不污染标普 prices 目录，也不写入留底台账
        self.assertFalse((self.home / "prices" / "TSM.json").exists())
        self.assertEqual(ledger.load_candidates(self.home), [])

    def test_outside_universe_respects_rule_flag_when_disallowed(self):
        """single_check.allow_outside_universe = False 时必须拒绝标普外查询。"""
        self._seed_universe_and_prices()
        r_no = copy.deepcopy(RULES)
        r_no["single_check"]["allow_outside_universe"] = False
        net = FakeNet([])
        ck = checker.run_check(self.home, "TSM", r_no, fetch=net, sleep=no_sleep, env={}, enrich_enabled=False)
        self.assertFalse(ck["ok"])
        self.assertEqual(ck["reason"], "outside_universe_disallowed")
        self.assertEqual(net.calls, [])
        self.assertIn("不允许", ck["summary_zh"])

    def test_outside_universe_falls_back_to_massive_when_yahoo_blocked(self):
        """Yahoo 被拒且配了 MASSIVE_API_KEY 时，标普外体检自动回退 Massive 单只整段接口。"""
        self._seed_universe_and_prices()
        # 造 80 天 Massive 响应
        rows = []
        base_ts = 1767225600000    # 2026-01-01 UTC ms
        for i in range(80):
            rows.append({"t": base_ts + i * 86400000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 3_000_000})
        net = FakeNet([
            ("finance.yahoo.com", (429, b"")),
            ("api.massive.com/v2/aggs/ticker/ASML", (200, {"status": "OK", "results": rows})),
        ])
        ck = checker.run_check(self.home, "ASML", RULES, fetch=net, sleep=no_sleep,
                               env={"MASSIVE_API_KEY": "mkey"}, enrich_enabled=False,
                               today=date(2026, 4, 1), now=1775001600.0)
        self.assertTrue(ck["ok"], ck)
        self.assertFalse(ck["in_universe"])
        self.assertEqual(ck["price_source"], "massive")

    def test_nonexistent_ticker_returns_plain_chinese_error(self):
        """不存在的股票代码报错是大白话。"""
        self._seed_universe_and_prices()
        net = FakeNet([("finance.yahoo.com", (404, b"Not Found"))])
        ck = checker.run_check(self.home, "ZZZZZZ", RULES, fetch=net, sleep=no_sleep, env={}, enrich_enabled=False)
        self.assertFalse(ck["ok"])
        self.assertEqual(ck["reason"], "ticker_not_found")
        self.assertIn("ZZZZZZ", ck["summary_zh"])
        self.assertIn("拼写", ck["summary_zh"])

    def test_validation_rejects_bad_single_check_config(self):
        for mutate in (
            lambda r: r["single_check"].__setitem__("allow_outside_universe", "yes"),
            lambda r: r["single_check"].__setitem__("count_in_track", 1),
            lambda r: r["single_check"].__setitem__("outside_label_zh", ""),
        ):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)


class CheckReviewFixesTest(unittest.TestCase):
    """T7 独立复查指出的 5 个阻塞项、4 个稳健性项与全部测试缺口回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._env_patch = mock.patch.dict("os.environ", {"FINNHUB_API_KEY": "", "MASSIVE_API_KEY": ""})
        self._env_patch.start()
        _write_universe(self.home, [
            {"ticker": "AAA", "name": "AAA Corp", "sector": "Information Technology"},
            {"ticker": "BBB", "name": "BBB Corp", "sector": "Financials"},
        ])
        data.save_prices(self.home, "AAA", _quiet_bars(n=260))
        data.save_prices(self.home, "BBB", _quiet_bars(n=260))
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))

    def tearDown(self):
        self._env_patch.stop()
        self.tmp.cleanup()

    def test_diagnose_boundary_no_zero_rounding_contradictions(self):
        """常见紧贴门槛边界值，绝不能出现'还差 0.0 / 差 $0.00 / 不足 $2000 万（当前 $2000 万）'。"""
        # 1) 1d = -4.99%, 3d = -7.99%, vol_ratio = 1.498, close = 9.998
        closes = [10.0] * 257 + [10.8662, 10.523, 9.998]   # 1d≈-4.99%, 3d≈-7.99%
        bars = make_bars(closes, volume=1_900_000.0)
        bars[-1]["volume"] = 1_900_000.0 * 1.498
        d = engine.diagnose("EDGE", bars, RULES)
        q = d["checks"]["quality"]
        self.assertFalse(q["price"]["passed"])
        self.assertNotIn("差 $0.00）", q["price"]["detail_zh"])
        self.assertIn("差 $0.002", q["price"]["detail_zh"])
        self.assertNotIn("收盘 $10.00", q["price"]["detail_zh"])
        sd = d["checks"]["sharp_drop"]
        self.assertFalse(sd["drop_1d"]["passed"])
        self.assertNotIn("还差 0.0 个百分点", sd["drop_1d"]["detail_zh"])
        self.assertFalse(sd["drop_3d"]["passed"])
        self.assertNotIn("还差 0.0 个百分点", sd["drop_3d"]["detail_zh"])
        self.assertFalse(sd["volume_ratio"]["passed"])
        self.assertNotIn("还差 0.00 倍", sd["volume_ratio"]["detail_zh"])

        # 1b) 精确测试 20 日均成交额 = 19,999,000（绝不能显示"当前 $2000 万"）
        bars_adv = make_bars([100.0] * 260, volume=199_990.0)
        d_adv = engine.diagnose("ADV", bars_adv, RULES)
        dv = d_adv["checks"]["quality"]["dollar_volume"]
        self.assertFalse(dv["passed"])
        self.assertNotIn("当前 $2000 万", dv["detail_zh"])
        self.assertIn("1999.9 万", dv["detail_zh"])
        self.assertIn("还差", dv["detail_zh"])

        # 2) RSI 40.01 / 24.99 与 10d = -9.998%：用 mock measure 精确注入紧贴边界
        base_bars = _quiet_bars(n=260)
        for rsi_val, d10_val in ((40.01, -9.998), (24.99, -9.998)):
            fake_m = engine.measure("E2", base_bars, RULES)
            fake_m["rsi14"] = rsi_val
            fake_m["change_10d_pct"] = d10_val
            with mock.patch.object(engine, "measure", return_value=fake_m):
                d2 = engine.diagnose("E2", base_bars, RULES)
            self.assertNotIn("0.0 点", d2["checks"]["v2"]["rsi"]["detail_zh"])
            self.assertNotIn("还差 0.00 个百分点", d2["checks"]["v2"]["drop_10d"]["detail_zh"])

        # 3) 空数据也带 data_date: None
        d_empty = engine.diagnose("EMPTY", [], RULES)
        self.assertIn("data_date", d_empty)
        self.assertIsNone(d_empty["data_date"])

    def test_summary_handles_none_metrics_and_accurate_relative_basis(self):
        """候选含 None 指标时不崩溃；行业 ETF 缺失回退 SPY 时摘要必须标 SPY 而非 XLK。"""
        data.save_prices(self.home, "AAA", _sharp_drop_bars(drop_pct=-8.0))
        # 不保存 XLK，让相对跌幅回退用 SPY
        ck = checker.run_check(self.home, "AAA", RULES, env={}, enrich_enabled=False, no_fetch=True)
        self.assertTrue(ck["ok"] and ck["is_candidate"])
        self.assertEqual(ck["relative"]["basis"], "benchmark")
        self.assertIn("SPY", ck["summary_zh"])
        self.assertNotIn("XLK", ck["summary_zh"])

        # 模拟某个非触发指标（如 change_10d_pct / rsi14）为 None，_build_check_summary 不能抛 TypeError
        ck_none = copy.deepcopy(ck)
        ck_none["change_10d_pct"] = None
        ck_none["rsi14"] = None
        txt = checker._build_check_summary(ck_none, RULES)
        self.assertIn("查不到", txt)

    def test_on_demand_fault_classification_and_fast_fallback(self):
        """区分真不存在 vs 来源故障 vs 数据异常；Massive 429 快速失败不睡 180 秒；Yahoo 5xx 也能回退 Massive。"""
        # 1) Yahoo 503 且无 Massive 钥匙 -> data_source_unavailable（绝不是 ticker_not_found！）
        ck_y503 = checker.run_check(self.home, "TSM", RULES, fetch=FakeNet([("finance.yahoo.com", (503, b""))]),
                                    sleep=no_sleep, env={}, enrich_enabled=False)
        self.assertFalse(ck_y503["ok"])
        self.assertEqual(ck_y503["reason"], "data_source_unavailable")

        # 2) Yahoo 200 返回风控 HTML -> 视为来源故障，有 Massive 钥匙时可回退成功
        rows = [{"t": 1767225600000 + i * 86400000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 3_000_000}
                for i in range(80)]
        net_html = FakeNet([
            ("finance.yahoo.com", (200, b"<html>blocked</html>")),
            ("api.massive.com/v2/aggs/ticker/TSM", (200, {"status": "OK", "results": rows})),
        ])
        ck_fb = checker.run_check(self.home, "TSM", RULES, fetch=net_html, sleep=no_sleep,
                                  env={"MASSIVE_API_KEY": "mk"}, enrich_enabled=False, now=1775001600.0)
        self.assertTrue(ck_fb["ok"], ck_fb)
        self.assertEqual(ck_fb["price_source"], "massive")

        # 3) Massive 429 快速失败，不睡 60/180 秒，且返回 data_source_unavailable
        sleeps = []
        net_m429 = FakeNet([
            ("finance.yahoo.com", (429, b"")),
            ("api.massive.com", (429, b"rate limit")),
        ])
        ck_m429 = checker.run_check(self.home, "TSM", RULES, fetch=net_m429, sleep=sleeps.append,
                                    env={"MASSIVE_API_KEY": "mk"}, enrich_enabled=False, now=1775001600.0)
        self.assertFalse(ck_m429["ok"])
        self.assertEqual(ck_m429["reason"], "data_source_unavailable")
        self.assertLess(sum(sleeps), 5)
        self.assertIn("限流", ck_m429["summary_zh"])

        # 4) Massive 极端跳变（>3x）返回 data_anomaly 而非 ticker_not_found
        bad_rows = [dict(r) for r in rows]
        bad_rows[40]["o"] = 500.0
        bad_rows[40]["c"] = 500.0
        net_anom = FakeNet([
            ("finance.yahoo.com", (429, b"")),
            ("api.massive.com/v2/aggs/ticker/WEIRD", (200, {"status": "OK", "results": bad_rows})),
        ])
        ck_anom = checker.run_check(self.home, "WEIRD", RULES, fetch=net_anom, sleep=no_sleep,
                                    env={"MASSIVE_API_KEY": "mk"}, enrich_enabled=False, now=1775001600.0)
        self.assertFalse(ck_anom["ok"])
        self.assertEqual(ck_anom["reason"], "data_anomaly")

        # 复查阻塞项 2：Massive 单只整段返回重复或乱序日期时，同样拦截为 data_anomaly
        dup_rows = [{"t": 1767225600000 + i * 86400000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 3_000_000}
                    for i in range(65)]
        dup_rows[30]["t"] = dup_rows[29]["t"]  # 制造重复日期
        net_dup = FakeNet([
            ("finance.yahoo.com", (429, b"")),
            ("api.massive.com/v2/aggs/ticker/DUPDAY", (200, {"status": "OK", "results": dup_rows})),
        ])
        ck_dup = checker.run_check(self.home, "DUPDAY", RULES, fetch=net_dup, sleep=no_sleep,
                                   env={"MASSIVE_API_KEY": "mk"}, enrich_enabled=False, now=1775001600.0)
        self.assertFalse(ck_dup["ok"])
        self.assertEqual(ck_dup["reason"], "data_anomaly")

    def test_outside_hyphen_ticker_mapped_to_dot_for_massive_and_403_falls_back_prev_day(self):
        """标普外 BRK-A 在 Massive 回退优先查 BRK.A；当日收盘后 403 退回上一交易日重试。"""
        rows = [{"t": 1767225600000 + i * 86400000, "o": 100.0, "h": 101.0, "l": 99.0, "c": 100.0, "v": 3_000_000}
                for i in range(80)]
        seen = {"n": 0}

        def massive_route(url):
            seen["n"] += 1
            if seen["n"] == 1:
                return 403, b"not open yet"     # 模拟收盘后当天尚未开放
            return 200, {"status": "OK", "results": rows}

        net = FakeNet([
            ("finance.yahoo.com", (429, b"")),
            ("api.massive.com/v2/aggs/ticker/BRK.A/", massive_route),
        ])
        ck = checker.run_check(self.home, "BRK-A", RULES, fetch=net, sleep=no_sleep,
                               env={"MASSIVE_API_KEY": "mk"}, enrich_enabled=False, now=1775001600.0)
        self.assertTrue(ck["ok"], ck)
        self.assertEqual(ck["price_source"], "massive")
        self.assertEqual(seen["n"], 2)

    def test_stale_local_stock_warns_and_readonly_and_enrich_error_shown_in_summary(self):
        """标普内本地滞后给告警；只读不写文件；财报限流/不可用必须在摘要里体现。"""
        data.save_prices(self.home, "AAA", _quiet_bars(n=255))     # 落后 SPY 5 个交易日
        data.save_meta(self.home, {"massive_stale": ["AAA"]})
        net_fh = FakeNet([("finnhub.io", (429, b"limit"))])
        ck = checker.run_check(self.home, "AAA", RULES, fetch=net_fh, sleep=no_sleep,
                               env={"FINNHUB_API_KEY": "k"}, enrich_enabled=True, no_fetch=True)
        self.assertTrue(ck["ok"])
        self.assertTrue(ck["is_stale"])
        self.assertTrue(ck["in_massive_stale"])
        self.assertIn("滞后", ck["summary_zh"])
        self.assertIn("限流", ck["summary_zh"])
        # 严格只读：绝不生成台账、扫描状态或运行结果
        self.assertFalse((self.home / "ledger").exists())
        self.assertFalse((self.home / "scan-state.json").exists())
        self.assertFalse((self.home / "runs").exists())

    def test_short_history_skips_finnhub_and_clean_summary(self):
        data.save_prices(self.home, "AAA", _quiet_bars(n=30))
        net_fh = FakeNet([("finnhub.io", (200, []))])
        ck = checker.run_check(self.home, "AAA", RULES, fetch=net_fh, sleep=no_sleep,
                               env={"FINNHUB_API_KEY": "k"}, enrich_enabled=True, no_fetch=True)
        self.assertTrue(ck["ok"])
        self.assertEqual(ck["status"], "insufficient_history")
        self.assertEqual(net_fh.calls, [])      # 历史不足不白跑 Finnhub
        self.assertNotIn("））", ck["summary_zh"])


if __name__ == "__main__":
    unittest.main()
