"""历史验证的测试：全部用自造数据，结果可以手算。"""

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

from hunterlib import backtest, data, engine, rules as rules_mod  # noqa: E402

RULES = rules_mod.load_rules()


def day(i):
    y, rem = 2010 + i // 360, i % 360
    return "{:04d}-{:02d}-{:02d}".format(y, 1 + rem // 30, 1 + rem % 30)


def synth(rng, n, crash_rate=0.04):
    price = rng.uniform(15, 300)
    base_vol = rng.choice([200_000, 3_000_000, 20_000_000])
    bars = []
    for i in range(n):
        move = rng.gauss(0.0004, 0.018)
        if rng.random() < crash_rate:
            move = rng.uniform(-0.12, -0.03)
        opn = price * (1 + rng.gauss(0, 0.005))
        price = max(1.0, price * (1 + move))
        vol = base_vol * rng.uniform(0.6, 1.4) * (rng.uniform(1.2, 4.0) if move < -0.03 else 1.0)
        bars.append({"date": day(i), "open": opn, "high": max(opn, price) * 1.005,
                     "low": min(opn, price) * 0.995, "close": price, "volume": vol})
    return bars


def flat(n, price=100.0, vol=1_000_000.0):
    return [{"date": day(i), "open": price, "high": price, "low": price, "close": price, "volume": vol}
            for i in range(n)]


class SeriesParityTest(unittest.TestCase):
    """逐日算出来的指标，必须和计算部分对截至那天的数据算出的一模一样。"""

    def test_indicator_series_match_engine(self):
        rng = random.Random(7)
        for _ in range(40):
            bars = synth(rng, rng.randint(80, 320))
            s = backtest.indicator_series(bars, RULES)
            for i in rng.sample(range(RULES["min_history_days"] - 1, len(bars)), 15):
                m = engine.measure("T", bars[: i + 1], RULES)
                for key in ("change_1d_pct", "change_3d_pct", "change_10d_pct", "rsi14",
                            "volume_ratio", "avg_dollar_volume"):
                    self.assertAlmostEqual(s[key][i], m[key], places=8, msg="{} 第 {} 天".format(key, i))

    def test_signals_match_engine_evaluate_every_day(self):
        rng = random.Random(11)
        bench = synth(rng, 400, crash_rate=0.01)
        sector = synth(rng, 400, crash_rate=0.02)
        total = 0
        for _ in range(25):
            bars = synth(rng, rng.randint(150, 400))
            got = {s["i"]: s for s in backtest.find_signals(bars, RULES, bench, sector, dedupe_days=0)}
            for i in range(len(bars)):
                c = engine.evaluate("T", bars[: i + 1], RULES, benchmark_bars=bench, sector_bars=sector)
                if c is None:
                    self.assertNotIn(i, got, "第 {} 天：计算部分说不是候选".format(i))
                    continue
                total += 1
                self.assertIn(i, got, "第 {} 天：计算部分说是候选".format(i))
                self.assertEqual(got[i]["patterns"], c["patterns"])
                self.assertEqual(got[i]["trend"], c["trend"]["label"])
                self.assertEqual(got[i]["relative"], c["relative"]["label"])
        self.assertGreater(total, 100, "样本里的候选太少，对照没有意义")


class SignalRulesTest(unittest.TestCase):
    def crash_bars(self, n=120, crash_days=(100,)):
        bars = flat(n, vol=1_000_000.0)
        price = 100.0
        for i in range(n):
            if i in crash_days:
                price *= 0.90
            bars[i].update(open=price, high=price, low=price, close=price,
                           volume=3_000_000.0 if i in crash_days else 1_000_000.0)
        return bars

    def test_dedupe_within_20_trading_days(self):
        bars = self.crash_bars(crash_days=(70, 75, 95))
        idx = [s["i"] for s in backtest.find_signals(bars, RULES, None, None)]
        self.assertEqual(idx, [70, 95])     # 75 落在 70 之后 20 天内，不重复计入

    def test_returns_use_next_open_and_hth_close(self):
        bars = self.crash_bars(n=130, crash_days=(100,))
        bars[101]["open"] = 80.0             # 次日开盘
        bars[105]["close"] = 88.0            # 第 5 个交易日收盘（101..105）
        sig = backtest.find_signals(bars, RULES, None, None)[0]
        out = backtest.outcomes(sig, bars, None, RULES)
        self.assertAlmostEqual(out[5]["ret"], 88.0 / 80.0 - 1)
        self.assertIsNotNone(out[20]["ret"])

    def test_incomplete_horizon_is_none(self):
        bars = self.crash_bars(n=110, crash_days=(100,))
        sig = backtest.find_signals(bars, RULES, None, None)[0]
        out = backtest.outcomes(sig, bars, None, RULES)
        self.assertIsNotNone(out[5]["ret"])
        self.assertIsNone(out[20]["ret"])


class ReviewFixesBacktestTest(unittest.TestCase):
    """独立复查（2026-12-07）提出的历史验证问题。"""

    def crash_bars(self, n=130, crash_days=(100,)):
        return SignalRulesTest.crash_bars(self, n=n, crash_days=crash_days)

    def test_dedupe_boundary_day_20_blocked_day_21_allowed(self):
        bars = self.crash_bars(crash_days=(70, 90, 91))
        self.assertEqual([s["i"] for s in backtest.find_signals(bars, RULES, None, None)], [70, 91])

    def test_benchmark_aligned_by_date_not_by_position(self):
        bars = self.crash_bars(n=130, crash_days=(100,))
        bench = flat(130, 200.0)
        del bars[102]                                     # 个股缺一天，第 5 个交易日顺延到 day(106)
        bench[106]["close"] = 220.0                       # 按日期对齐应读到这里：+10%
        bench[105]["close"] = 999.0                       # 按位置对齐会错读到这里
        sig = backtest.find_signals(bars, RULES, None, None)[0]
        out = backtest.outcomes(sig, bars, bench, RULES)
        self.assertEqual(bars[sig["i"] + 5]["date"], day(106))
        self.assertAlmostEqual(out[5]["bench_ret"], 0.10)

    def test_benchmark_zero_open_does_not_crash(self):
        bars = self.crash_bars(n=130, crash_days=(100,))
        bench = flat(130, 200.0)
        bench[101]["open"] = 0.0
        sig = backtest.find_signals(bars, RULES, None, None)[0]
        self.assertIsNone(backtest.outcomes(sig, bars, bench, RULES)[5]["bench_ret"])

    def test_summary_numbers(self):
        rows = [{"out": {20: {"ret": 0.10, "bench_ret": 0.02, "base_ret": 0.01}}},
                {"out": {20: {"ret": -0.04, "bench_ret": 0.01, "base_ret": 0.00}}},
                {"out": {20: {"ret": None, "bench_ret": None, "base_ret": None}}}]
        st = backtest.summarize(rows, 20)
        self.assertEqual(st["count"], 2)
        self.assertAlmostEqual(st["mean"], 0.03)
        self.assertAlmostEqual(st["bench_mean"], 0.015)
        self.assertAlmostEqual(st["excess_vs_bench"], 0.015)     # (0.08 + -0.05) / 2
        self.assertAlmostEqual(st["beat_bench_rate"], 0.5)
        self.assertAlmostEqual(st["excess_vs_universe"], 0.025)  # (0.09 + -0.04) / 2

    def make_home(self, tmp, n=400, bench_bear=False):
        rng = random.Random(5)
        home = Path(tmp)
        members = []
        for k in range(8):
            t = "S{}".format(k)
            members.append({"ticker": t, "name": t, "sector": "Information Technology"})
            data.save_prices(home, t, synth(rng, n), folder="history")
        spy = flat(n, 100.0)
        if bench_bear:
            for i in range(250, 320):
                for f in ("open", "high", "low", "close"):
                    spy[i][f] = 75.0
        data.save_prices(home, "SPY", spy, folder="history")
        data._write_json_atomic(home / "universe.json", {"updated": "2026-12-07", "source": "t", "members": members})
        return home

    def test_report_follows_rules_horizons_and_clear_wording(self):
        custom = json.loads(json.dumps(RULES))
        custom["track"]["horizons_days"] = [3, 7, 15]
        custom["track"]["primary_horizon_days"] = 15
        with tempfile.TemporaryDirectory() as tmp:
            r = backtest.run_backtest(self.make_home(tmp), custom, folder="history")
            report = Path(r["report_path"]).read_text(encoding="utf-8")
            self.assertIn("第 3、7、15 个交易日", report)
            self.assertNotIn("第 5、10、20 个交易日", report)
            self.assertIn("下一个交易日（次日）开盘买入", report)
            self.assertIn("买入当天算第 1 天", report)
            for needle in ("GICS", "XLC", "跑"):
                self.assertIn(needle, report)
            self.assertNotIn("比标普多 -", r["headline"])

    def test_short_data_warning_is_inside_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = self.make_home(tmp)
            r = backtest.run_backtest(home, RULES, folder="history",
                                      warnings=["没有 10 年历史数据，改用每天扫描的 2 年数据"])
            report = Path(r["report_path"]).read_text(encoding="utf-8")
            self.assertLess(report.index("改用每天扫描的 2 年数据"), report.index("## 一句话结论"))
            self.assertLess(report.index("幸存者偏差"), report.index("## 一句话结论"))   # 开头就提醒偏乐观

    def test_bear_market_segments_listed_one_by_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = backtest.run_backtest(self.make_home(tmp, bench_bear=True), RULES, folder="history")
            report = Path(r["report_path"]).read_text(encoding="utf-8")
            self.assertIn("## 熊市分段", report)
            self.assertIn("{} 至 {}".format(day(250), day(319)), report)

    def test_nearby_bear_segments_are_merged(self):
        spy = flat(400, 100.0)
        for i in list(range(250, 260)) + list(range(270, 280)) + list(range(330, 340)):
            spy[i]["close"] = 75.0
        segs = backtest.bear_segments(spy, RULES)
        self.assertEqual(segs, [[day(250), day(279)], [day(330), day(339)]])   # 相隔不到 20 天的合并

    def test_dedupe_setting_lives_in_both_backtest_and_track_sections(self):
        self.assertIn("dedupe_days", RULES["backtest"])
        self.assertEqual(RULES["track"]["dedupe_days"], 20)

    def test_years_run_does_not_overwrite_full_report(self):
        """云端实跑发现：只看最近 N 年的报告和完整报告同名，把完整报告覆盖了。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = self.make_home(tmp)
            full = backtest.run_backtest(home, RULES, folder="history")
            part = backtest.run_backtest(home, RULES, folder="history", years=0.5)
            self.assertNotEqual(full["report_path"], part["report_path"])
            self.assertTrue(Path(full["report_path"]).is_file())
            self.assertIn("0.5y", Path(part["report_path"]).name)

    def test_run_backtest_rejects_invalid_years_directly(self):
        """直接调用模块函数 run_backtest 时也必须拦截 nan / inf / 非正数。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = self.make_home(tmp)
            for bad in (float("nan"), float("inf"), float("-inf"), 0, -2.5, True):
                with self.assertRaises(ValueError, msg=repr(bad)):
                    backtest.run_backtest(home, RULES, folder="history", years=bad)

    def test_daily_data_report_does_not_overwrite_full_report(self):
        """复核发现：用每天扫描的数据（prices）跑的报告和完整 10 年报告同名，同样会覆盖。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = self.make_home(tmp)
            for t in ["S{}".format(k) for k in range(8)] + ["SPY"]:
                data.save_prices(home, t, data.load_prices(home, t, "history"), folder="prices")
            full = backtest.run_backtest(home, RULES, folder="history")
            daily = backtest.run_backtest(home, RULES, folder="prices")
            daily5 = backtest.run_backtest(home, RULES, folder="prices", years=0.5)
            names = {Path(r["report_path"]).name for r in (full, daily, daily5)}
            self.assertEqual(len(names), 3)
            self.assertIn("-daily", Path(daily["report_path"]).name)
            self.assertIn("-daily-0.5y", Path(daily5["report_path"]).name)

    def test_years_limits_period(self):
        with tempfile.TemporaryDirectory() as tmp:
            r = backtest.run_backtest(self.make_home(tmp), RULES, folder="history", years=0.5)
            self.assertLessEqual(r["years"], 0.6)


class BaselineAndRegimeTest(unittest.TestCase):
    def test_universe_average_baseline(self):
        a = flat(30, 100.0)
        b = flat(30, 50.0)
        a[11]["open"], a[15]["close"] = 100.0, 110.0      # +10%
        b[11]["open"], b[15]["close"] = 50.0, 45.0        # -10%
        base = backtest.universe_baseline({"A": a, "B": b}, horizons=[5])
        self.assertAlmostEqual(base[5][day(10)], 0.0)

    def test_regime_by_benchmark_drawdown(self):
        spy = flat(300, 100.0)
        for i in range(260, 300):
            spy[i]["close"] = 75.0                          # 从高点回撤 25%
        spy[200]["close"] = 88.0                            # 回撤 12%
        self.assertEqual(backtest.regime(spy, 280, RULES), "bear")
        self.assertEqual(backtest.regime(spy, 200, RULES), "correction")
        self.assertEqual(backtest.regime(spy, 100, RULES), "normal")


class StatsTest(unittest.TestCase):
    def test_group_stats(self):
        st = backtest.stats([0.1, -0.05, 0.02, 0.03, -0.2])
        self.assertEqual(st["count"], 5)
        self.assertAlmostEqual(st["mean"], -0.02)
        self.assertAlmostEqual(st["median"], 0.02)
        self.assertAlmostEqual(st["win_rate"], 0.6)
        self.assertAlmostEqual(st["worst"], -0.2)

    def test_empty_stats(self):
        self.assertEqual(backtest.stats([])["count"], 0)


class EndToEndTest(unittest.TestCase):
    def test_report_written_with_limits_section(self):
        rng = random.Random(3)
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            members = []
            for k in range(12):
                t = "S{}".format(k)
                members.append({"ticker": t, "name": t, "sector": "Information Technology"})
                data.save_prices(home, t, synth(rng, 400), folder="history")
            data.save_prices(home, "SPY", synth(rng, 400, crash_rate=0.005), folder="history")
            data.save_prices(home, "XLK", synth(rng, 400, crash_rate=0.01), folder="history")
            data._write_json_atomic(home / "universe.json",
                                    {"updated": "2026-12-07", "source": "test", "members": members})
            r = backtest.run_backtest(home, RULES, folder="history")
            self.assertTrue(r["ok"], r)
            self.assertGreater(r["signals"], 0)
            self.assertIn("20", r["headline"])
            report = Path(r["report_path"]).read_text(encoding="utf-8")
            for needle in ("历史验证", "局限", "幸存者偏差", "排雷", "交易成本", "急跌型", "突然跌",
                           "被拖累", "恐慌指数", "熊市", "不构成买卖建议"):
                self.assertIn(needle, report)


if __name__ == "__main__":
    unittest.main()
