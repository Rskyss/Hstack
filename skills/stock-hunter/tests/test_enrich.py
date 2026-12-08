"""财报数字和分析师态度补全（T6）的测试：全部使用模拟回应，不联网。"""

import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from hunterlib import data, enrich, ledger, rules as rules_mod, scanner  # noqa: E402
from test_data import FakeNet, no_sleep  # noqa: E402
from test_scan import _quiet_bars, _sharp_drop_bars, _v2_only_bars, _write_universe  # noqa: E402

RULES = rules_mod.load_rules()


def _earnings_resp(symbol="HRL", actual=0.33, estimate=0.376, year=2026, quarter=4, period="2026-12-31"):
    surprise = None if actual is None or estimate is None else round(actual - estimate, 4)
    pct = None if surprise is None or not estimate else round(surprise / abs(estimate) * 100.0, 4)
    return [{
        "symbol": symbol, "actual": actual, "estimate": estimate,
        "period": period, "surprise": surprise, "surprisePercent": pct,
        "year": year, "quarter": quarter,
    }]


def _rec_resp(symbol="HRL", cur=(15, 25, 6, 1, 0, "2026-12-01"), prev=(15, 23, 8, 1, 0, "2026-11-01")):
    out = []
    for item in (cur, prev):
        if item is None:
            continue
        sb, b, h, s, ss, p = item
        out.append({"symbol": symbol, "period": p, "strongBuy": sb, "buy": b, "hold": h, "sell": s, "strongSell": ss})
    return out


def _cal_resp(items):
    return {"earningsCalendar": items}


