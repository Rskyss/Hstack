"""全市场扫描（T5）的测试：情绪指标、两档排序、休市、普跌日、补扫跳过日、留底台账。

全部使用自造数据，不联网。
"""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import data, engine, ledger, rules as rules_mod, scanner  # noqa: E402
from test_engine import make_bars  # noqa: E402

RULES = rules_mod.load_rules()


def _write_universe(home: Path, members):
    data._write_json_atomic(home / "universe.json", {
        "updated": "2026-12-01",
        "source": "test",
        "members": members,
    })


def _sharp_drop_bars(n=260, base=100.0, drop_pct=-8.0, start_day=0):
    """平稳上涨后最后一天放量单日急跌（仅命中急跌型，不命中 v2）。"""
    closes = [base + i * 0.05 for i in range(n - 1)]
    closes.append(closes[-1] * (1.0 + drop_pct / 100.0))
    bars = make_bars(closes, volume=2_000_000.0, start_day=start_day)
    bars[-1]["volume"] = 5_000_000.0
    return bars


def _v2_only_bars(n=260, base=100.0, start_day=0):
    """前期正常震荡上行，最后 10 天温和连跌累计超 10%、RSI 在 25-40，缩量不触发急跌型。"""
    closes = [base]
    for i in range(1, n - 10):
        closes.append(closes[-1] * (1.012 if i % 2 == 0 else 0.992))
    # 10 天里涨跌交替偏弱，累计跌约 -12%，单日最大不超 -3%，RSI 落在 25~40
    steps = [-0.025, 0.015, -0.03, 0.01, -0.028, 0.012, -0.03, 0.008, -0.025, -0.028]
    for s in steps:
        closes.append(closes[-1] * (1.0 + s))
    return make_bars(closes, volume=2_000_000.0, start_day=start_day)


def _both_pattern_bars(n=260, base=100.0, start_day=0):
    """前期正常震荡上行，后 10 天累计跌超 10% 且最后一天放量急跌 -5.5%，同时命中急跌型和 v2 型。"""
    closes = [base]
    for i in range(1, n - 10):
        closes.append(closes[-1] * (1.012 if i % 2 == 0 else 0.992))
    steps = [-0.02, 0.015, -0.022, 0.015, -0.02, 0.012, -0.02, 0.01, -0.02, -0.055]
    for s in steps:
        closes.append(closes[-1] * (1.0 + s))
    bars = make_bars(closes, volume=2_000_000.0, start_day=start_day)
    bars[-1]["volume"] = 5_000_000.0
    return bars


def _quiet_bars(n=260, base=100.0, start_day=0):
    closes = [base + i * 0.05 for i in range(n)]
    return make_bars(closes, volume=2_000_000.0, start_day=start_day)


class ScanCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._env_patch = mock.patch.dict("os.environ", {"FINNHUB_API_KEY": ""})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self.tmp.cleanup()

    def _verify_test_fixtures_patterns(self):
        # 确认自造走势确实精准命中目标形态，避免测试本身失真
        c_sd = engine.evaluate("SD", _sharp_drop_bars(), RULES)
        c_v2 = engine.evaluate("V2", _v2_only_bars(), RULES)
        c_both = engine.evaluate("BOTH", _both_pattern_bars(), RULES)
        self.assertEqual(c_sd["patterns"], ["sharp_drop"])
        self.assertEqual(c_v2["patterns"], ["v2"])
        self.assertEqual(c_both["patterns"], ["sharp_drop", "v2"])

    def test_full_scan_tiers_sentiment_and_ledger(self):
        self._verify_test_fixtures_patterns()
        members = [
            {"ticker": "BOTH", "name": "Both Corp", "sector": "Information Technology"},
            {"ticker": "V2A", "name": "V2 Corp", "sector": "Financials"},
            {"ticker": "SDA", "name": "Sharp Corp", "sector": "Information Technology"},
            {"ticker": "CALM", "name": "Calm Corp", "sector": "Health Care"},
            {"ticker": "CHEAP", "name": "Cheap Corp", "sector": "Energy"},
        ]
        _write_universe(self.home, members)
        data.save_prices(self.home, "BOTH", _both_pattern_bars())
        data.save_prices(self.home, "V2A", _v2_only_bars())
        data.save_prices(self.home, "SDA", _sharp_drop_bars(drop_pct=-8.0))
        data.save_prices(self.home, "CALM", _quiet_bars())
        cheap_bars = make_bars([5.0] * 259 + [4.5], volume=5_000_000.0)
        cheap_bars[-1]["volume"] = 12_000_000.0
        data.save_prices(self.home, "CHEAP", cheap_bars)                   # 收盘价低于 10 美元，不通过质量门槛

        # 大盘当天跌 1.0%，XLK 当天跌 5.0%（让 SDA 被拖累），XLF 几乎持平（让 V2A 自己跌），VIX = 24.5（紧张）
        spy = make_bars([400.0] * 259 + [396.0], volume=10_000_000.0)
        xlk = make_bars([200.0] * 259 + [190.0], volume=5_000_000.0)
        xlf = make_bars([100.0] * 260, volume=5_000_000.0)
        vix = make_bars([18.0] * 259 + [24.5], volume=0.0)
        data.save_prices(self.home, "SPY", spy)
        data.save_prices(self.home, "XLK", xlk)
        data.save_prices(self.home, "XLF", xlf)
        data.save_prices(self.home, "^VIX", vix)

        res = scanner.run_scan(self.home, RULES)
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["market_closed"])
        last_day = spy[-1]["date"]
        self.assertEqual(res["data_date"], last_day)
        self.assertFalse(res["is_selloff_day"])
        self.assertAlmostEqual(res["market"]["benchmark_change_1d_pct"], -1.0)
        self.assertAlmostEqual(res["market"]["vix"], 24.5)
        self.assertEqual(res["market"]["vix_label"], "tense")
        self.assertEqual(res["market"]["vix_label_zh"], "紧张")

        # 重点档：BOTH（两者同时命中）排在 V2A 前面；参考档：SDA
        self.assertEqual([c["ticker"] for c in res["focus_candidates"]], ["BOTH", "V2A"])
        self.assertEqual([c["ticker"] for c in res["reference_candidates"]], ["SDA"])
        self.assertEqual([c["ticker"] for c in res["candidates"]], ["BOTH", "V2A", "SDA"])
        self.assertEqual(res["deep_check_tickers"], ["BOTH", "V2A"])

        # 检查情绪指标与行业中文名
        by_t = {c["ticker"]: c for c in res["candidates"]}
        self.assertEqual(by_t["SDA"]["sector_zh"], "信息技术")
        self.assertEqual(by_t["SDA"]["sector_etf"], "XLK")
        self.assertAlmostEqual(by_t["SDA"]["relative"]["sector_change_pct"], -5.0)
        self.assertEqual(by_t["SDA"]["relative"]["label"], "dragged")
        self.assertAlmostEqual(by_t["SDA"]["sector_change_1d_pct"], -5.0)
        self.assertEqual(by_t["V2A"]["relative"]["label"], "own")
        self.assertEqual(by_t["V2A"]["consecutive_days"], 1)
        self.assertFalse(by_t["V2A"]["needs_verification"])

        # 运行结果和留底台账都已写入
        self.assertTrue((self.home / "runs" / "scan-{}.json".format(last_day)).is_file())
        rows = ledger.load_candidates(self.home)
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["ticker"] for r in rows}, {"BOTH", "V2A", "SDA"})

    def test_market_closed_when_date_unchanged_and_no_duplicate_ledger(self):
        members = [{"ticker": "V2A", "name": "V2", "sector": "Financials"}]
        _write_universe(self.home, members)
        data.save_prices(self.home, "V2A", _v2_only_bars())
        data.save_prices(self.home, "SPY", _quiet_bars())

        first = scanner.run_scan(self.home, RULES)
        self.assertFalse(first["market_closed"])
        self.assertEqual(len(ledger.load_candidates(self.home)), 1)

        second = scanner.run_scan(self.home, RULES)
        self.assertTrue(second["ok"])
        self.assertTrue(second["market_closed"])
        self.assertEqual(second["candidates"], [])
        self.assertEqual(len(ledger.load_candidates(self.home)), 1)   # 台账不重复写

    def test_empty_candidates_day_advances_state(self):
        members = [{"ticker": "CALM", "name": "Calm", "sector": "Financials"}]
        _write_universe(self.home, members)
        data.save_prices(self.home, "CALM", _quiet_bars())
        data.save_prices(self.home, "SPY", _quiet_bars())

        first = scanner.run_scan(self.home, RULES)
        self.assertTrue(first["ok"])
        self.assertFalse(first["market_closed"])
        self.assertEqual(first["candidates"], [])
        self.assertEqual(ledger.load_candidates(self.home), [])

        second = scanner.run_scan(self.home, RULES)
        self.assertTrue(second["market_closed"])

    def test_selloff_day_by_benchmark_drop_and_by_candidate_count(self):
        # 情况 1：SPY 当天跌 2.5%，即使只有 1 只候选也是普跌日
        members = [{"ticker": "V2A", "name": "V2", "sector": "Financials"}]
        _write_universe(self.home, members)
        data.save_prices(self.home, "V2A", _v2_only_bars())
        data.save_prices(self.home, "SPY", make_bars([400.0] * 259 + [390.0], volume=10_000_000.0))
        res = scanner.run_scan(self.home, RULES)
        self.assertTrue(res["is_selloff_day"])
        self.assertIn("今天普跌", res["summary_zh"])

        # 情况 2：SPY 平稳，但候选达到 15 只也是普跌日
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        h2 = Path(tmp2.name)
        m2 = [{"ticker": "S{:02d}".format(i), "name": "S", "sector": "Financials"} for i in range(15)]
        _write_universe(h2, m2)
        for m in m2:
            data.save_prices(h2, m["ticker"], _v2_only_bars())
        data.save_prices(h2, "SPY", make_bars([400.0] * 260, volume=10_000_000.0))
        res2 = scanner.run_scan(h2, RULES)
        self.assertTrue(res2["is_selloff_day"])
        self.assertEqual(len(res2["deep_check_tickers"]), RULES["triage"]["max_deep_checks"])
        self.assertIn("今天普跌", res2["summary_zh"])

    def test_catchup_skipped_days_and_consecutive_days(self):
        """备用来源跳过一天后，次日一口气补了两天数据，扫描要补扫被跳过的日子且不偷看未来。"""
        members = [
            {"ticker": "A", "name": "A Corp", "sector": "Information Technology"},
            {"ticker": "B", "name": "B Corp", "sector": "Financials"},
        ]
        _write_universe(self.home, members)
        # 先准备 260 天（D1）：两只股票都平静
        bars_a_d1 = _quiet_bars(n=260)
        bars_b_d1 = _quiet_bars(n=260)
        spy_d1 = _quiet_bars(n=260, base=400.0)
        data.save_prices(self.home, "A", bars_a_d1)
        data.save_prices(self.home, "B", bars_b_d1)
        data.save_prices(self.home, "SPY", spy_d1)

        r1 = scanner.run_scan(self.home, RULES)
        d1 = r1["data_date"]
        self.assertEqual(r1["candidates"], [])

        # 现在一口气补进来 D2 和 D3 两天：
        # A 在 D2 放量急跌 -8%，在 D3 又继续放量急跌 -6%（连续第 2 天命中！）
        # B 在 D2 平稳，在 D3 放量急跌 -7%（仅 D3 命中）
        ext_dates = [make_bars([1.0] * 262)[260]["date"], make_bars([1.0] * 262)[261]["date"]]
        d2, d3 = ext_dates

        a_d2_close = bars_a_d1[-1]["close"] * 0.92
        a_d3_close = a_d2_close * 0.94
        bars_a = bars_a_d1 + [
            {"date": d2, "open": a_d2_close, "high": a_d2_close, "low": a_d2_close, "close": a_d2_close, "volume": 5_000_000.0},
            {"date": d3, "open": a_d3_close, "high": a_d3_close, "low": a_d3_close, "close": a_d3_close, "volume": 5_000_000.0},
        ]
        b_d2_close = bars_b_d1[-1]["close"] * 1.001
        b_d3_close = b_d2_close * 0.93
        bars_b = bars_b_d1 + [
            {"date": d2, "open": b_d2_close, "high": b_d2_close, "low": b_d2_close, "close": b_d2_close, "volume": 2_000_000.0},
            {"date": d3, "open": b_d3_close, "high": b_d3_close, "low": b_d3_close, "close": b_d3_close, "volume": 5_000_000.0},
        ]
        spy = spy_d1 + [
            {"date": d2, "open": 410.0, "high": 410.0, "low": 410.0, "close": 410.0, "volume": 10_000_000.0},
            {"date": d3, "open": 410.0, "high": 410.0, "low": 410.0, "close": 410.0, "volume": 10_000_000.0},
        ]
        data.save_prices(self.home, "A", bars_a)
        data.save_prices(self.home, "B", bars_b)
        data.save_prices(self.home, "SPY", spy)

        r2 = scanner.run_scan(self.home, RULES)
        self.assertTrue(r2["ok"])
        self.assertFalse(r2["market_closed"])
        self.assertEqual(r2["data_date"], d3)
        self.assertEqual(r2["scanned_dates"], [d2, d3])
        self.assertEqual(r2["catchup_dates"], [d2])
        self.assertEqual(len(r2["catchup_scans"]), 1)
        # 补扫日 D2 只看到 A（不偷看 D3 的 B），且收盘价为 D2 收盘价
        c_d2 = r2["catchup_scans"][0]["candidates"]
        self.assertEqual([c["ticker"] for c in c_d2], ["A"])
        self.assertAlmostEqual(c_d2[0]["close"], a_d2_close)
        self.assertEqual(c_d2[0]["consecutive_days"], 1)

        # 最新日 D3 有 A（连续第 2 天）和 B（第 1 天）
        by_t = {c["ticker"]: c for c in r2["candidates"]}
        self.assertEqual(set(by_t.keys()), {"A", "B"})
        self.assertEqual(by_t["A"]["consecutive_days"], 2)
        self.assertEqual(by_t["B"]["consecutive_days"], 1)

        # 两个运行结果文件都落盘，台账有 3 条记录（D2:A, D3:A, D3:B）
        self.assertTrue((self.home / "runs" / "scan-{}.json".format(d2)).is_file())
        self.assertTrue((self.home / "runs" / "scan-{}.json".format(d3)).is_file())
        rows = ledger.load_candidates(self.home)
        self.assertEqual({(r["data_date"], r["ticker"]) for r in rows}, {(d2, "A"), (d3, "A"), (d3, "B")})
        self.assertIn("补扫", r2["summary_zh"])

    def test_stale_stock_not_reported_on_newer_date(self):
        """被冻结或停牌停在旧日期的股票，不会在更新的扫描日反复冒充新候选。"""
        members = [
            {"ticker": "STALE", "name": "Stale", "sector": "Financials"},
            {"ticker": "OK1", "name": "Ok1", "sector": "Financials"},
            {"ticker": "OK2", "name": "Ok2", "sector": "Financials"},
        ]
        _write_universe(self.home, members)
        data.save_prices(self.home, "STALE", _sharp_drop_bars(n=259))     # 停在前一天
        data.save_prices(self.home, "OK1", _quiet_bars(n=260))
        data.save_prices(self.home, "OK2", _quiet_bars(n=260))
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))

        res = scanner.run_scan(self.home, RULES)
        self.assertEqual(res["candidates"], [])
        self.assertEqual(res["skipped_stale"], 1)

    def test_single_ahead_stock_does_not_pull_market_date_forward(self):
        """只有 1 只股票偷跑到下一天时，扫描日应取大多数成分股到达的最新日期，不能漏扫全市场。"""
        members = [
            {"ticker": "AHEAD", "name": "Ahead", "sector": "Financials"},
            {"ticker": "M1", "name": "M1", "sector": "Financials"},
            {"ticker": "M2", "name": "M2", "sector": "Financials"},
            {"ticker": "M3", "name": "M3", "sector": "Financials"},
        ]
        _write_universe(self.home, members)
        data.save_prices(self.home, "AHEAD", _quiet_bars(n=261))
        data.save_prices(self.home, "M1", _v2_only_bars(n=260))
        data.save_prices(self.home, "M2", _quiet_bars(n=260))
        data.save_prices(self.home, "M3", _quiet_bars(n=260))
        data.save_prices(self.home, "SPY", _quiet_bars(n=261, base=400.0))

        res = scanner.run_scan(self.home, RULES)
        self.assertEqual(res["data_date"], _quiet_bars(n=260)[-1]["date"])
        self.assertEqual([c["ticker"] for c in res["candidates"]], ["M1"])

    def test_stale_vix_reported_as_unknown_and_missing_sector_falls_back_to_spy(self):
        members = [{"ticker": "SDA", "name": "Sharp", "sector": "Information Technology"}]
        _write_universe(self.home, members)
        data.save_prices(self.home, "SDA", _sharp_drop_bars(n=260, drop_pct=-8.0))
        data.save_prices(self.home, "SPY", make_bars([400.0] * 259 + [380.0], volume=10_000_000.0))
        # VIX 停在 2 天前，绝不能拿旧 VIX 冒充当天；XLK 缺失，应自动改用大盘 SPY 对比
        data.save_prices(self.home, "^VIX", make_bars([35.0] * 258, volume=0.0))

        res = scanner.run_scan(self.home, RULES)
        self.assertIsNone(res["market"]["vix"])
        self.assertEqual(res["market"]["vix_label"], "unknown")
        self.assertEqual(res["market"]["vix_label_zh"], "查不到")
        c = res["candidates"][0]
        self.assertEqual(c["relative"]["basis"], "benchmark")
        self.assertEqual(c["relative"]["label"], "dragged")    # SPY 跌 5%，占个股 -8% 的 62.5%

    def test_explicit_date_idempotent_and_holiday_handling(self):
        members = [{"ticker": "V2A", "name": "V2", "sector": "Financials"}]
        _write_universe(self.home, members)
        bars = _v2_only_bars(n=260)
        data.save_prices(self.home, "V2A", bars)
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))
        target = bars[-1]["date"]

        r1 = scanner.run_scan(self.home, RULES, target_date=target)
        r2 = scanner.run_scan(self.home, RULES, target_date=target)
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(len(ledger.load_candidates(self.home)), 1)   # 重复扫描同一天不重复记台账

        # 指定一个数据里没有的日期（如休市日）
        r_hol = scanner.run_scan(self.home, RULES, target_date="2026-12-25")
        self.assertTrue(r_hol["ok"])
        self.assertTrue(r_hol["market_closed"])

    def test_split_suspect_flag_attached_in_scan_and_ledger(self):
        members = [{"ticker": "SPLT", "name": "Split Corp", "sector": "Financials"}]
        _write_universe(self.home, members)
        # 3 拆 2：单日跌 33.3% 且放量
        closes = [120.0] * 259 + [80.0]
        bars = make_bars(closes, volume=2_000_000.0)
        bars[-1]["volume"] = 5_000_000.0
        data.save_prices(self.home, "SPLT", bars)
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))

        res = scanner.run_scan(self.home, RULES)
        self.assertEqual(len(res["candidates"]), 1)
        c = res["candidates"][0]
        self.assertTrue(c["needs_verification"])
        self.assertIn("拆", c["verify_reason_zh"])
        row = ledger.load_candidates(self.home)[0]
        self.assertTrue(row["needs_verification"])


