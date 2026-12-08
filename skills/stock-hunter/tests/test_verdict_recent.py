"""排雷结论留底与最近猎物（T8）的测试：写入三档结论、暂缓必填校验、覆盖并留痕、错类型拒绝、合并查询。

全部使用自造数据，不联网。
"""

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import data, ledger, rules as rules_mod  # noqa: E402
from test_engine import make_bars  # noqa: E402

RULES = rules_mod.load_rules()


def _seed_candidate(home: Path, data_date: str, ticker: str, tier="focus", rank=1):
    rec = {
        "data_date": data_date,
        "ticker": ticker,
        "name": ticker + " Corp",
        "sector": "Information Technology",
        "sector_zh": "信息技术",
        "sector_etf": "XLK",
        "close": 100.0,
        "change_1d_pct": -6.0,
        "change_3d_pct": -8.5,
        "change_10d_pct": -12.0,
        "rsi14": 33.0,
        "volume_ratio": 2.0,
        "patterns": ["sharp_drop", "v2"] if tier == "focus" else ["sharp_drop"],
        "pattern_key": "sharp_drop+v2" if tier == "focus" else "sharp_drop",
        "pattern_names_zh": ["急跌型", "v2 型"] if tier == "focus" else ["急跌型"],
        "tier": tier,
        "tier_zh": "重点档" if tier == "focus" else "参考档",
        "deep_check": tier == "focus",
        "triage_rank": rank,
        "consecutive_days": 1,
        "trend_label": "sudden",
        "trend_label_zh": "突然跌",
        "relative_label": "own",
        "relative_label_zh": "自己跌",
        "needs_verification": False,
        "verify_reason_zh": "",
    }
    ledger.append_candidates(home, [rec])


class VerdictRulesTest(unittest.TestCase):
    def test_rules_have_three_verdict_decisions_and_explain_them(self):
        self.assertIn("verdict_decisions", RULES)
        self.assertEqual(set(RULES["verdict_decisions"].keys()), {"keep", "defer", "exclude"})
        text = rules_mod.explain_rules(RULES)
        for needle in ("排雷结论", "保留", "暂缓", "排除", "在等什么事"):
            self.assertIn(needle, text)

    def test_validation_rejects_broken_verdict_decisions_or_drop_types(self):
        for mutate in (
            lambda r: r["verdict_decisions"].pop("defer"),
            lambda r: r["verdict_decisions"].__setitem__("keep", ""),
            lambda r: r["verdict_decisions"].__setitem__("extra", "多余档"),
            lambda r: r["verdict_decisions"].__setitem__("defer", "保留"),
            lambda r: r.__setitem__("drop_types", {}),
            lambda r: r["drop_types"].__setitem__("unclear", "财报后被砸"),
        ):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)


class VerdictLedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_record_verdict_keep_defer_exclude_and_chinese_aliases(self):
        _seed_candidate(self.home, "2026-12-04", "ORCL")
        _seed_candidate(self.home, "2026-12-04", "INTU")
        _seed_candidate(self.home, "2026-12-04", "HRL")

        # 1) 保留（英文键）
        r1 = ledger.record_verdict(
            self.home, "orcl", "2026-12-04", "after_earnings", "keep", "利润超预期，无硬伤", RULES)
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["ticker"], "ORCL")
        self.assertEqual(r1["verdict"]["decision"], "keep")
        self.assertEqual(r1["verdict"]["decision_zh"], "保留")
        self.assertEqual(r1["verdict"]["drop_type"], "after_earnings")
        self.assertEqual(r1["verdict"]["drop_type_zh"], "财报后被砸")
        self.assertTrue(r1["matched_candidate"])
        self.assertFalse(r1["is_override"])
        self.assertEqual(r1["verdict"]["revision"], 1)

        # 2) 暂缓（中文别名 + 必填 wait_for / wait_until）
        r2 = ledger.record_verdict(
            self.home, "INTU", "2026-12-04", "财报后被砸", "暂缓",
            "指引略下调但主业稳健", RULES, wait_for="等下一季增速验证", wait_until="2027-02-20")
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["verdict"]["decision"], "defer")
        self.assertEqual(r2["verdict"]["decision_zh"], "暂缓")
        self.assertEqual(r2["verdict"]["wait_for"], "等下一季增速验证")
        self.assertEqual(r2["verdict"]["wait_until"], "2027-02-20")

        # 3) 排除
        r3 = ledger.record_verdict(
            self.home, "HRL", "2026-12-04", "company_news", "exclude", "商誉减值且展望明显下调", RULES)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["verdict"]["decision"], "exclude")

    def test_defer_requires_wait_for_and_wait_until(self):
        _seed_candidate(self.home, "2026-12-04", "ORCL")
        # 缺 wait_for
        r_no_for = ledger.record_verdict(
            self.home, "ORCL", "2026-12-04", "after_earnings", "defer", "观望一下", RULES,
            wait_for="", wait_until="2026-12-14")
        self.assertFalse(r_no_for["ok"])
        self.assertEqual(r_no_for["reason"], "bad_arguments")
        self.assertIn("在等什么事", r_no_for["summary_zh"])

        # 缺 wait_until
        r_no_until = ledger.record_verdict(
            self.home, "ORCL", "2026-12-04", "after_earnings", "defer", "观望一下", RULES,
            wait_for="等 12-14 财报", wait_until="   ")
        self.assertFalse(r_no_until["ok"])
        self.assertEqual(r_no_until["reason"], "bad_arguments")
        self.assertIn("大约哪天", r_no_until["summary_zh"])
        # 校验失败绝不写入 verdicts.jsonl
        self.assertEqual(ledger.load_verdicts(self.home), [])

    def test_invalid_drop_type_decision_or_empty_reason_rejected(self):
        for kwargs in (
            dict(drop_type="bad_type", decision="keep", reason="ok"),
            dict(drop_type="after_earnings", decision="buy_now", reason="ok"),
            dict(drop_type="after_earnings", decision="keep", reason="   "),
            dict(drop_type="after_earnings", decision="keep", reason="ok", data_date="2026/12/04"),
        ):
            d = kwargs.pop("data_date", "2026-12-04")
            r = ledger.record_verdict(self.home, "ORCL", d, rules=RULES, **kwargs)
            self.assertFalse(r["ok"], kwargs)
            self.assertEqual(r["reason"], "bad_arguments")
        self.assertEqual(ledger.load_verdicts(self.home), [])

    def test_override_same_ticker_and_date_preserves_audit_trail(self):
        """同一只同一天再写结论：最新结论生效（覆盖），同时 verdicts.jsonl 保留历史修订留痕。"""
        _seed_candidate(self.home, "2026-12-04", "ORCL")
        r1 = ledger.record_verdict(
            self.home, "ORCL", "2026-12-04", "unclear", "defer", "原因未明先等财报", RULES,
            wait_for="等 Q2 财报", wait_until="2026-12-14")
        self.assertEqual(r1["verdict"]["revision"], 1)

        r2 = ledger.record_verdict(
            self.home, "ORCL", "2026-12-04", "company_news", "exclude", "查到重大负面传闻", RULES)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["is_override"])
        self.assertEqual(r2["verdict"]["revision"], 2)
        self.assertEqual(r2["verdict"]["decision"], "exclude")
        self.assertEqual(r2["previous"]["decision"], "defer")
        self.assertEqual(r2["previous"]["revision"], 1)
        self.assertEqual(r2["verdict"]["supersedes"]["decision"], "defer")

        # 台账保留了 2 条完整历史行（只追加不删改）
        raw_rows = ledger.load_verdicts(self.home)
        self.assertEqual(len(raw_rows), 2)
        self.assertEqual([x["revision"] for x in raw_rows], [1, 2])
        latest = ledger.latest_verdicts_map(raw_rows)
        self.assertEqual(latest[("2026-12-04", "ORCL")]["decision"], "exclude")

    def test_verdict_read_oserror_does_not_wipe_file(self):
        _seed_candidate(self.home, "2026-12-04", "ORCL")
        ledger.record_verdict(self.home, "ORCL", "2026-12-04", "unclear", "keep", "首次记录", RULES)
        orig = ledger.verdicts_path(self.home).read_text(encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            with self.assertRaises(OSError):
                ledger.record_verdict(self.home, "INTU", "2026-12-04", "unclear", "keep", "第二条", RULES)
        self.assertEqual(ledger.verdicts_path(self.home).read_text(encoding="utf-8"), orig)

    def test_recent_merges_candidates_and_verdicts_by_trading_day_window(self):
        """最近 N 个交易日合并输出：有结论带最新结论，无结论显式标'未排雷'，超窗老候选不混入。"""
        # 造 10 个交易日的 SPY，最后 5 天是 bars[-5:]
        spy = make_bars([400.0] * 10, volume=10_000_000.0)
        data.save_prices(self.home, "SPY", spy)
        dates = [b["date"] for b in spy]
        old_d = dates[1]       # 8 天前（在 5 日窗口之外）
        d_prev = dates[-3]     # 窗口内较早一天
        d_last = dates[-1]     # 最新交易日

        _seed_candidate(self.home, old_d, "OLD")
        _seed_candidate(self.home, d_prev, "ORCL", tier="focus", rank=1)
        _seed_candidate(self.home, d_last, "INTU", tier="focus", rank=1)
        _seed_candidate(self.home, d_last, "HRL", tier="reference", rank=2)

        # 给 ORCL 写两次（覆盖留痕）、给 INTU 写暂缓、HRL 不写（应显示未排雷）
        ledger.record_verdict(self.home, "ORCL", d_prev, "unclear", "keep", "初判保留", RULES)
        ledger.record_verdict(self.home, "ORCL", d_prev, "after_earnings", "exclude", "复核发现指引下调", RULES)
        ledger.record_verdict(self.home, "INTU", d_last, "after_earnings", "defer", "等验证", RULES,
                              wait_for="等下季业绩", wait_until="2027-02")
        # 再给一只不在候选里的股票写一条单只细查结论
        ledger.record_verdict(self.home, "AAPL", d_last, "dragged_by_market", "keep", "单独体检无硬伤", RULES)

        res = ledger.get_recent(self.home, RULES, days=5)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["data_date"], d_last)
        self.assertEqual(res["window_dates"], dates[-5:])
        self.assertEqual(res["window_source"], "benchmark")
        # OLD 超出最近 5 个交易日窗口，不应出现；顺序按日期降序、同日按 rank 升序
        self.assertEqual([(it["data_date"], it["ticker"]) for it in res["items"]],
                         [(d_last, "INTU"), (d_last, "HRL"), (d_prev, "ORCL")])
        by_k = {(it["data_date"], it["ticker"]): it for it in res["items"]}

        # INTU：暂缓
        self.assertEqual(by_k[(d_last, "INTU")]["verdict_status"], "reviewed")
        self.assertEqual(by_k[(d_last, "INTU")]["verdict"]["decision"], "defer")
        self.assertEqual(by_k[(d_last, "INTU")]["verdict"]["wait_for"], "等下季业绩")

        # HRL：未排雷
        self.assertEqual(by_k[(d_last, "HRL")]["verdict_status"], "unreviewed")
        self.assertEqual(by_k[(d_last, "HRL")]["verdict_status_zh"], "未排雷")
        self.assertIsNone(by_k[(d_last, "HRL")]["verdict"])

        # ORCL：取最新覆盖版（exclude，revision=2）
        self.assertEqual(by_k[(d_prev, "ORCL")]["verdict"]["decision"], "exclude")
        self.assertEqual(by_k[(d_prev, "ORCL")]["verdict"]["revision"], 2)
        self.assertEqual(by_k[(d_prev, "ORCL")]["verdict_history_count"], 2)

        # 非候选的单独结论放进 standalone_verdicts，不污染候选计数
        self.assertEqual(len(res["standalone_verdicts"]), 1)
        self.assertEqual(res["standalone_verdicts"][0]["ticker"], "AAPL")
        self.assertEqual(res["counts"]["total"], 3)
        self.assertEqual(res["counts"]["unreviewed"], 1)
        self.assertEqual(res["counts"]["defer"], 1)
        self.assertEqual(res["counts"]["exclude"], 1)

    def test_recent_empty_ledger_returns_clean_summary(self):
        res = ledger.get_recent(self.home, RULES, days=5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["items"], [])
        self.assertIn("没有", res["summary_zh"])


