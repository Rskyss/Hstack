"""战绩跟踪与汇总（T9）的测试：次日开盘买与 5/10/20 天对账、未到期保护、20 天内同股只算第一次、
保留/暂缓/排除三档与多维分组、按月汇总、标普外开关、update 自动补价快照。

全部用自造数据，不联网。
"""

import copy
import json
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import data, ledger, rules as rules_mod, tracker  # noqa: E402
from test_data import FakeNet, no_sleep, wiki_route, yahoo_ok  # noqa: E402
from test_engine import make_bars  # noqa: E402

RULES = rules_mod.load_rules()


def _bars_with_custom(n=60, base=100.0, overrides=None, start_day=0):
    bars = make_bars([base] * n, volume=2_000_000.0, start_day=start_day)
    for idx, fields in (overrides or {}).items():
        bars[idx].update(fields)
    return bars


def _seed_cand(home: Path, data_date: str, ticker: str, tier="focus", pattern_key="v2",
               trend="sudden", rel="own", in_universe=True):
    pats = pattern_key.split("+")
    rec = {
        "data_date": data_date,
        "ticker": ticker,
        "close": 100.0,
        "patterns": pats,
        "pattern_key": pattern_key,
        "tier": tier,
        "tier_zh": "重点档" if tier == "focus" else "参考档",
        "trend_label": trend,
        "trend_label_zh": "突然跌" if trend == "sudden" else "长期走弱",
        "relative_label": rel,
        "relative_label_zh": "自己跌" if rel == "own" else ("被拖累" if rel == "dragged" else "混合"),
        "in_universe": in_universe,
    }
    ledger.append_candidates(home, [rec])


class TrackRulesTest(unittest.TestCase):
    def test_track_has_dedupe_days_and_explained(self):
        self.assertEqual(RULES["track"]["dedupe_days"], 20)
        text = rules_mod.explain_rules(RULES)
        track_line = [l for l in text.splitlines() if l.startswith("【战绩】")][0]
        self.assertIn("20 个交易日内不重复计入", track_line)
        self.assertIn("暂缓", track_line)

    def test_validation_rejects_bad_track_dedupe_days(self):
        for bad in (-1, True, "20"):
            broken = copy.deepcopy(RULES)
            broken["track"]["dedupe_days"] = bad
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)
        dup_h = copy.deepcopy(RULES)
        dup_h["track"]["horizons_days"] = [5, 5, 20]
        with self.assertRaises(rules_mod.RulesError):
            rules_mod.validate_rules(dup_h)
        # dedupe_days == 0 时战绩讲解明确写不做去重，不出现“0 个交易日内不重复计入”
        r0 = copy.deepcopy(RULES)
        r0["track"]["dedupe_days"] = 0
        t_line = [l for l in rules_mod.explain_rules(r0).splitlines() if l.startswith("【战绩】")][0]
        self.assertIn("不做去重", t_line)
        self.assertNotIn("0 个交易日内不重复计入", t_line)


class TrackerCoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_returns_pending_groups_and_20d_dedupe(self):
        """手算核对 3 只已知收益率的股票、验证未到期不提前算、20 天同股去重与三档排雷分组。"""
        # 造 45 个交易日行情：
        # 1) AAA 在 idx=5 命中（保留）：次日(idx=6)开盘 100，第 5 天(idx=10)收 105(+5%)，第 10 天(idx=15)收 110(+10%)，第 20 天(idx=25)收 120(+20%)
        #    AAA 在 idx=10 再次命中（隔 5 个交易日 <= 20）：必须去重跳过！
        #    AAA 在 idx=30 再次命中（隔 25 个交易日 > 20）：必须计入第 2 次，但 idx=30+20=50 >= 45，所以 20 天未到期（5/10 天到期）！
        # 2) BBB 在 idx=5 命中（暂缓）：次日(idx=6)开盘 200，第 20 天(idx=25)收 180(-10%)
        # 3) CCC 在 idx=5 命中（排除，参考档，长期走弱，被拖累）：次日(idx=6)开盘 50，第 20 天(idx=25)收 45(-10%)
        # 4) SPY：idx=6 开盘 400，idx=10 收 404(+1%)，idx=15 收 408(+2%)，idx=25 收 420(+5%)，idx=31 开盘 420，idx=35 收 424.2(+1%)，idx=40 收 428.4(+2%)
        aaa = _bars_with_custom(45, 100.0, {
            6: {"open": 100.0},
            10: {"close": 105.0},
            15: {"close": 110.0},
            25: {"close": 120.0},
            31: {"open": 100.0},
            35: {"close": 102.0},   # 第 2 次命中的 5 天 +2%
            40: {"close": 104.0},   # 第 2 次命中的 10 天 +4%
        })
        bbb = _bars_with_custom(45, 200.0, {6: {"open": 200.0}, 25: {"close": 180.0}})
        ccc = _bars_with_custom(45, 50.0, {6: {"open": 50.0}, 25: {"close": 45.0}})
        spy = _bars_with_custom(45, 400.0, {
            6: {"open": 400.0}, 10: {"close": 404.0}, 15: {"close": 408.0}, 25: {"close": 420.0},
            31: {"open": 420.0}, 35: {"close": 424.2}, 40: {"close": 428.4},
        })
        for sym, bars in (("AAA", aaa), ("BBB", bbb), ("CCC", ccc), ("SPY", spy)):
            data.save_prices(self.home, sym, bars)

        d5, d10, d30 = spy[5]["date"], spy[10]["date"], spy[30]["date"]
        _seed_cand(self.home, d5, "AAA", tier="focus", pattern_key="sharp_drop+v2", trend="sudden", rel="own")
        _seed_cand(self.home, d10, "AAA", tier="focus", pattern_key="v2", trend="sudden", rel="own")       # 20 天内重复！
        _seed_cand(self.home, d30, "AAA", tier="focus", pattern_key="v2", trend="sudden", rel="own")       # 超过 20 天重新计！
        _seed_cand(self.home, d5, "BBB", tier="focus", pattern_key="v2", trend="sudden", rel="mixed")
        _seed_cand(self.home, d5, "CCC", tier="reference", pattern_key="sharp_drop", trend="long_term", rel="dragged")
        # 再塞一只标记为标普外的记录：按 single_check.count_in_track=False 应被排除在战绩外
        _seed_cand(self.home, d5, "OUTSIDE", in_universe=False)
        data.save_prices(self.home, "OUTSIDE", aaa)

        ledger.record_verdict(self.home, "AAA", d5, "after_earnings", "keep", "无硬伤", RULES)
        ledger.record_verdict(self.home, "BBB", d5, "company_news", "defer", "等事件", RULES,
                              wait_for="等裁决", wait_until="2026-12-30")
        ledger.record_verdict(self.home, "CCC", d5, "dragged_by_market", "exclude", "暴雷", RULES)
        # AAA 在 d30 不写结论，应归入 unreviewed（未排雷）

        res = tracker.run_track(self.home, RULES)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["excluded_outside_universe_count"], 1)
        self.assertEqual(res["raw_candidates_count"], 5)
        self.assertEqual(res["deduped_skipped_count"], 1)       # d10 的 AAA 被去重跳过
        self.assertEqual(res["tracked_count"], 4)               # d5: AAA/BBB/CCC + d30: AAA

        # 检查单条明细手算结果与未到期状态
        by_k = {(it["data_date"], it["ticker"]): it for it in res["items"]}
        self.assertNotIn((d10, "AAA"), by_k)
        a1 = by_k[(d5, "AAA")]
        self.assertAlmostEqual(a1["entry_price"], 100.0)
        self.assertAlmostEqual(a1["horizons"]["5"]["ret"], 0.05)
        self.assertAlmostEqual(a1["horizons"]["10"]["ret"], 0.10)
        self.assertAlmostEqual(a1["horizons"]["20"]["ret"], 0.20)
        self.assertAlmostEqual(a1["horizons"]["20"]["bench_ret"], 0.05)
        self.assertAlmostEqual(a1["horizons"]["20"]["excess_vs_bench"], 0.15)
        self.assertEqual(a1["horizons"]["20"]["status"], "settled")

        # d30 的 AAA：5/10 天已到期，20 天必须显示未到期（不提前算！）
        a2 = by_k[(d30, "AAA")]
        self.assertEqual(a2["horizons"]["5"]["status"], "settled")
        self.assertAlmostEqual(a2["horizons"]["5"]["ret"], 0.02)
        self.assertEqual(a2["horizons"]["10"]["status"], "settled")
        self.assertAlmostEqual(a2["horizons"]["10"]["ret"], 0.04)
        self.assertEqual(a2["horizons"]["20"]["status"], "pending")
        self.assertEqual(a2["horizons"]["20"]["status_zh"], "未到期")
        self.assertIsNone(a2["horizons"]["20"]["ret"])

        # 总体 20 天汇总：3 只到期（+20%, -10%, -10% -> 均值 0%, 胜率 1/3），1 只未到期，同期标普 +5%
        h20 = res["by_horizon"]["20"]
        self.assertEqual(h20["count"], 3)
        self.assertEqual(h20["pending"], 1)
        self.assertAlmostEqual(h20["mean"], 0.0)
        self.assertAlmostEqual(h20["win_rate"], 1 / 3.0)
        self.assertAlmostEqual(h20["bench_mean"], 0.05)
        self.assertAlmostEqual(h20["excess_vs_bench"], -0.05)

        # 三档排雷分组统计（保留 +20%，暂缓 -10%，排除 -10%，未排雷 0 到期 1 未到期）
        g_dec = res["groups"]["decision"]
        self.assertAlmostEqual(g_dec["keep"]["mean"], 0.20)
        self.assertAlmostEqual(g_dec["defer"]["mean"], -0.10)
        self.assertAlmostEqual(g_dec["exclude"]["mean"], -0.10)
        self.assertEqual(g_dec["unreviewed"]["count"], 0)
        self.assertEqual(g_dec["unreviewed"]["pending"], 1)

        # 两档、趋势、相对跌幅分组全部齐全
        self.assertEqual(res["groups"]["tier"]["focus"]["count"], 2)
        self.assertEqual(res["groups"]["tier"]["reference"]["count"], 1)
        self.assertAlmostEqual(res["groups"]["trend"]["sudden"]["mean"], 0.05)       # (+20% - 10%) / 2
        self.assertAlmostEqual(res["groups"]["trend"]["long_term"]["mean"], -0.10)
        self.assertAlmostEqual(res["groups"]["relative"]["own"]["mean"], 0.20)
        self.assertAlmostEqual(res["groups"]["relative"]["dragged"]["mean"], -0.10)

    def test_month_filter_applies_after_global_dedupe(self):
        """跨月连续命中时，必须先全历史去重再按月切分，不能把跨月第 2 天误算成新月首次。"""
        # 造跨越 2015-01 和 2015-02 的 40 天行情（make_bars 每月 30 天：idx=29 是 2015-01-30，idx=30 是 2015-02-01）
        bars = _bars_with_custom(60, 100.0)
        data.save_prices(self.home, "AAA", bars)
        data.save_prices(self.home, "BBB", bars)
        data.save_prices(self.home, "SPY", bars)
        d_jan = bars[28]["date"]    # 2015-01-29
        d_feb = bars[30]["date"]    # 2015-02-01（仅隔 2 个交易日）
        _seed_cand(self.home, d_jan, "AAA")
        _seed_cand(self.home, d_feb, "AAA")   # 跨月重复！不应在 2015-02 里被重新计入
        _seed_cand(self.home, d_feb, "BBB")   # 2015-02 的真正首次

        r_feb = tracker.run_track(self.home, RULES, month="2015-02")
        self.assertTrue(r_feb["ok"])
        self.assertEqual(r_feb["month"], "2015-02")
        self.assertEqual([it["ticker"] for it in r_feb["items"]], ["BBB"])
        self.assertEqual(r_feb["deduped_skipped_count"], 1)

    def test_update_refreshes_snapshots_and_preserves_after_price_file_removed(self):
        """update 成功后自动补齐快照；后续即便个股行情文件删除，已锁定的到期战绩仍不丢失。"""
        # 先跑一次模拟 update 拉下 4 只样本股和 SPY
        r_up = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                           sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertTrue(r_up["ok"])
        mmm = data.load_prices(self.home, "MMM")
        sig_date = mmm[10]["date"]
        _seed_cand(self.home, sig_date, "MMM")

        # 再次 update：应自动刷新 track-snapshots.json
        r_up2 = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                            sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertTrue(r_up2["ok"])
        self.assertTrue(tracker.snapshots_path(self.home).is_file())
        self.assertGreaterEqual(r_up2["track_refresh"]["updated"], 1)

        # 删除 MMM 行情文件（模拟日后退市或 2 年行情窗口滑出），跑 track 仍应保留已锁定的战绩！
        (self.home / "prices" / "MMM.json").unlink()
        res = tracker.run_track(self.home, RULES)
        self.assertTrue(res["ok"])
        self.assertEqual(res["by_horizon"]["20"]["count"], 1)
        expected_ret = mmm[30]["close"] / mmm[11]["open"] - 1.0
        self.assertAlmostEqual(res["items"][0]["horizons"]["20"]["ret"], expected_ret)

    def test_all_pending_and_empty_ledger_and_bad_month(self):
        # 1) 空台账
        r0 = tracker.run_track(self.home, RULES)
        self.assertTrue(r0["ok"])
        self.assertEqual(r0["tracked_count"], 0)
        self.assertIn("还没有", r0["summary_zh"])

        # 2) 刚命中最新一天（次日都还没来，全部未到期）
        bars = _bars_with_custom(30, 100.0)
        data.save_prices(self.home, "AAA", bars)
        data.save_prices(self.home, "SPY", bars)
        _seed_cand(self.home, bars[-1]["date"], "AAA")
        rp = tracker.run_track(self.home, RULES)
        self.assertTrue(rp["ok"])
        self.assertIsNone(rp["items"][0]["entry_price"])
        self.assertEqual(rp["items"][0]["horizons"]["5"]["status"], "pending")
        self.assertEqual(rp["items"][0]["horizons"]["20"]["status"], "pending")
        self.assertIn("未到期", rp["summary_zh"])

        # 3) 非法月份
        for bad in ("2026-13", "2026-00", "202612", "abc"):
            rb = tracker.run_track(self.home, RULES, month=bad)
            self.assertFalse(rb["ok"], bad)
            self.assertEqual(rb["reason"], "bad_arguments")