class EnrichCoreTest(unittest.TestCase):
    def test_normal_finnhub_with_calendar_revenue_and_analyst_change(self):
        net = FakeNet([
            ("/stock/earnings?", (200, _earnings_resp("HRL", 0.33, 0.376, 2026, 4))),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "HRL", "date": "2026-12-03", "hour": "bmo", "quarter": 4, "year": 2026,
                 "epsEstimate": 0.376, "epsActual": 0.33,
                 "revenueEstimate": 3159275960, "revenueActual": 3101940000},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("HRL",
                cur=(15, 25, 6, 1, 0, "2026-12-01"),
                prev=(15, 23, 8, 1, 0, "2026-11-01")))),
        ])
        sleeps = []
        res = enrich.enrich_ticker("HRL", "2026-12-04", RULES, fetch=net, sleep=sleeps.append,
                                   env={"FINNHUB_API_KEY": "secret-fh-key"}, yf_revenue=lambda t, d: None)
        e, a = res["earnings"], res["analyst"]
        self.assertEqual(e["status"], "ok")
        self.assertAlmostEqual(e["eps_actual"], 0.33)
        self.assertAlmostEqual(e["eps_estimate"], 0.376)
        self.assertAlmostEqual(e["eps_surprise"], -0.046, places=4)
        self.assertAlmostEqual(e["eps_surprise_pct"], -12.234, places=2)
        self.assertEqual(e["report_date"], "2026-12-03")
        self.assertTrue(e["within_earnings_window"])
        self.assertEqual(e["revenue_status"], "ok")
        self.assertEqual(e["revenue_source"], "finnhub")
        self.assertEqual(e["revenue_actual"], 3101940000)
        self.assertEqual(e["revenue_estimate"], 3159275960)
        self.assertAlmostEqual(e["revenue_surprise_pct"], (3101940000 - 3159275960) / 3159275960 * 100.0, places=3)
        self.assertIn("不及预期", e["summary_zh"])
        self.assertIn("2026-12-03", e["summary_zh"])

        self.assertEqual(a["status"], "ok")
        self.assertEqual(a["bullish"], 40)
        self.assertEqual(a["prev_bullish"], 38)
        self.assertEqual(a["bullish_change"], 2)
        self.assertIn("增加 2 家", a["summary_zh"])

        # 安全红线：钥匙必须放在请求头，绝不能出现在 URL 里
        self.assertEqual(len(net.calls), 3)
        for url, hdr in zip(net.calls, net.headers):
            self.assertNotIn("secret-fh-key", url)
            self.assertEqual(hdr.get("X-Finnhub-Token"), "secret-fh-key")
        # 3 次请求之间有 2 次节流等待
        self.assertEqual(len(sleeps), 2)

    def test_not_configured_without_key_makes_zero_requests_and_never_fabricates(self):
        net = FakeNet([])
        res = enrich.enrich_ticker("AAPL", "2026-12-04", RULES, fetch=net, sleep=no_sleep,
                                   env={}, yf_revenue=lambda t, d: (999999999.0, "2026-09-30"))
        self.assertEqual(net.calls, [])
        self.assertEqual(res["earnings"]["status"], "not_configured")
        self.assertIsNone(res["earnings"]["eps_actual"])
        self.assertIsNone(res["earnings"]["revenue_actual"])
        self.assertIn("未配置", res["earnings"]["summary_zh"])
        self.assertEqual(res["analyst"]["status"], "not_configured")
        self.assertIsNone(res["analyst"]["bullish"])
        self.assertIn("未配置", res["analyst"]["summary_zh"])

    def test_rate_limited_reported_cleanly(self):
        net = FakeNet([("finnhub.io", (429, b"limit"))])
        res = enrich.enrich_ticker("AAPL", "2026-12-04", RULES, fetch=net, sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(res["earnings"]["status"], "rate_limited")
        self.assertIsNone(res["earnings"]["eps_actual"])
        self.assertIn("限流", res["earnings"]["reason_zh"])
        self.assertEqual(res["analyst"]["status"], "rate_limited")
        self.assertIsNone(res["analyst"]["bullish"])

    def test_source_error_reported_as_unavailable(self):
        net = FakeNet([("finnhub.io", (503, b"down"))])
        res = enrich.enrich_ticker("AAPL", "2026-12-04", RULES, fetch=net, sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(res["earnings"]["status"], "unavailable")
        self.assertEqual(res["analyst"]["status"], "unavailable")
        self.assertIn("503", res["earnings"]["reason_zh"])

    def test_yfinance_fills_revenue_when_calendar_empty_and_degrades_cleanly_when_missing(self):
        routes = [
            ("/stock/earnings?", (200, _earnings_resp("ORCL", 1.92, 1.7738, 2027, 1, "2026-09-30"))),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "ORCL", "date": "2026-12-14", "hour": "", "quarter": 2, "year": 2027,
                 "epsEstimate": 1.9338, "epsActual": None, "revenueEstimate": 21747851113, "revenueActual": None},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("ORCL"))),
        ]
        # 有 yfinance 且季度对齐时补实际营收，营收预期仍为 None；同时给出下次财报预告日期
        res_yf = enrich.enrich_ticker("ORCL", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                      env={"FINNHUB_API_KEY": "k"},
                                      yf_revenue=lambda t, d: (14926000000.0, "2026-08-31"))
        e = res_yf["earnings"]
        self.assertEqual(e["status"], "ok")
        self.assertEqual(e["revenue_status"], "ok")
        self.assertEqual(e["revenue_source"], "yfinance")
        self.assertEqual(e["revenue_actual"], 14926000000.0)
        self.assertIsNone(e["revenue_estimate"])
        self.assertEqual(e["next_earnings_date"], "2026-12-14")
        self.assertIn("2026-12-14", e["summary_zh"])

        # 没装 yfinance 时营收明确写查不到
        res_no = enrich.enrich_ticker("ORCL", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                      env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        e2 = res_no["earnings"]
        self.assertEqual(e2["status"], "ok")
        self.assertEqual(e2["revenue_status"], "unavailable")
        self.assertIsNone(e2["revenue_actual"])
        self.assertIn("营收：查不到", e2["summary_zh"])

    def test_reported_symbol_mismatch_and_zero_estimate_and_single_month_analyst(self):
        # 类似 BRK.B 返回 BRK.A、预期为 0 不除零、分析师只有 1 个月无上月对比
        routes = [
            ("/stock/earnings?", (200, [{"symbol": "BRK.A", "actual": 1.5, "estimate": 0.0,
                                         "period": "2026-09-30", "year": 2026, "quarter": 3}])),
            ("/calendar/earnings?", (500, b"")),        # 日历挂掉不影响主财报
            ("/stock/recommendation?", (200, _rec_resp("BRK.B", cur=(2, 3, 4, 0, 0, "2026-12-01"), prev=None))),
        ]
        res = enrich.enrich_ticker("BRK.B", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        e, a = res["earnings"], res["analyst"]
        self.assertEqual(e["status"], "ok")
        self.assertEqual(e["reported_symbol"], "BRK.A")
        self.assertIn("BRK.A", e["summary_zh"])
        self.assertIsNone(e["eps_surprise_pct"])        # 预期为 0 时绝不除零
        self.assertEqual(a["status"], "ok")
        self.assertEqual(a["bullish"], 5)
        self.assertIsNone(a["bullish_change"])
        self.assertIn("缺少上月对比", a["summary_zh"])

    def test_negative_eps_formatted_cleanly(self):
        routes = [
            ("/stock/earnings?", (200, _earnings_resp("NEG", -0.10, -0.25, 2026, 3))),
            ("/calendar/earnings?", (200, _cal_resp([]))),
            ("/stock/recommendation?", (200, _rec_resp("NEG"))),
        ]
        res = enrich.enrich_ticker("NEG", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        s = res["earnings"]["summary_zh"]
        self.assertIn("-$0.10", s)
        self.assertIn("-$0.25", s)
        self.assertNotIn("$-", s)

    def test_analyst_filters_future_months_and_auth_error_short_circuits(self):
        routes = [
            ("/stock/earnings?", (200, _earnings_resp("AAA"))),
            ("/calendar/earnings?", (200, _cal_resp([]))),
            ("/stock/recommendation?", (200, [
                {"symbol": "AAA", "period": "2026-12-01", "strongBuy": 20, "buy": 20, "hold": 1, "sell": 0, "strongSell": 0},
                {"symbol": "AAA", "period": "2026-11-01", "strongBuy": 5, "buy": 5, "hold": 2, "sell": 0, "strongSell": 0},
                {"symbol": "AAA", "period": "2026-10-01", "strongBuy": 4, "buy": 4, "hold": 2, "sell": 0, "strongSell": 0},
            ])),
        ]
        # 扫描 2026-11-15 时不应偷看 2026-12-01 的分析师数据
        res = enrich.enrich_ticker("AAA", "2026-11-15", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(res["analyst"]["period"], "2026-11-01")
        self.assertEqual(res["analyst"]["bullish"], 10)
        self.assertEqual(res["analyst"]["bullish_change"], 2)

        # 401 钥匙无效时短路后续候选，不重复发大量请求
        bad_net = FakeNet([("finnhub.io", (401, b"unauthorized"))])
        cands = [{"ticker": "A", "data_date": "2026-12-04"}, {"ticker": "B", "data_date": "2026-12-04"},
                 {"ticker": "C", "data_date": "2026-12-04"}]
        enrich.enrich_candidates(cands, RULES, fetch=bad_net, sleep=no_sleep,
                                 env={"FINNHUB_API_KEY": "bad"}, yf_revenue=lambda t, d: None)
        self.assertEqual(len(bad_net.calls), 1)
        for c in cands:
            self.assertEqual(c["earnings_status"], "unavailable")
            self.assertEqual(c["analyst_status"], "unavailable")
            self.assertIn("401", c["earnings"]["reason_zh"])

    def test_scan_integrates_enrich_and_writes_ledger(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            members = [{"ticker": "V2A", "name": "V2 Corp", "sector": "Financials"}]
            _write_universe(home, members)
            bars = _v2_only_bars()
            data.save_prices(home, "V2A", bars)
            data.save_prices(home, "SPY", _quiet_bars(base=400.0))
            ym = bars[-1]["date"][:7]
            # 构造与扫描日对齐的本月/上月分析师数据（2015-09 与 2015-08）
            net = FakeNet([
                ("/stock/earnings?", (200, _earnings_resp("V2A", 2.91, 2.7418, 2015, 3, "2015-09-30"))),
                ("/calendar/earnings?", (200, _cal_resp([]))),
                ("/stock/recommendation?", (200, _rec_resp("V2A",
                    cur=(15, 25, 6, 1, 0, ym + "-01"),
                    prev=(15, 23, 8, 1, 0, "2015-08-01")))),
            ])
            res = scanner.run_scan(home, RULES, fetch=net, sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
            self.assertTrue(res["ok"])
            c = res["candidates"][0]
            self.assertEqual(c["earnings_status"], "ok")
            self.assertEqual(c["analyst_status"], "ok")
            self.assertAlmostEqual(c["earnings"]["eps_actual"], 2.91)
            self.assertEqual(c["analyst"]["bullish_change"], 2)
            # 留底台账里也带了财报和分析师关键字段
            row = ledger.load_candidates(home)[0]
            self.assertEqual(row["earnings_status"], "ok")
            self.assertAlmostEqual(row["eps_actual"], 2.91)
            self.assertEqual(row["analyst_status"], "ok")
            self.assertEqual(row["analyst_bullish_change"], 2)

            # --no-enrich（enrich_enabled=False）不发请求且标 skipped
            net2 = FakeNet([])
            res_skip = scanner.run_scan(home, RULES, target_date=bars[-1]["date"],
                                        fetch=net2, sleep=no_sleep, env={"FINNHUB_API_KEY": "k"},
                                        enrich_enabled=False)
            self.assertEqual(net2.calls, [])
            self.assertEqual(res_skip["candidates"][0]["earnings_status"], "skipped")
            self.assertEqual(res_skip["candidates"][0]["analyst_status"], "skipped")

    def test_cross_day_cache_and_no_lookahead_on_earnings_release_date(self):
        """同股跨两天补扫时只查一次 Finnhub；12-02 不会偷看 12-03 才发布的财报。"""
        net = FakeNet([
            ("/stock/earnings?", (200, [
                {"symbol": "HRL", "actual": 0.33, "estimate": 0.376, "period": "2026-12-31",
                 "surprise": -0.046, "surprisePercent": -12.234, "year": 2026, "quarter": 4},
                {"symbol": "HRL", "actual": 0.37, "estimate": 0.3569, "period": "2026-09-30",
                 "surprise": 0.0131, "surprisePercent": 3.6705, "year": 2026, "quarter": 3},
            ])),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "HRL", "date": "2026-12-03", "hour": "bmo", "quarter": 4, "year": 2026,
                 "epsEstimate": 0.376, "epsActual": 0.33,
                 "revenueEstimate": 3159275960, "revenueActual": 3101940000},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("HRL"))),
        ])
        cands = [
            {"ticker": "HRL", "data_date": "2026-12-02"},
            {"ticker": "HRL", "data_date": "2026-12-04"},
        ]
        enrich.enrich_candidates(cands, RULES, fetch=net, sleep=no_sleep,
                                 env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        # 两天同一只股票总共只发 3 次 Finnhub 请求（命中缓存）
        self.assertEqual(len(net.calls), 3)
        # 12-02 当天 2026 Q4 还没发（发布日 12-03），应回退到 Q3 并预告下次财报 12-03
        self.assertEqual(cands[0]["earnings"]["quarter"], 3)
        self.assertAlmostEqual(cands[0]["earnings"]["eps_actual"], 0.37)
        self.assertEqual(cands[0]["earnings"]["next_earnings_date"], "2026-12-03")
        # 12-04 当天 Q4 已发，拿到 Q4 和发布日 12-03 及营收
        self.assertEqual(cands[1]["earnings"]["quarter"], 4)
        self.assertAlmostEqual(cands[1]["earnings"]["eps_actual"], 0.33)
        self.assertEqual(cands[1]["earnings"]["report_date"], "2026-12-03")
        self.assertEqual(cands[1]["earnings"]["revenue_actual"], 3101940000)

    def test_rules_validation_rejects_bad_enrich_config(self):
        import copy
        for mutate in (
            lambda r: r["enrich"].__setitem__("finnhub_min_interval_seconds", -1.0),
            lambda r: r["enrich"].__setitem__("finnhub_min_interval_seconds", float("nan")),
            lambda r: r["enrich"].__setitem__("calendar_lookahead_days", -5),
            lambda r: r.__setitem__("enrich", "bad"),
            lambda r: r["triage"].__setitem__("earnings_window_days", -1),
        ):
            broken = copy.deepcopy(RULES)
            mutate(broken)
            with self.assertRaises(rules_mod.RulesError):
                rules_mod.validate_rules(broken)


class EnrichReviewFixesTest(unittest.TestCase):
    """T6 独立复查指出的阻塞问题、稳健性问题与测试覆盖缺口回归测试。"""

    def test_yfinance_never_mixes_with_finnhub_estimate_and_checks_quarter_alignment(self):
        """yfinance 营收不能拿 Finnhub 预期算 surprise_pct，且必须校验财季日期对齐、不穿越未来。"""
        routes = [
            ("/stock/earnings?", (200, _earnings_resp("AAA", 2.0, 1.8, 2026, 4, "2026-12-31"))),
            ("/calendar/earnings?", (200, _cal_resp([
                # Finnhub 刚发财报：已有本季 revenueEstimate，但 revenueActual 暂为 None
                {"symbol": "AAA", "date": "2026-12-03", "hour": "amc", "quarter": 4, "year": 2026,
                 "epsEstimate": 1.8, "epsActual": 2.0, "revenueEstimate": 5000000000, "revenueActual": None},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("AAA"))),
        ]
        # 情况 1：yfinance 返回同季（2026-11-30）营收，不能用 Finnhub 预期算 revenue_surprise_pct
        res_same = enrich.enrich_ticker(
            "AAA", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
            env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: (4800000000.0, "2026-11-30"),
        )
        e = res_same["earnings"]
        self.assertEqual(e["revenue_source"], "yfinance")
        self.assertEqual(e["revenue_actual"], 4800000000.0)
        self.assertIsNone(e["revenue_surprise_pct"])     # 绝不跨源算超/不及预期！
        self.assertNotIn("不及预期", e["summary_zh"])

        # 情况 2：yfinance 返回的是上一季（2026-08-31，距 2026-12-31 差 122 天 > 68 天），必须拒绝采用
        res_old = enrich.enrich_ticker(
            "AAA", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
            env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: (4100000000.0, "2026-08-31"),
        )
        self.assertEqual(res_old["earnings"]["revenue_status"], "unavailable")
        self.assertIsNone(res_old["earnings"]["revenue_actual"])

        # 情况 3：非自然季公司回退到 Q3（period=2026-09-30），yfinance 返回尚未发布的 Q4（10-31 / 11-30）必须被拒！
        q3_routes = [
            ("/stock/earnings?", (200, _earnings_resp("HRL", 0.37, 0.3569, 2026, 3, "2026-09-30"))),
            ("/calendar/earnings?", (200, _cal_resp([]))),
            ("/stock/recommendation?", (200, _rec_resp("HRL", cur=(1, 5, 9, 0, 0, "2026-11-01"), prev=None))),
        ]
        for next_q_end in ("2026-10-31", "2026-11-30"):
            res_next = enrich.enrich_ticker(
                "HRL", "2026-12-02", RULES, fetch=FakeNet(q3_routes), sleep=no_sleep,
                env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d, nq=next_q_end: (3100000000.0, nq),
            )
            self.assertEqual(res_next["earnings"]["revenue_status"], "unavailable", next_q_end)
            self.assertIsNone(res_next["earnings"]["revenue_actual"], next_q_end)

    def test_calendar_rejects_unrelated_single_symbol_and_dirty_symbol_and_zero_est_pct(self):
        """单只无关股票（查 AAPL 返回 MSFT）不串台；非字符串 symbol 不崩；estimate=0 时清掉 surprisePercent。"""
        routes = [
            ("/stock/earnings?", (200, [{
                "symbol": 12345, "actual": 1.0, "estimate": 0.0, "surprisePercent": 999.0,
                "period": "2026-09-30", "year": 2026, "quarter": 3,
            }])),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "MSFT", "date": "2026-11-20", "hour": "amc", "quarter": 3, "year": 2026,
                 "epsEstimate": 3.0, "epsActual": 3.2, "revenueActual": 60000000000},
                {"symbol": None, "date": "2026-11-21", "hour": "amc", "quarter": 3, "year": 2026,
                 "epsEstimate": 3.0, "epsActual": 3.2},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("AAPL"))),
        ]
        res = enrich.enrich_ticker("AAPL", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        e = res["earnings"]
        self.assertEqual(e["status"], "ok")
        self.assertEqual(e["reported_symbol"], "AAPL")
        self.assertIsNone(e["report_date"])         # 不能收下 MSFT 或 symbol=None 的日历
        self.assertIsNone(e["eps_surprise_pct"])    # estimate=0 时不采用上游误塞的 surprisePercent

        # 但关联类股（查 BRK.B 返回 BRK.A）仍正常匹配
        brk_routes = [
            ("/stock/earnings?", (200, _earnings_resp("BRK.A", 8909.54, 9253.77, 2026, 3, "2026-09-30"))),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "BRK.A", "date": "2026-11-05", "hour": "bmo", "quarter": 3, "year": 2026,
                 "epsEstimate": 9253.77, "epsActual": 8909.54},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("BRK.B"))),
        ]
        res_brk = enrich.enrich_ticker("BRK.B", "2026-12-04", RULES, fetch=FakeNet(brk_routes), sleep=no_sleep,
                                       env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(res_brk["earnings"]["report_date"], "2026-11-05")

    def test_historical_target_date_blocks_future_earnings_beyond_35_days(self):
        """回看 35 天以上历史日期时，日历应覆盖到今天且不能塞入远未来的财报。"""
        # 场景：今天 2026-12-07，2026-11-25 发了 2026 Q3；扫描 2026-10-20（36 天前）绝不能看到 Q3
        net = FakeNet([
            ("/stock/earnings?", (200, [
                {"symbol": "AAA", "actual": 3.0, "estimate": 2.8, "period": "2026-09-30", "year": 2026, "quarter": 3},
                {"symbol": "AAA", "actual": 2.5, "estimate": 2.4, "period": "2026-06-30", "year": 2026, "quarter": 2},
            ])),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "AAA", "date": "2026-11-25", "hour": "amc", "quarter": 3, "year": 2026,
                 "epsEstimate": 2.8, "epsActual": 3.0},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("AAA", cur=(5, 5, 2, 0, 0, "2026-10-01"), prev=None))),
        ])
        from datetime import date
        res = enrich.enrich_ticker(
            "AAA", "2026-10-20", RULES, fetch=net, sleep=no_sleep,
            env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None, today=date(2026, 12, 7),
        )
        # 日历查询上界应延伸到 today（2026-12-07），从而把 2026-11-25 放进 future_yqs，回退到 Q2
        cal_urls = [u for u in net.calls if "/calendar/earnings?" in u]
        self.assertIn("to=2026-12-07", cal_urls[0])
        self.assertEqual(res["earnings"]["quarter"], 2)
        self.assertAlmostEqual(res["earnings"]["eps_actual"], 2.5)
        self.assertEqual(res["earnings"]["next_earnings_date"], "2026-11-25")

        # 场景 2：扫一年前 2025-10-20，主接口只有 2026 年的未来财报（period 晚于 target_date + 92 天）应全部拦掉
        res_old = enrich.enrich_ticker(
            "AAA", "2025-10-20", RULES, fetch=FakeNet([
                ("/stock/earnings?", (200, _earnings_resp("AAA", 3.0, 2.8, 2026, 3, "2026-09-30"))),
                ("/calendar/earnings?", (200, _cal_resp([]))),
                ("/stock/recommendation?", (200, [])),
            ]), sleep=no_sleep, env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None,
            today=date(2026, 12, 7),
        )
        self.assertEqual(res_old["earnings"]["status"], "unavailable")
        self.assertIsNone(res_old["earnings"]["eps_actual"])

    def test_rate_limit_and_outage_circuit_breaker_prevent_hanging(self):
        """持续 429 或断网时应轻量退避并熔断，不会像 Massive 那样每只卡 9 分钟。"""
        sleeps = []
        net429 = FakeNet([("finnhub.io", (429, b"limit"))])
        cands = [{"ticker": "T{}".format(i), "data_date": "2026-12-04"} for i in range(6)]
        enrich.enrich_candidates(cands, RULES, fetch=net429, sleep=sleeps.append,
                                 env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        # 熔断后总请求次数和总等待时间都应很小（绝不会发 6*3*4=72 次请求或等几十分钟）
        self.assertLessEqual(len(net429.calls), 6)
        self.assertLess(sum(sleeps), 30)
        for c in cands:
            self.assertEqual(c["earnings_status"], "rate_limited")
            self.assertEqual(c["earnings"]["revenue_status"], "rate_limited")
            self.assertEqual(c["analyst_status"], "rate_limited")

        # 持续超时（status=0）同样应快速熔断
        sleeps0 = []
        net0 = FakeNet([("finnhub.io", (0, b""))])
        cands0 = [{"ticker": "N{}".format(i), "data_date": "2026-12-04"} for i in range(6)]
        enrich.enrich_candidates(cands0, RULES, fetch=net0, sleep=sleeps0.append,
                                 env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertLessEqual(len(net0.calls), 8)
        self.assertLess(sum(sleeps0), 30)

    def test_403_short_circuits_per_endpoint_without_killing_others(self):
        """若未来日历接口变收费返回 403，只停日历端点，绝不能误杀主财报和分析师评级。"""
        net = FakeNet([
            ("/stock/earnings?", (200, _earnings_resp("AAA", 2.0, 1.8, 2026, 4))),
            ("/calendar/earnings?", (403, b"forbidden")),
            ("/stock/recommendation?", (200, _rec_resp("AAA"))),
        ])
        cands = [{"ticker": "AAA", "data_date": "2026-12-04"}, {"ticker": "BBB", "data_date": "2026-12-04"}]
        enrich.enrich_candidates(cands, RULES, fetch=net, sleep=no_sleep,
                                 env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        # 日历只请求了 1 次就被按端点熔断，两只股票的主财报和分析师全部正常 ok
        cal_calls = [u for u in net.calls if "/calendar/earnings?" in u]
        self.assertEqual(len(cal_calls), 1)
        for c in cands:
            self.assertEqual(c["earnings_status"], "ok")
            self.assertEqual(c["analyst_status"], "ok")

    def test_dirty_types_none_none_and_multi_symbol_calendar_guarded(self):
        """字符串/bool 类型的 year/quarter 不崩；(None, None) 不误匹配；多股票日历按 symbol 过滤。"""
        # 1) year 为字符串、quarter 为 bool、多只股票混在日历里
        routes = [
            ("/stock/earnings?", (200, [
                {"symbol": "AAA", "actual": 2.0, "estimate": 1.8, "period": "2026-09-30",
                 "year": None, "quarter": None},
            ])),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "OTHER", "date": "2026-12-03", "hour": "bmo", "quarter": 4, "year": 2026,
                 "epsEstimate": 9.0, "epsActual": 9.5, "revenueActual": 9999999999, "revenueEstimate": 9000000000},
                {"symbol": "AAA", "date": "2026-12-02", "hour": "amc", "quarter": True, "year": "2026",
                 "epsEstimate": 1.8, "epsActual": 2.0, "revenueActual": 1234567890},
            ]))),
            ("/stock/recommendation?", (200, [
                # 全零占位月应被跳过
                {"symbol": "AAA", "period": "2026-12-01", "strongBuy": 0, "buy": 0, "hold": 0, "sell": 0, "strongSell": 0},
                {"symbol": "AAA", "period": "2026-11-01", "strongBuy": 3, "buy": 4, "hold": 2, "sell": 1, "strongSell": 0},
            ])),
        ]
        res = enrich.enrich_ticker("AAA", "2026-12-04", RULES, fetch=FakeNet(routes), sleep=no_sleep,
                                   env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        e, a = res["earnings"], res["analyst"]
        self.assertEqual(e["status"], "ok")
        self.assertAlmostEqual(e["eps_actual"], 2.0)
        # 不能匹配 OTHER，也不能因为 (None, None) == (None, None) 乱接上脏日历
        self.assertIsNone(e["report_date"])
        self.assertIsNone(e["revenue_actual"])
        # 全零月被忽略，取 2026-11-01
        self.assertEqual(a["status"], "ok")
        self.assertEqual(a["period"], "2026-11-01")
        self.assertEqual(a["bullish"], 7)

    def test_corrupt_json_message_cal_as_primary_and_report_date_without_eps_actual(self):
        """损坏 JSON 不泄露 -1；主接口滞后时采用日历更新季且 period 不错填发布日；日历无 epsActual 也能补发布日。"""
        # 1) 损坏 JSON
        bad_json = FakeNet([("finnhub.io", (200, b"{not json"))])
        r_bad = enrich.enrich_ticker("AAA", "2026-12-04", RULES, fetch=bad_json, sleep=no_sleep,
                                     env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(r_bad["earnings"]["status"], "unavailable")
        self.assertNotIn("-1", r_bad["earnings"]["reason_zh"])
        self.assertIn("JSON", r_bad["earnings"]["reason_zh"])

        # 2) 主接口只到 Q3，日历已有刚发的 Q4 -> use_cal_as_primary，且 period 应为 None
        r_cal = enrich.enrich_ticker("AAA", "2026-12-04", RULES, fetch=FakeNet([
            ("/stock/earnings?", (200, _earnings_resp("AAA", 1.0, 1.0, 2026, 3, "2026-09-30"))),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "aaa", "date": "2026-12-03", "hour": "bmo", "quarter": 4, "year": 2026,
                 "epsEstimate": 1.2, "epsActual": 1.5, "revenueEstimate": 0, "revenueActual": 2000000000},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("AAA"))),
        ]), sleep=no_sleep, env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        ec = r_cal["earnings"]
        self.assertEqual(ec["quarter"], 4)
        self.assertAlmostEqual(ec["eps_actual"], 1.5)
        self.assertIsNone(ec["period"])                 # 不把发布日混填到 period
        self.assertEqual(ec["report_date"], "2026-12-03")
        self.assertNotIn("口径", ec["summary_zh"])       # 大小写一致不算不同代码
        self.assertNotIn("预期查不到", ec["summary_zh"])  # revenueEstimate=0 不是查不到

        # 3) 日历有同季发布日但 epsActual 尚未填，仍应把 report_date 合并给主接口
        r_dt = enrich.enrich_ticker("AAA", "2026-12-04", RULES, fetch=FakeNet([
            ("/stock/earnings?", (200, _earnings_resp("AAA", 2.0, 1.8, 2026, 4, "2026-12-31"))),
            ("/calendar/earnings?", (200, _cal_resp([
                {"symbol": "AAA", "date": "2026-12-03", "hour": "amc", "quarter": 4, "year": 2026,
                 "epsEstimate": 1.8, "epsActual": None},
            ]))),
            ("/stock/recommendation?", (200, _rec_resp("AAA"))),
        ]), sleep=no_sleep, env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertEqual(r_dt["earnings"]["report_date"], "2026-12-03")
        self.assertTrue(r_dt["earnings"]["within_earnings_window"])

    def test_negative_estimate_surprise_pct_sign_corrected(self):
        """亏损预期下，即便上游返回符号相反的 surprisePercent，也按 (actual - estimate) 方向修正。"""
        res = enrich.enrich_ticker("LOSS", "2026-12-04", RULES, fetch=FakeNet([
            ("/stock/earnings?", (200, [{
                "symbol": "LOSS", "actual": -0.5, "estimate": -1.0,
                "surprise": 0.5, "surprisePercent": -50.0,    # 上游若按 / estimate 没取 abs 会变负
                "period": "2026-09-30", "year": 2026, "quarter": 3,
            }])),
            ("/calendar/earnings?", (200, _cal_resp([]))),
            ("/stock/recommendation?", (200, _rec_resp("LOSS"))),
        ]), sleep=no_sleep, env={"FINNHUB_API_KEY": "k"}, yf_revenue=lambda t, d: None)
        self.assertGreater(res["earnings"]["eps_surprise_pct"], 0)
        self.assertIn("超出预期", res["earnings"]["summary_zh"])

    def test_scan_summary_notes_unconfigured_and_persists_full_fields(self):
        """无钥匙扫描时 summary_zh 应提示财报/分析师未配置，且落盘与台账含完整字段。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _write_universe(home, [{"ticker": "V2A", "name": "V2 Corp", "sector": "Financials"}])
            bars = _v2_only_bars()
            data.save_prices(home, "V2A", bars)
            data.save_prices(home, "SPY", _quiet_bars(base=400.0))
            res = scanner.run_scan(home, RULES, env={})
            self.assertIn("未配置", res["summary_zh"])
            # focus_candidates 与落盘文件均带 earnings / analyst，且 revenue_status 跟随主状态
            self.assertEqual(res["focus_candidates"][0]["earnings"]["revenue_status"], "not_configured")
            saved = json.loads(Path(res["run_path"]).read_text(encoding="utf-8"))
            self.assertEqual(saved["candidates"][0]["earnings_status"], "not_configured")
            row = ledger.load_candidates(home)[0]
            for k in ("earnings_year", "earnings_quarter", "earnings_period", "within_earnings_window",
                      "revenue_source", "revenue_surprise_pct", "reported_symbol",
                      "earnings_summary_zh", "analyst_summary_zh"):
                self.assertIn(k, row)

    def test_default_yfinance_revenue_handles_missing_and_fake_dataframe(self):
        """测试 _default_yfinance_revenue：未装静默返回 None；有伪造 DataFrame 时按日期过滤与跳过 NaN/脏值。"""
        from unittest import mock
        import types
        # 1) 模拟导入失败
        with mock.patch.dict(sys.modules, {"yfinance": None}):
            self.assertIsNone(enrich._default_yfinance_revenue("AAPL", "2026-12-04"))

        # 2) 模拟装了 yfinance，有未来列、NaN/字符串脏列、和合法历史列
        class FakeSeries:
            def __init__(self, mapping):
                self._m = mapping
            def __getitem__(self, col):
                return self._m[col]

        class FakeDF:
            empty = False
            columns = ["2026-12-31", "2026-09-30", "2026-06-30"]
            index = ["Total Revenue"]
            def __init__(self, row):
                self.loc = {"Total Revenue": FakeSeries(row)}

        fake_yf = types.SimpleNamespace(
            Ticker=lambda sym: types.SimpleNamespace(
                quarterly_income_stmt=FakeDF({
                    "2026-12-31": 999e8,          # 晚于 target_date，应跳过
                    "2026-09-30": "bad-str",      # 脏值应局部跳过而不崩
                    "2026-06-30": 4200000000.0,   # 合法值
                })
            )
        )
        with mock.patch.dict(sys.modules, {"yfinance": fake_yf}):
            got = enrich._default_yfinance_revenue("BRK.B", "2026-12-04")
            self.assertEqual(got, (4200000000.0, "2026-06-30"))


if __name__ == "__main__":
    unittest.main()