class ScanReviewFixesTest(unittest.TestCase):
    """独立复查提出的问题与边界缺口回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self._env_patch = mock.patch.dict("os.environ", {"FINNHUB_API_KEY": ""})
        self._env_patch.start()

    def tearDown(self):
        self._env_patch.stop()
        self.tmp.cleanup()

    def test_rejects_partial_or_short_history_data_without_advancing_state(self):
        """大量股票不足 60 天或缺失行情时，必须判失败、绝不落盘也不推进 scan-state。"""
        members = [{"ticker": "S{}".format(i), "name": "S", "sector": "Financials"} for i in range(5)]
        _write_universe(self.home, members)
        # 情况 1：全部只有 40 天（模拟 Massive 新装超时中断），应失败且不写 scan-state
        for m in members:
            data.save_prices(self.home, m["ticker"], _quiet_bars(n=40))
        data.save_prices(self.home, "SPY", _quiet_bars(n=40, base=400.0))
        res = scanner.run_scan(self.home, RULES)
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "insufficient_coverage")
        self.assertIsNone(scanner.load_scan_state(self.home)["last_scanned_date"])
        self.assertFalse((self.home / "runs").exists())

        # 情况 2：5 只里只有 2 只有行情文件（不足名单过半），也应判失败
        tmp2 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp2.cleanup)
        h2 = Path(tmp2.name)
        _write_universe(h2, members)
        for m in members[:2]:
            data.save_prices(h2, m["ticker"], _quiet_bars(n=260))
        data.save_prices(h2, "SPY", _quiet_bars(n=260, base=400.0))
        res2 = scanner.run_scan(h2, RULES)
        self.assertFalse(res2["ok"])
        self.assertIsNone(scanner.load_scan_state(h2)["last_scanned_date"])

        # 情况 3：大名单里超过 max_failures 只滞后，应判失败（用自定义 max_failures=1 验证）
        import copy
        r_strict = copy.deepcopy(RULES)
        r_strict["data"]["max_failures"] = 1
        tmp3 = tempfile.TemporaryDirectory()
        self.addCleanup(tmp3.cleanup)
        h3 = Path(tmp3.name)
        _write_universe(h3, members)
        for m in members[:3]:
            data.save_prices(h3, m["ticker"], _quiet_bars(n=260))
        for m in members[3:]:
            data.save_prices(h3, m["ticker"], _quiet_bars(n=259))     # 2 只滞后，超过 max_failures=1
        data.save_prices(h3, "SPY", _quiet_bars(n=260, base=400.0))
        res3 = scanner.run_scan(h3, r_strict)
        self.assertFalse(res3["ok"])
        self.assertEqual(res3["reason"], "insufficient_coverage")
        self.assertIsNone(scanner.load_scan_state(h3)["last_scanned_date"])

    def test_spy_missing_middle_day_does_not_drop_catchup_or_break_streak(self):
        """SPY 中间恰好缺了一天 D2，但成分股都有 D1/D2/D3：补扫绝不能跳过 D2，连击天数也要准。"""
        members = [
            {"ticker": "A", "name": "A", "sector": "Financials"},
            {"ticker": "B", "name": "B", "sector": "Financials"},
        ]
        _write_universe(self.home, members)
        a_d1 = _quiet_bars(n=260)
        b_d1 = _quiet_bars(n=260)
        spy_d1 = _quiet_bars(n=260, base=400.0)
        data.save_prices(self.home, "A", a_d1)
        data.save_prices(self.home, "B", b_d1)
        data.save_prices(self.home, "SPY", spy_d1)
        scanner.run_scan(self.home, RULES)

        ext = make_bars([1.0] * 262)
        d2, d3 = ext[260]["date"], ext[261]["date"]
        a_c2 = a_d1[-1]["close"] * 0.92
        a_c3 = a_c2 * 0.93
        data.save_prices(self.home, "A", a_d1 + [
            {"date": d2, "open": a_c2, "high": a_c2, "low": a_c2, "close": a_c2, "volume": 5_000_000.0},
            {"date": d3, "open": a_c3, "high": a_c3, "low": a_c3, "close": a_c3, "volume": 5_000_000.0},
        ])
        b_c2 = b_d1[-1]["close"] * 1.001
        b_c3 = b_c2 * 1.001
        data.save_prices(self.home, "B", b_d1 + [
            {"date": d2, "open": b_c2, "high": b_c2, "low": b_c2, "close": b_c2, "volume": 2_000_000.0},
            {"date": d3, "open": b_c3, "high": b_c3, "low": b_c3, "close": b_c3, "volume": 2_000_000.0},
        ])
        # SPY 刻意跳过 d2，只加 d3！
        data.save_prices(self.home, "SPY", spy_d1 + [
            {"date": d3, "open": 410.0, "high": 410.0, "low": 410.0, "close": 410.0, "volume": 10_000_000.0},
        ])

        res = scanner.run_scan(self.home, RULES)
        self.assertTrue(res["ok"])
        self.assertEqual(res["scanned_dates"], [d2, d3])
        self.assertEqual(res["catchup_dates"], [d2])
        self.assertEqual([c["ticker"] for c in res["catchup_scans"][0]["candidates"]], ["A"])
        self.assertEqual(res["candidates"][0]["consecutive_days"], 2)

    def test_ledger_read_oserror_aborts_instead_of_wiping_history(self):
        """已有台账读取失败（OSError）时必须报错中止，绝不能用空内容覆写销毁历史台账。"""
        from unittest import mock
        rec1 = {"data_date": "2026-12-01", "ticker": "AAA"}
        rec2 = {"data_date": "2026-12-02", "ticker": "BBB"}
        self.assertEqual(ledger.append_candidates(self.home, [rec1]), 1)
        original = ledger.candidates_path(self.home).read_text(encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(OSError):
                ledger.append_candidates(self.home, [rec2])
            with self.assertRaises(OSError):
                ledger.load_candidates(self.home)
        self.assertEqual(ledger.candidates_path(self.home).read_text(encoding="utf-8"), original)

    def test_catchup_cap_truncates_and_notes(self):
        """超过 max_catchup_days 上限时只补扫最近上限天数并在 notes_zh 说明。"""
        members = [{"ticker": "A", "name": "A", "sector": "Financials"}]
        _write_universe(self.home, members)
        bars = _quiet_bars(n=275)
        data.save_prices(self.home, "A", bars)
        data.save_prices(self.home, "SPY", _quiet_bars(n=275, base=400.0))
        # 把上次扫描设为 15 个交易日前
        scanner.save_scan_state(self.home, {"last_scanned_date": bars[-16]["date"]})
        res = scanner.run_scan(self.home, RULES)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["scanned_dates"]), RULES["scan"]["max_catchup_days"])
        self.assertTrue(any("只补扫最近" in n for n in res["notes_zh"]))

    def test_corrupted_line_in_ledger_preserved_and_idempotent(self):
        """台账已有损坏行时，读取跳过损坏行，追加新行时保留原内容且继续去重。"""
        path = ledger.candidates_path(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"data_date": "2026-12-01", "ticker": "AAA"}\n{broken json\n', encoding="utf-8")
        rows = ledger.load_candidates(self.home)
        self.assertEqual(len(rows), 1)
        added = ledger.append_candidates(self.home, [
            {"data_date": "2026-12-01", "ticker": "AAA"},
            {"data_date": "2026-12-02", "ticker": "BBB"},
        ])
        self.assertEqual(added, 1)
        self.assertEqual(len(ledger.load_candidates(self.home)), 2)

    def test_explicit_date_does_not_modify_scan_state_and_has_consistent_fields(self):
        """显式 --date 扫描不应改写 scan-state，且返回字段与自动扫描一致（含 ledger_added_total）。"""
        members = [{"ticker": "V2A", "name": "V2", "sector": "Financials"}]
        _write_universe(self.home, members)
        bars = _v2_only_bars(n=260)
        data.save_prices(self.home, "V2A", bars)
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))
        scanner.save_scan_state(self.home, {"last_scanned_date": bars[-5]["date"]})
        res = scanner.run_scan(self.home, RULES, target_date=bars[-1]["date"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["ledger_added_total"], res["ledger_added"])
        self.assertEqual(scanner.load_scan_state(self.home)["last_scanned_date"], bars[-5]["date"])

    def test_max_deep_checks_zero_summary_not_contradictory_and_ledger_fields_complete(self):
        """细查上限为 0 且重点档有候选时，摘要不能误说'重点档没有候选'；台账带全 T8 所需字段。"""
        import copy
        r0 = copy.deepcopy(RULES)
        r0["triage"]["max_deep_checks"] = 0
        members = [{"ticker": "V2A", "name": "V2", "sector": "Financials"}]
        _write_universe(self.home, members)
        data.save_prices(self.home, "V2A", _v2_only_bars(n=260))
        data.save_prices(self.home, "SPY", _quiet_bars(n=260, base=400.0))
        res = scanner.run_scan(self.home, r0)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["focus_candidates"]), 1)
        self.assertEqual(res["deep_check_tickers"], [])
        self.assertNotIn("重点档没有候选", res["summary_zh"])
        row = ledger.load_candidates(self.home)[0]
        for key in ("pct_below_high_before_drop", "relative_basis", "benchmark_change_1d_pct", "vix_label_zh"):
            self.assertIn(key, row)


if __name__ == "__main__":
    unittest.main()