class VerdictRecentReviewFixesTest(unittest.TestCase):
    """T8 独立复查指出的阻塞项、稳健性项与边界缺口回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_spy_lagging_or_missing_middle_day_never_hides_recent_candidates(self):
        """SPY 滞后于最新候选日、或中间缺一天时，recent 绝不能静默吞掉候选和排雷结论。"""
        spy = make_bars([400.0] * 6, volume=10_000_000.0)
        # 删除倒数第 2 天（模拟 SPY 中间缺日），并让台账有比 SPY 更新的一天
        d_gap = spy[-2]["date"]
        spy_with_gap = spy[:-2] + [spy[-1]]
        data.save_prices(self.home, "SPY", spy_with_gap)
        d_newer = make_bars([400.0] * 7)[-1]["date"]

        _seed_candidate(self.home, d_gap, "GAP")
        _seed_candidate(self.home, d_newer, "NEW")
        ledger.record_verdict(self.home, "NEW", d_newer, "after_earnings", "keep", "无硬伤", RULES)

        res = ledger.get_recent(self.home, RULES, days=5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["window_source"], "benchmark+ledger")
        self.assertEqual(res["data_date"], d_newer)
        got = {(it["data_date"], it["ticker"]) for it in res["items"]}
        self.assertIn((d_gap, "GAP"), got)
        self.assertIn((d_newer, "NEW"), got)

    def test_hyphen_dot_ticker_equivalence_across_verdict_override_and_late_scan(self):
        """BRK-B / BRK.B 与 BRK-A / BRK.A 在单独写回、二次覆盖、先写后扫场景下均不分裂冲突。"""
        # 1) 标普内（universe 有 BRK.B），准备好含 2026-12-04 的交易日行情；无当日候选时先用 BRK-B 写、再用 BRK.B 覆盖
        data.save_prices(self.home, "SPY", [{"date": "2026-12-04", "open": 500.0, "high": 502.0,
                                             "low": 499.0, "close": 501.0, "volume": 10_000_000}])
        data._write_json_atomic(self.home / "universe.json", {
            "updated": "2026-12-01", "source": "test",
            "members": [{"ticker": "BRK.B", "name": "Berkshire", "sector": "Financials"}],
        })
        r1 = ledger.record_verdict(self.home, "BRK-B", "2026-12-04", "unclear", "defer", "先观望", RULES,
                                   wait_for="等财报", wait_until="2026-12-20")
        self.assertEqual(r1["ticker"], "BRK.B")
        r2 = ledger.record_verdict(self.home, "BRK.B", "2026-12-04", "dragged_by_market", "keep", "改判保留", RULES)
        self.assertTrue(r2["is_override"])
        self.assertEqual(r2["verdict"]["revision"], 2)
        self.assertEqual(r2["verdict"]["supersedes"]["wait_for"], "等财报")
        self.assertEqual(r2["verdict"]["supersedes"]["wait_until"], "2026-12-20")
        self.assertEqual(r2["verdict"]["supersedes"]["drop_type_zh"], "原因不明")

        # 2) 标普外（不在 universe 也不在 candidates）：先用 BRK-A 写、再用 BRK.A 覆盖，应合并为同一只的 revision=2
        ra1 = ledger.record_verdict(self.home, "BRK-A", "2026-12-04", "unclear", "keep", "首次", RULES)
        ra2 = ledger.record_verdict(self.home, "BRK.A", "2026-12-04", "company_news", "exclude", "改判", RULES)
        self.assertTrue(ra2["is_override"])
        self.assertEqual(ra2["verdict"]["revision"], 2)
        self.assertEqual(ra2["ticker"], ra1["ticker"])

        # 3) 先写 BRK-A 结论，随后补扫写入 BRK.A 候选：recent 合并时必须匹配上，不能一边未排雷一边单独结论
        _seed_candidate(self.home, "2026-12-04", "BRK.A")
        rec = ledger.get_recent(self.home, RULES, days=5)
        self.assertEqual(len(rec["items"]), 1)
        self.assertEqual(rec["items"][0]["verdict_status"], "reviewed")
        self.assertEqual(rec["items"][0]["verdict"]["decision"], "exclude")
        self.assertEqual([x["ticker"] for x in rec["standalone_verdicts"]], ["BRK.B"])

    def test_duplicate_candidate_rows_and_malformed_jsonl_and_monotonic_revision(self):
        """candidates.jsonl 重复行不翻倍；畸形字段类型（list）不崩溃；历史行损坏时 revision 不倒退。"""
        c_path = ledger.candidates_path(self.home)
        c_path.parent.mkdir(parents=True, exist_ok=True)
        dup_line = json.dumps({"data_date": "2026-12-04", "ticker": "ORCL", "tier": "focus", "triage_rank": 1})
        bad_type_line = json.dumps({"data_date": ["2026-12-04"], "ticker": {"bad": 1}})
        c_path.write_text(dup_line + "\n" + dup_line + "\n" + bad_type_line + "\n{broken\n", encoding="utf-8")

        v_path = ledger.verdicts_path(self.home)
        # 模拟第 1 版损坏丢失、只剩第 3 版，以及一条畸形类型行
        v_rev3 = json.dumps({
            "data_date": "2026-12-04", "ticker": "ORCL", "decision": "keep", "decision_zh": "保留",
            "drop_type": "unclear", "drop_type_zh": "原因不明", "reason": "r3", "revision": 3,
        })
        v_path.write_text("{corrupt\n" + bad_type_line + "\n" + v_rev3 + "\n", encoding="utf-8")

        # 覆盖写入：revision 必须递增到 4（不能倒退回 2！）
        r4 = ledger.record_verdict(self.home, "ORCL", "2026-12-04", "after_earnings", "exclude", "改判", RULES,
                                   wait_for="多余参数", wait_until="2026-12-30")
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["verdict"]["revision"], 4)
        self.assertEqual(r4["verdict"]["wait_for"], "")     # 非暂缓忽略 wait 参数并记注
        self.assertTrue(any("忽略" in n for n in r4["notes_zh"]))

        # recent 必须去重，只算 1 只 ORCL
        rec = ledger.get_recent(self.home, RULES, days=5)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["counts"]["total"], 1)
        self.assertEqual(len(rec["items"]), 1)
        self.assertEqual(rec["items"][0]["verdict"]["revision"], 4)

    def test_recent_ledger_fallback_wording_short_window_and_sorting(self):
        """无 SPY 走台账兜底文案不误称'最近 N 个交易日'；同日 standalone 按代码升序；非法 days 拦截。"""
        _seed_candidate(self.home, "2026-10-01", "AAA")
        _seed_candidate(self.home, "2026-12-04", "BBB")
        ledger.record_verdict(self.home, "ZZZ", "2026-12-04", "unclear", "keep", "z", RULES)
        ledger.record_verdict(self.home, "MMM", "2026-12-04", "unclear", "keep", "m", RULES)

        rec = ledger.get_recent(self.home, RULES, days=5)
        self.assertEqual(rec["window_source"], "ledger")
        self.assertIn("缺少大盘日线", rec["summary_zh"])
        # 同日 standalone 按 ticker 升序（MMM 在 ZZZ 前）
        self.assertEqual([x["ticker"] for x in rec["standalone_verdicts"]], ["MMM", "ZZZ"])
        self.assertEqual(len(rec["by_date"]), 2)
        self.assertEqual(sum(g["count"] for g in rec["by_date"]), rec["counts"]["total"])

        # 非法 days 直接拦截
        for bad in (0, -3, True):
            r_bad = ledger.get_recent(self.home, RULES, days=bad)
            self.assertFalse(r_bad["ok"], bad)
            self.assertEqual(r_bad["reason"], "bad_arguments")


class T13bVerdictTradingDateAndRecentTest(unittest.TestCase):
    """T13b：排雷交易日强校验（含 SPY 滞后场景）、候选错配提醒、recent 只按真实交易日计算。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_market(self, dates_spy, members_dates=None):
        def _bars(ds):
            return [{"date": d, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 1_000_000}
                    for d in ds]
        if dates_spy is not None:
            data.save_prices(self.home, "SPY", _bars(dates_spy))
        if members_dates:
            data._write_json_atomic(self.home / "universe.json", {
                "updated": "2026-12-01",
                "members": [{"ticker": t, "name": t, "sector": "Information Technology"} for t in members_dates],
            })
            for t, ds in members_dates.items():
                data.save_prices(self.home, t, _bars(ds))

    def test_verdict_rejects_weekend_holiday_future_and_empty_market(self):
        """周末、美股节假日、未来日期，以及无行情空目录均被拒收，不写入 verdicts.jsonl。"""
        # 空目录无行情无候选直接拒收
        r_empty = ledger.record_verdict(self.home, "ORCL", "2026-12-04", "unclear", "keep", "测试", RULES)
        self.assertFalse(r_empty["ok"])
        self.assertEqual(r_empty["reason"], "non_trading_date")

        # 准备含感恩节休市（2026-11-26 休市）与 2026-12-04 收盘的真实交易日序列
        real_days = ["2026-11-25", "2026-11-27", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        self._seed_market(real_days, {"ORCL": real_days, "AAPL": real_days, "MSFT": real_days})

        for bad_date, label in (
            ("2026-12-06", "周日"),
            ("2026-11-26", "感恩节休市"),
            ("2027-01-04", "未来日期"),
            ("2026-12-07", "尚未收盘的当天"),
        ):
            r = ledger.record_verdict(self.home, "ORCL", bad_date, "unclear", "keep", "测试", RULES)
            self.assertFalse(r["ok"], label)
            self.assertEqual(r["reason"], "non_trading_date", label)
            self.assertIn("2026-12-04", r["summary_zh"], "应提示最近已收盘交易日")
        self.assertEqual(ledger.load_verdicts(self.home), [])

    def test_verdict_allows_latest_day_when_spy_lags_behind_majority_members(self):
        """大盘（SPY）滞后一天时，过半标普成分股已有最新一天行情，排雷仍能正常写入，不带回 T8 老问题。"""
        spy_days = ["2026-12-01", "2026-12-02", "2026-12-03"]
        full_days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        # 3 只成分股中 2 只（过半）已更新到 12-04，SPY 滞留在 12-03
        self._seed_market(spy_days, {"ORCL": full_days, "AAPL": full_days, "MSFT": spy_days})

        # 即使还没扫描进 candidates.jsonl，单独对 12-04 写排雷也能通过（且给出未匹配候选提醒）
        r = ledger.record_verdict(self.home, "ORCL", "2026-12-04", "company_news", "keep", "无硬伤", RULES)
        self.assertTrue(r["ok"], r)
        self.assertFalse(r["matched_candidate"])
        self.assertTrue(r.get("warning_zh"))
        self.assertIn("没有", r["warning_zh"])
        self.assertIn("提醒", r["summary_zh"])

        # 同时 recent 窗口必须包含 12-04，不因 SPY 滞后吞掉
        rec = ledger.get_recent(self.home, RULES, days=3)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["data_date"], "2026-12-04")
        self.assertIn("2026-12-04", rec["window_dates"])

    def test_verdict_matched_candidate_has_no_warning_and_unmatched_warns_clearly(self):
        """匹配上当日扫描候选时不告警；同日换其他未命中股票写排雷时照常保存但给显眼提醒。"""
        real_days = ["2026-12-03", "2026-12-04"]
        self._seed_market(real_days)
        _seed_candidate(self.home, "2026-12-04", "ORCL")

        r_hit = ledger.record_verdict(self.home, "ORCL", "2026-12-04", "after_earnings", "keep", "没硬伤", RULES)
        self.assertTrue(r_hit["ok"])
        self.assertTrue(r_hit["matched_candidate"])
        self.assertEqual(r_hit.get("warning_zh"), "")

        r_miss = ledger.record_verdict(self.home, "ORCL", "2026-12-03", "after_earnings", "keep", "写错前一天", RULES)
        self.assertTrue(r_miss["ok"])
        self.assertFalse(r_miss["matched_candidate"])
        self.assertIn("2026-12-03", r_miss.get("warning_zh", ""))
        self.assertIn("提醒", r_miss["summary_zh"])

    def test_recent_ignores_bogus_dates_in_verdicts_jsonl(self):
        """即使历史 verdicts.jsonl 中混入周末或未来脏日期，recent 窗口与 data_date 仍只按真实交易日计算。"""
        real_days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        self._seed_market(real_days)
        _seed_candidate(self.home, "2026-11-30", "FIRST")
        _seed_candidate(self.home, "2026-12-04", "ORCL")

        # 模拟历史上残留的周日与未来错误日期排雷行
        v_path = ledger.verdicts_path(self.home)
        v_path.parent.mkdir(parents=True, exist_ok=True)
        bogus_rows = [
            {"data_date": "2026-12-06", "ticker": "ORCL", "decision": "keep", "decision_zh": "保留",
             "drop_type": "unclear", "drop_type_zh": "原因不明", "reason": "误填周日", "revision": 1},
            {"data_date": "2027-01-04", "ticker": "ORCL", "decision": "keep", "decision_zh": "保留",
             "drop_type": "unclear", "drop_type_zh": "原因不明", "reason": "误填未来", "revision": 1},
        ]
        v_path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in bogus_rows) + "\n", encoding="utf-8")

        rec = ledger.get_recent(self.home, RULES, days=5)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["data_date"], "2026-12-04")
        self.assertEqual(rec["window_dates"], real_days)
        # 11-30 的真实候选绝不能被假日期挤掉
        self.assertEqual({(it["data_date"], it["ticker"]) for it in rec["items"]},
                         {("2026-11-30", "FIRST"), ("2026-12-04", "ORCL")})
        # 假日期也不应混进 standalone_verdicts
        self.assertEqual(rec["standalone_verdicts"], [])

    def test_exact_half_members_rejected_and_missing_spy_uses_majority_market(self):
        """T13b 复查补强：恰好 50% 成分股到达新日（未过半）拒收；SPY 整个缺失时仅靠过半成分股可写排雷且 recent 标 market。"""
        old_days = ["2026-12-01", "2026-12-02", "2026-12-03"]
        new_days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]

        # 1) 4 只成分股只有 2 只（恰好 50%，未严格过半）到达 12-04，SPY 停在 12-03 -> 12-04 应拒收
        self._seed_market(old_days, {"A": new_days, "B": new_days, "C": old_days, "D": old_days})
        r_half = ledger.record_verdict(self.home, "A", "2026-12-04", "unclear", "keep", "测试", RULES)
        self.assertFalse(r_half["ok"])
        self.assertEqual(r_half["reason"], "non_trading_date")

        # 2) 删除 SPY.json，3 只里 2 只（过半）到达 12-04 -> 12-04 允许写入，且 recent 窗口来源为 market、不误报缺大盘
        (self.home / "prices" / "SPY.json").unlink()
        self._seed_market(None, {"A": new_days, "B": new_days, "C": old_days})
        r_nospy = ledger.record_verdict(self.home, "A", "2026-12-04", "unclear", "keep", "无SPY验证", RULES)
        self.assertTrue(r_nospy["ok"], r_nospy)
        rec = ledger.get_recent(self.home, RULES, days=4)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["window_source"], "market")
        self.assertEqual(rec["data_date"], "2026-12-04")
        self.assertNotIn("缺少大盘日线", rec["summary_zh"])


if __name__ == "__main__":
    unittest.main()