class TrackReviewFixesTest(unittest.TestCase):
    """T9 独立复查指出的 4 个阻塞项、4 个稳健性项与全部 7 类测试缺口回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bad_entry_open_and_bad_exit_close_marked_unavailable_not_pending(self):
        """次日 open<=0 或卖出日 close<=0 必须标 unavailable 并计入 unavailable，摘要绝不自相矛盾。"""
        # 1) 次日开盘价为 0
        aaa = _bars_with_custom(40, 100.0, {6: {"open": 0.0}})
        bbb = _bars_with_custom(40, 100.0, {25: {"close": 0.0}})
        spy = _bars_with_custom(40, 400.0)
        for s, b in (("AAA", aaa), ("BBB", bbb), ("SPY", spy)):
            data.save_prices(self.home, s, b)
        d5 = spy[5]["date"]
        _seed_cand(self.home, d5, "AAA")
        _seed_cand(self.home, d5, "BBB")
        ledger.record_verdict(self.home, "AAA", d5, "unclear", "keep", "测试", RULES)

        res = tracker.run_track(self.home, RULES)
        self.assertTrue(res["ok"])
        by_t = {it["ticker"]: it for it in res["items"]}
        self.assertEqual(by_t["AAA"]["horizons"]["5"]["status"], "unavailable")
        self.assertEqual(by_t["AAA"]["horizons"]["20"]["status"], "unavailable")
        self.assertEqual(by_t["BBB"]["horizons"]["5"]["status"], "settled")
        self.assertEqual(by_t["BBB"]["horizons"]["20"]["status"], "unavailable")

        h20 = res["by_horizon"]["20"]
        self.assertEqual(h20["count"], 0)
        self.assertEqual(h20["pending"], 0)
        self.assertEqual(h20["unavailable"], 2)
        self.assertEqual(h20["count"] + h20["pending"] + h20["unavailable"], h20["signals"])
        self.assertNotIn("全都未到期", res["summary_zh"])
        self.assertNotIn("保留 0 只未到期", res["summary_zh"])

    def test_snapshot_protection_against_truncation_missing_file_and_spy_rollout(self):
        """缺行情无快照标 unavailable；临时截断与 SPY 滑窗绝不覆盖销毁已锁定收益与基准收益。"""
        aaa = _bars_with_custom(40, 100.0, {6: {"open": 100.0}, 25: {"close": 120.0}})
        spy = _bars_with_custom(40, 400.0, {6: {"open": 400.0}, 25: {"close": 420.0}})
        data.save_prices(self.home, "AAA", aaa)
        data.save_prices(self.home, "SPY", spy)
        d5 = spy[5]["date"]
        _seed_cand(self.home, d5, "AAA")
        _seed_cand(self.home, d5, "GONE")     # 无行情文件也无快照

        # 首跑：AAA 锁定 +20%、SPY +5%；GONE 无行情无快照必须标 unavailable 而非 pending
        r1 = tracker.run_track(self.home, RULES)
        by1 = {it["ticker"]: it for it in r1["items"]}
        self.assertAlmostEqual(by1["AAA"]["horizons"]["20"]["ret"], 0.20)
        self.assertAlmostEqual(by1["AAA"]["horizons"]["20"]["bench_ret"], 0.05)
        self.assertEqual(by1["GONE"]["horizons"]["20"]["status"], "unavailable")
        self.assertEqual(by1["GONE"]["horizons"]["20"]["status_zh"], "缺少行情")

        # 场景 A：AAA 行情临时截断成 15 天（仍含 d5 但不含 d5+20），已锁定 +20% 绝不能被覆写成 pending！
        data.save_prices(self.home, "AAA", aaa[:15])
        r2 = tracker.run_track(self.home, RULES)
        by2 = {it["ticker"]: it for it in r2["items"]}
        self.assertEqual(by2["AAA"]["horizons"]["20"]["status"], "settled")
        self.assertAlmostEqual(by2["AAA"]["horizons"]["20"]["ret"], 0.20)

        # 场景 B：AAA 完整重拉（含分红同比缩放后为 +25%），但 SPY 窗口滑出前 10 天：
        # AAA 收益正常更新为 +25%，同时原锁定的 SPY +5% 不被抹成 None！
        aaa_new = _bars_with_custom(40, 100.0, {6: {"open": 100.0}, 25: {"close": 125.0}})
        data.save_prices(self.home, "AAA", aaa_new)
        data.save_prices(self.home, "SPY", spy[10:])
        r3 = tracker.run_track(self.home, RULES)
        by3 = {it["ticker"]: it for it in r3["items"]}
        self.assertAlmostEqual(by3["AAA"]["horizons"]["20"]["ret"], 0.25)
        self.assertAlmostEqual(by3["AAA"]["horizons"]["20"]["bench_ret"], 0.05)
        self.assertAlmostEqual(by3["AAA"]["horizons"]["20"]["excess_vs_bench"], 0.20)

        # 场景 C：AAA 信号日滑出 2 年窗口（行情从 idx=10 开始，不含 d5），已锁定的 +25% 依然保留！
        data.save_prices(self.home, "AAA", aaa_new[10:])
        r4 = tracker.run_track(self.home, RULES)
        by4 = {it["ticker"]: it for it in r4["items"]}
        self.assertEqual(by4["AAA"]["horizons"]["20"]["status"], "settled")
        self.assertAlmostEqual(by4["AAA"]["horizons"]["20"]["ret"], 0.25)

    def test_corrupt_snapshot_file_refused_and_never_overwritten(self):
        """track-snapshots.json 损坏或结构非法时绝不覆写清空原文件，返回 ok=False 清晰提示。"""
        p = tracker.snapshots_path(self.home)
        p.parent.mkdir(parents=True, exist_ok=True)
        for bad_text in ("{corrupt json", "[]", '{"items": "not-a-dict"}'):
            p.write_text(bad_text, encoding="utf-8")
            res = tracker.run_track(self.home, RULES)
            self.assertFalse(res["ok"], bad_text)
            self.assertEqual(res["reason"], "snapshot_corrupt")
            self.assertEqual(p.read_text(encoding="utf-8"), bad_text)

    def test_update_failure_does_not_touch_snapshots_and_refresh_error_isolated(self):
        """失败的 update 不改快照；refresh_snapshots 遇损坏快照时不破坏 update 成功本身。"""
        _seed_cand(self.home, "2026-01-20", "MMM")
        # 1) Yahoo 429 失败的 update 绝不创建快照
        r_fail = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", (429, b""))]),
                             sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertFalse(r_fail["ok"])
        self.assertFalse(tracker.snapshots_path(self.home).exists())

        # 2) 快照损坏时，成功的 update 仍返回 ok=True 并把错误写进 notes_zh
        p = tracker.snapshots_path(self.home)
        p.write_text("{corrupt", encoding="utf-8")
        r_ok = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                           sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertTrue(r_ok["ok"])
        self.assertTrue(any("战绩快照刷新失败" in n for n in r_ok["notes_zh"]))
        self.assertEqual(p.read_text(encoding="utf-8"), "{corrupt")

    def test_dedupe_boundaries_bidirectional_ticker_and_count_in_track_switch(self):
        """隔正好 20 天跳过 vs 隔 21 天计入；dedupe_days=0 不去重；BRK.B/BRK-B 双向加载；count_in_track=True 放行。"""
        bars = _bars_with_custom(60, 100.0)
        # 存成 BRK-B.json，台账里写小写 brk.b，验证双向加载和大小写兼容
        data.save_prices(self.home, "BRK-B", bars)
        data.save_prices(self.home, "SPY", bars)
        d5, d25, d26 = bars[5]["date"], bars[25]["date"], bars[26]["date"]
        _seed_cand(self.home, d5, "brk.b")
        _seed_cand(self.home, d25, "BRK.B")    # 正好隔 20 个交易日 -> 跳过
        _seed_cand(self.home, d26, "BRK.B")    # 隔 21 个交易日 -> 计入

        r = tracker.run_track(self.home, RULES)
        self.assertTrue(r["ok"])
        self.assertEqual([it["data_date"] for it in r["items"]], [d5, d26])
        self.assertEqual(r["items"][0]["horizons"]["20"]["status"], "settled")

        # dedupe_days = 0 时全部 3 条都计入
        r_zero = copy.deepcopy(RULES)
        r_zero["track"]["dedupe_days"] = 0
        rz = tracker.run_track(self.home, r_zero)
        self.assertEqual(rz["tracked_count"], 3)

        # single_check.count_in_track = True 时标普外记录放行，且 --month 下排除数按月切分
        _seed_cand(self.home, d5, "TSM", in_universe=False)
        _seed_cand(self.home, bars[35]["date"], "ASML", in_universe=False)
        r_m = tracker.run_track(self.home, RULES, month=d5[:7])
        self.assertEqual(r_m["excluded_outside_universe_count"], 1)       # 仅统计当月排除的 TSM，不含下月 ASML

        r_allow = copy.deepcopy(RULES)
        r_allow["single_check"]["count_in_track"] = True
        ra = tracker.run_track(self.home, r_allow)
        self.assertEqual(ra["excluded_outside_universe_count"], 0)
        self.assertIn("TSM", {it["ticker"] for it in ra["items"]})

    def test_malformed_ledger_fields_and_no_spy_data_date_and_summary(self):
        """畸形字段类型（list/None）不崩溃；无 SPY 时 data_date 反映个股最新行情日且摘要文案自然。"""
        aaa = _bars_with_custom(40, 100.0, {6: {"open": 100.0}, 25: {"close": 115.0}})
        data.save_prices(self.home, "AAA", aaa)
        # 刻意不写 SPY，并向台账注入 list 型 tier / None decision
        c_path = ledger.candidates_path(self.home)
        c_path.parent.mkdir(parents=True, exist_ok=True)
        c_path.write_text(json.dumps({
            "data_date": aaa[5]["date"], "ticker": "AAA",
            "tier": ["focus"], "patterns": [123], "trend_label": {"bad": 1}, "relative_label": None,
        }) + "\n", encoding="utf-8")
        v_path = ledger.verdicts_path(self.home)
        v_path.write_text(json.dumps({
            "data_date": aaa[5]["date"], "ticker": "AAA", "decision": None, "drop_type": ["bad"],
        }) + "\n", encoding="utf-8")

        res = tracker.run_track(self.home, RULES)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["data_date"], aaa[-1]["date"])     # 必须是最新行情日而非旧信号日
        self.assertNotIn(None, res["groups"]["decision"])
        self.assertNotIn("平均每次无法与标普对比", res["summary_zh"])
        self.assertIn("同期标普数据缺失", res["summary_zh"])


class SettledMonthTrackTest(unittest.TestCase):
    """T13b（方案 B）：按主周期 20 个交易日到期结算月份汇总战绩（--settled-month）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_settled_month_filters_by_primary_exit_date_and_reports_discovery_range(self):
        # 造真实美股交易日序列（2026-09-01 起 70 个交易日，跳开周末与 2026-11-26 感恩节休市）
        from datetime import timedelta
        holidays = {date(2026, 9, 7), date(2026, 11, 26)}
        days, d = [], date(2026, 9, 1)
        while len(days) < 70:
            if d.weekday() < 5 and d not in holidays:
                days.append(d.isoformat())
            d += timedelta(days=1)

        def _make_us_bars(base=100.0, overrides=None):
            out = [{"date": ds, "open": base, "high": base * 1.01, "low": base * 0.99,
                    "close": base, "volume": 2_000_000.0} for ds in days]
            for idx, fields in (overrides or {}).items():
                out[idx].update(fields)
            return out

        bars = _make_us_bars(100.0)
        spy = _make_us_bars(400.0)
        m_early, m_target, m_last = "2026-10", "2026-11", "2026-12"

        idx_early = next(i for i in range(len(bars) - 20) if bars[i + 20]["date"].startswith(m_early))
        target_indices = [i for i in range(len(bars) - 20) if bars[i + 20]["date"].startswith(m_target)]
        idx_t_first, idx_t_last = target_indices[0], target_indices[-1]
        idx_last_m = next(i for i in range(len(bars) - 20) if bars[i + 20]["date"].startswith(m_last))
        idx_pending = len(bars) - 5  # 未满 20 天，pending

        # 给 2026-11 到期的两只构造明确已知收益：AAA +10%，BBB -20%
        aaa = _make_us_bars(100.0, {idx_t_first + 1: {"open": 100.0}, idx_t_first + 20: {"close": 110.0}})
        bbb = _make_us_bars(100.0, {idx_t_last + 1: {"open": 100.0}, idx_t_last + 20: {"close": 80.0}})
        data.save_prices(self.home, "SPY", spy)
        data.save_prices(self.home, "AAA", aaa)
        data.save_prices(self.home, "BBB", bbb)
        data.save_prices(self.home, "EARLY", bars)
        data.save_prices(self.home, "LATE", bars)
        data.save_prices(self.home, "PEND", bars)

        _seed_cand(self.home, bars[idx_early]["date"], "EARLY")
        _seed_cand(self.home, bars[idx_t_first]["date"], "AAA")
        # AAA 5 天后再次命中：20 天内应被全历史去重跳过，不计入目标到期批次
        _seed_cand(self.home, bars[idx_t_first + 5]["date"], "AAA")
        _seed_cand(self.home, bars[idx_t_last]["date"], "BBB")
        _seed_cand(self.home, bars[idx_last_m]["date"], "LATE")
        _seed_cand(self.home, bars[idx_pending]["date"], "PEND")

        ledger.record_verdict(self.home, "AAA", bars[idx_t_first]["date"], "dragged_by_market", "keep", "保留", RULES)
        ledger.record_verdict(self.home, "BBB", bars[idx_t_last]["date"], "after_earnings", "exclude", "排除", RULES)

        res = tracker.run_track(self.home, RULES, settled_month=m_target)
        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["month"])
        self.assertEqual(res["settled_month"], m_target)
        self.assertEqual([it["ticker"] for it in res["items"]], ["AAA", "BBB"])
        self.assertEqual(res["tracked_count"], 2)
        self.assertEqual(res["deduped_skipped_count"], 1)
        self.assertEqual(res["raw_candidates_count"], 3)
        self.assertEqual(res["discovery_date_range"], [bars[idx_t_first]["date"], bars[idx_t_last]["date"]])
        # 2026-11 到期结算的一批，发现日应全部落在 2026-10
        self.assertTrue(res["discovery_date_range"][0].startswith("2026-10"))
        self.assertTrue(res["discovery_date_range"][1].startswith("2026-10"))
        self.assertEqual(res["by_horizon"]["20"]["count"], 2)
        self.assertEqual(res["by_horizon"]["20"]["pending"], 0)
        self.assertAlmostEqual(res["by_horizon"]["20"]["mean"], -0.05)  # (+10% - 20%) / 2 = -5%
        self.assertAlmostEqual(res["groups"]["decision"]["keep"]["mean"], 0.10)
        self.assertAlmostEqual(res["groups"]["decision"]["exclude"]["mean"], -0.20)
        self.assertIn("2026-11 到期结算批次", res["summary_zh"])
        self.assertIn(bars[idx_t_first]["date"], res["summary_zh"])
        self.assertIn(bars[idx_t_last]["date"], res["summary_zh"])
        # 2026-11 已走完（数据走到了 2026-12），不应误报“尚未结束”
        self.assertNotIn("尚未结束", res["summary_zh"])

        # 无记录的未来到期月返回空批次和清晰提示
        res_empty = tracker.run_track(self.home, RULES, settled_month="2099-12")
        self.assertTrue(res_empty["ok"])
        self.assertEqual(res_empty["tracked_count"], 0)
        self.assertIsNone(res_empty["discovery_date_range"])
        self.assertIn("2099-12 到期结算批次", res_empty["summary_zh"])

        # 目标到期月是数据所在未完的 2026-12，摘要应提醒尚未结束
        res_partial = tracker.run_track(self.home, RULES, settled_month=m_last)
        self.assertTrue(res_partial["ok"])
        self.assertEqual(res_partial["tracked_count"], 1)
        self.assertEqual([it["ticker"] for it in res_partial["items"]], ["LATE"])
        self.assertIn("尚未结束", res_partial["summary_zh"])

        # --month 和 --settled-month 互斥
        r_both = tracker.run_track(self.home, RULES, month=m_early, settled_month=m_target)
        self.assertFalse(r_both["ok"])
        self.assertEqual(r_both["reason"], "bad_arguments")

        # 规则讲解同步说明按到期结算月汇总
        self.assertIn("到期结算", rules_mod.explain_rules(RULES))

    def test_settled_month_excludes_unavailable_both_kinds_and_handles_month_end_holidays(self):
        """T13b 复查阻塞项 1/2：次日开盘价异常与卖出日收盘价异常统一归 unsettled；月末遇美股节假日不误报未结束。"""
        from datetime import timedelta
        holidays = {date(2026, 9, 7), date(2026, 11, 26)}
        days, d = [], date(2026, 9, 1)
        while len(days) < 70:
            if d.weekday() < 5 and d not in holidays:
                days.append(d.isoformat())
            d += timedelta(days=1)

        def _make(overrides=None):
            out = [{"date": ds, "open": 100.0, "high": 101.0, "low": 99.0,
                    "close": 100.0, "volume": 2_000_000.0} for ds in days]
            for idx, fields in (overrides or {}).items():
                out[idx].update(fields)
            return out

        idx_oct = next(i for i in range(len(days) - 20) if days[i + 20].startswith("2026-11"))
        # 同日发现 3 只：BAD_OPEN 次日开盘价 0；BAD_EXIT 第 20 天收盘价 0；GOOD 正常 +10%
        data.save_prices(self.home, "SPY", _make())
        data.save_prices(self.home, "BAD_OPEN", _make({idx_oct + 1: {"open": 0.0}}))
        data.save_prices(self.home, "BAD_EXIT", _make({idx_oct + 20: {"close": 0.0}}))
        data.save_prices(self.home, "GOOD", _make({idx_oct + 1: {"open": 100.0}, idx_oct + 20: {"close": 110.0}}))
        for sym in ("BAD_OPEN", "BAD_EXIT", "GOOD"):
            _seed_cand(self.home, days[idx_oct], sym)

        # --settled-month 2026-11 只应纳入真正 settled 的 GOOD，两类异常统一排除不分裂
        r_sm = tracker.run_track(self.home, RULES, settled_month="2026-11")
        self.assertTrue(r_sm["ok"])
        self.assertEqual([it["ticker"] for it in r_sm["items"]], ["GOOD"])
        self.assertEqual(r_sm["tracked_count"], 1)
        self.assertEqual(r_sm["by_horizon"]["20"]["unavailable"], 0)

        # 全量 track 的 groups.settled_month 中，两类价格异常统一归入 unsettled
        r_all = tracker.run_track(self.home, RULES)
        self.assertEqual(r_all["groups"]["settled_month"]["2026-11"]["signals"], 1)
        self.assertEqual(r_all["groups"]["settled_month"]["unsettled"]["signals"], 2)

        # 退市/删除 GOOD 行情文件后，凭已锁定快照跑 --settled-month 仍能准确统计
        (self.home / "prices" / "GOOD.json").unlink()
        r_delisted = tracker.run_track(self.home, RULES, settled_month="2026-11")
        self.assertTrue(r_delisted["ok"])
        self.assertEqual([it["ticker"] for it in r_delisted["items"]], ["GOOD"])
        self.assertAlmostEqual(r_delisted["by_horizon"]["20"]["mean"], 0.10)

        # 跨月连击：10 月底首中（11 月到期）后，11 月初再中（20 天内去重）不进入 12 月到期批次
        idx_oct_end = [i for i in range(len(days) - 20) if days[i + 20].startswith("2026-11")][-1]
        data.save_prices(self.home, "CROSS", _make({idx_oct_end + 1: {"open": 100.0}, idx_oct_end + 20: {"close": 105.0}}))
        _seed_cand(self.home, days[idx_oct_end], "CROSS")
        _seed_cand(self.home, days[idx_oct_end + 2], "CROSS")  # 2 天后在 11 月初再中，应被去重
        r_nov = tracker.run_track(self.home, RULES, settled_month="2026-11")
        r_dec = tracker.run_track(self.home, RULES, settled_month="2026-12")
        self.assertIn("CROSS", {it["ticker"] for it in r_nov["items"]})
        self.assertEqual(r_nov["deduped_skipped_count"], 1)
        self.assertEqual(r_dec["tracked_count"], 0)

        # 阻塞项 2：月末遇美股法定节假日（2024-03-29 耶稣受难日、2027-05-31 阵亡将士纪念日、2029-03-30 耶稣受难日）不误报未结束
        self.assertFalse(tracker._month_is_incomplete("2024-03", "2024-03-28"))
        self.assertFalse(tracker._month_is_incomplete("2027-05", "2027-05-28"))
        self.assertFalse(tracker._month_is_incomplete("2029-03", "2029-03-29"))
        # 真正没走到月末交易日时仍应报未结束
        self.assertTrue(tracker._month_is_incomplete("2027-05", "2027-05-27"))
        self.assertTrue(tracker._month_is_incomplete("2026-12", "2026-12-04"))


if __name__ == "__main__":
    unittest.main()
