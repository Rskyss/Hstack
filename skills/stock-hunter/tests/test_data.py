"""拉数据部分的测试：全部用模拟回应，不联网。"""

import json
import os
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))

from hunterlib import data, rules as rules_mod  # noqa: E402

RULES = rules_mod.load_rules()
FIXTURE_HTML = (HERE / "fixtures" / "sp500_sample.html").read_bytes()
SAMPLE_TICKERS = ["MMM", "AOS", "ABT", "BRK.B"]


def ts(day: date) -> int:
    """美股开盘时刻（UTC 14:30）的时间戳，和 Yahoo 返回的一致。"""
    return int(datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc).timestamp())


def yahoo_payload(n=80, start=date(2026, 1, 5), close=100.0, adj_ratio=0.98):
    days, d = [], start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d = date.fromordinal(d.toordinal() + 1)
    closes = [close + i * 0.1 for i in range(n)]
    quote = {"open": [c - 0.5 for c in closes], "high": [c + 1 for c in closes],
             "low": [c - 1 for c in closes], "close": closes, "volume": [1_000_000] * n}
    return {"chart": {"result": [{
        "timestamp": [ts(x) for x in days],
        "indicators": {"quote": [quote], "adjclose": [{"adjclose": [c * adj_ratio for c in closes]}]},
    }], "error": None}}


class FakeNet:
    """按网址规则返回模拟回应，并记下请求过哪些网址。"""

    def __init__(self, routes, own_splits=False):
        self.routes = routes          # [(网址片段, 回应函数或 (状态码, 内容))]
        self.own_splits = own_splits  # False：拆股查询默认回"没有拆股"
        self.calls = []
        self.headers = []

    def __call__(self, url, headers=None, timeout=30):
        self.calls.append(url)
        self.headers.append(headers or {})
        if "reference/splits" in url and not self.own_splits:
            return 200, json.dumps({"status": "OK", "results": []}).encode()
        for frag, resp in self.routes:
            if frag in url:
                status, body = resp(url) if callable(resp) else resp
                if isinstance(body, (dict, list)):
                    body = json.dumps(body).encode()
                return status, body
        return 404, b""


def no_sleep(_seconds):
    pass


def wiki_route():
    return ("wikipedia.org", (200, FIXTURE_HTML))


class UniverseTest(unittest.TestCase):
    def test_parse_sp500_table(self):
        members = data.parse_sp500_html(FIXTURE_HTML.decode("utf-8"))
        self.assertEqual([m["ticker"] for m in members], SAMPLE_TICKERS)
        self.assertEqual(members[0]["sector"], "Industrials")
        self.assertEqual(members[0]["name"], "3M")
        self.assertEqual(members[3]["sector"], "Financials")

    def test_missing_table_raises(self):
        with self.assertRaises(data.DataSourceError):
            data.parse_sp500_html("<html><table id='x'></table></html>")

    def test_refresh_monthly_and_records_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            net = FakeNet([wiki_route()])
            u1 = data.ensure_universe(home, RULES, fetch=net, today=date(2026, 12, 7))
            self.assertTrue(u1["refreshed"])
            # 同一个月再调用：不重新拉
            u2 = data.ensure_universe(home, RULES, fetch=net, today=date(2026, 12, 20))
            self.assertFalse(u2["refreshed"])
            self.assertEqual(len(net.calls), 1)
            # 手动改掉一只，下个月刷新时应记录变动
            saved = json.loads((home / "universe.json").read_text(encoding="utf-8"))
            saved["members"][0]["ticker"] = "OLD"
            (home / "universe.json").write_text(json.dumps(saved), encoding="utf-8")
            u3 = data.ensure_universe(home, RULES, fetch=net, today=date(2027, 1, 4))
            self.assertTrue(u3["refreshed"])
            self.assertEqual(u3["changes"], {"added": ["MMM"], "removed": ["OLD"]})
            log = (home / "logs" / "universe-changes.jsonl").read_text(encoding="utf-8")
            self.assertIn("OLD", log)

    def test_keeps_old_universe_when_wikipedia_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data.ensure_universe(home, RULES, fetch=FakeNet([wiki_route()]), today=date(2026, 12, 7))
            u = data.ensure_universe(home, RULES, fetch=FakeNet([("wikipedia.org", (503, b""))]),
                                     today=date(2027, 1, 4))
            self.assertFalse(u["refreshed"])
            self.assertEqual(len(u["members"]), 4)
            self.assertIn("沿用", u["note_zh"])

    def test_no_universe_at_all_raises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(data.DataSourceError):
                data.ensure_universe(Path(tmp), RULES, fetch=FakeNet([("wikipedia.org", (503, b""))]),
                                     today=date(2026, 12, 7))


class YahooParseTest(unittest.TestCase):
    def test_symbol_mapping(self):
        self.assertEqual(data.yahoo_symbol("BRK.B"), "BRK-B")
        self.assertEqual(data.yahoo_symbol("^VIX"), "%5EVIX")
        self.assertEqual(data.price_file_name("^VIX"), "_VIX.json")
        self.assertEqual(data.price_file_name("BRK.B"), "BRK.B.json")

    def test_adjusted_bars(self):
        bars = data.parse_yahoo_chart(yahoo_payload(n=3, adj_ratio=0.5))
        self.assertEqual(len(bars), 3)
        b = bars[0]
        self.assertEqual(b["date"], "2026-01-05")
        self.assertAlmostEqual(b["close"], 50.0)          # 收盘取复权收盘价
        self.assertAlmostEqual(b["open"], 99.5 * 0.5)     # 开高低按同比例缩放
        self.assertAlmostEqual(b["high"], 101.0 * 0.5)
        self.assertEqual(b["volume"], 1_000_000)          # 成交量用原始值

    def test_rows_with_gaps_are_skipped(self):
        p = yahoo_payload(n=3)
        p["chart"]["result"][0]["indicators"]["quote"][0]["close"][1] = None
        self.assertEqual(len(data.parse_yahoo_chart(p)), 2)

    # ---- 未收盘的当天数据必须丢掉（旧系统 12-03 首扫踩过：盘中半截数据让成交量倍数失真）----

    def with_period(self, payload, start, end):
        payload["chart"]["result"][0]["meta"] = {
            "currentTradingPeriod": {"regular": {"start": start, "end": end, "gmtoffset": -18000}}}
        return payload

    def test_drops_unfinished_bar_during_trading_hours(self):
        p = yahoo_payload(n=3)
        last_open = p["chart"]["result"][0]["timestamp"][-1]
        self.with_period(p, last_open, last_open + 6.5 * 3600)
        bars = data.parse_yahoo_chart(p, now=last_open + 3600)          # 开盘后 1 小时
        self.assertEqual(len(bars), 2)

    def test_keeps_bar_after_close(self):
        p = yahoo_payload(n=3)
        last_open = p["chart"]["result"][0]["timestamp"][-1]
        self.with_period(p, last_open, last_open + 6.5 * 3600)
        bars = data.parse_yahoo_chart(p, now=last_open + 8 * 3600)      # 收盘后 1.5 小时
        self.assertEqual(len(bars), 3)

    def test_keeps_last_bar_when_period_is_next_day(self):
        p = yahoo_payload(n=3)
        last_open = p["chart"]["result"][0]["timestamp"][-1]
        nxt = last_open + 3 * 86400                                       # 周末看到的是下一个交易日
        self.with_period(p, nxt, nxt + 6.5 * 3600)
        self.assertEqual(len(data.parse_yahoo_chart(p, now=last_open + 86400)), 3)

    def test_drops_unfinished_bar_without_meta(self):
        p = yahoo_payload(n=3)
        last_open = p["chart"]["result"][0]["timestamp"][-1]            # 美东 09:30
        self.assertEqual(len(data.parse_yahoo_chart(p, now=last_open + 2 * 3600)), 2)
        self.assertEqual(len(data.parse_yahoo_chart(p, now=last_open + 9 * 3600)), 3)

    def test_without_now_keeps_everything(self):
        self.assertEqual(len(data.parse_yahoo_chart(yahoo_payload(n=3))), 3)

    def test_bad_payload_raises(self):
        with self.assertRaises(data.DataSourceError):
            data.parse_yahoo_chart({"chart": {"result": None, "error": {"code": "Not Found"}}})


def yahoo_ok(url):
    return 200, yahoo_payload()


class UpdateYahooTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_update(self, routes, env=None, rules=RULES):
        return data.update(self.home, rules, fetch=FakeNet([wiki_route()] + routes), sleep=no_sleep,
                           today=date(2026, 12, 7), env=env or {})

    def test_all_success_writes_every_symbol(self):
        r = self.run_update([("finance.yahoo.com", yahoo_ok)])
        self.assertTrue(r["ok"])
        self.assertEqual(r["source"], "yahoo")
        self.assertEqual(r["universe_total"], 4)
        self.assertEqual(r["succeeded"], 4)
        for t in SAMPLE_TICKERS + ["SPY", "XLK", "^VIX"]:
            self.assertTrue((self.home / "prices" / data.price_file_name(t)).is_file(), t)
        self.assertEqual(r["latest_date"], data.load_prices(self.home, "MMM")[-1]["date"])

    def test_single_failure_keeps_old_file(self):
        self.run_update([("finance.yahoo.com", yahoo_ok)])
        before = (self.home / "prices" / "AOS.json").read_text()

        def mostly_ok(url):
            return (500, b"") if "/AOS?" in url else (200, yahoo_payload(n=81))
        r = self.run_update([("finance.yahoo.com", mostly_ok)])
        self.assertTrue(r["ok"])
        self.assertEqual(r["failed"], 1)
        self.assertEqual(r["failed_tickers"], ["AOS"])
        self.assertEqual((self.home / "prices" / "AOS.json").read_text(), before)
        self.assertEqual(len(data.load_prices(self.home, "MMM")), 81)

    def test_short_history_counts_as_failure(self):
        def short(url):
            return 200, yahoo_payload(n=30 if "/ABT?" in url else 80)
        r = self.run_update([("finance.yahoo.com", short)])
        self.assertEqual(r["failed_tickers"], ["ABT"])
        self.assertFalse((self.home / "prices" / "ABT.json").exists())

    def test_too_many_failures_aborts_without_writing(self):
        strict = json.loads(json.dumps(RULES))
        strict["data"]["max_failures"] = 1
        strict["data"]["yahoo_block_detect_requests"] = 99   # 不触发"被封"判断

        def two_fail(url):
            return (500, b"") if ("/MMM?" in url or "/AOS?" in url) else (200, yahoo_payload())
        r = self.run_update([("finance.yahoo.com", two_fail)], rules=strict)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "too_many_failures")
        self.assertFalse((self.home / "prices").exists() and any((self.home / "prices").iterdir()))

    def test_yahoo_blocked_without_backup_key(self):
        r = self.run_update([("finance.yahoo.com", (429, b"Too Many Requests"))])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "yahoo_blocked")
        self.assertIn("MASSIVE_API_KEY", r["summary_zh"])


def massive_day(day: date, tickers):
    t_ms = int(datetime(day.year, day.month, day.day, 21, 0, tzinfo=timezone.utc).timestamp() * 1000)
    return {"status": "OK", "resultsCount": len(tickers), "results": [
        {"T": t, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1234.5, "t": t_ms} for t in tickers]}


class UpdateMassiveTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_falls_back_to_massive_and_appends_missing_days(self):
        # 先有一份截至 2026-12-02（周三）的数据
        data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                    sleep=no_sleep, today=date(2026, 12, 7), env={})
        for t in SAMPLE_TICKERS + ["SPY"]:
            bars = data.load_prices(self.home, t)
            data.save_prices(self.home, t, [b for b in bars if b["date"] <= "2026-04-22"])
        (self.home / "prices-meta.json").unlink()
        last = data.load_prices(self.home, "SPY")[-1]["date"]
        self.assertEqual(last, "2026-04-22")

        everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]

        def grouped(url):
            d = date.fromisoformat(url.split("/stocks/")[1][:10])
            if d == date(2026, 4, 24):
                return 200, {"status": "OK", "resultsCount": 0, "results": []}   # 休市日
            return 200, massive_day(d, everyone)
        sleeps = []
        net = FakeNet([wiki_route(), ("finance.yahoo.com", (429, b"")), ("massive.com", grouped)])
        r = data.update(self.home, RULES, fetch=net, sleep=sleeps.append,
                        today=date(2026, 4, 28), env={"MASSIVE_API_KEY": "k"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["source"], "massive")
        self.assertEqual(r["latest_date"], "2026-04-28")
        dates = [b["date"] for b in data.load_prices(self.home, "BRK.B")][-3:]
        self.assertEqual(dates, ["2026-04-23", "2026-04-27", "2026-04-28"])
        self.assertTrue(any("恐慌指数" in n for n in r["notes_zh"]))
        # 钥匙放在请求头里，不出现在网址中（网址可能被记进日志）
        massive_idx = [i for i, c in enumerate(net.calls) if "massive.com" in c]
        self.assertTrue(massive_idx)
        for i in massive_idx:
            self.assertNotIn("apiKey", net.calls[i])
            self.assertEqual(net.headers[i].get("Authorization"), "Bearer k")
        # 每两次 Massive 请求之间都按免费额度（每分钟 5 次）等够时间
        long_waits = [x for x in sleeps if x >= RULES["data"]["massive_min_interval_seconds"]]
        self.assertEqual(len(long_waits), len(massive_idx) - 1)


class MassiveTodayTest(unittest.TestCase):
    def test_skips_today_before_close(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data.update(home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                        sleep=no_sleep, today=date(2026, 12, 7), env={})
            # 2026-04-28 美东 11:00（盘中）运行：只该补到 04-27，不拉 04-28
            now = datetime(2026, 4, 28, 15, 0, tzinfo=timezone.utc).timestamp()
            everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]
            net = FakeNet([wiki_route(), ("finance.yahoo.com", (429, b"")),
                           ("massive.com", lambda url: (200, massive_day(
                               date.fromisoformat(url.split("/stocks/")[1][:10]), everyone)))])
            r = data.update(home, RULES, fetch=net, sleep=no_sleep, today=date(2026, 4, 28),
                            env={"MASSIVE_API_KEY": "k"}, now=now)
            self.assertTrue(r["ok"], r)
            self.assertFalse(any("2026-04-28" in c for c in net.calls))
            self.assertEqual(r["latest_date"], "2026-04-27")


class MassiveCheckpointTest(unittest.TestCase):
    def test_progress_survives_interruption_and_resumes(self):
        """全新安装要补约 300 天、近一小时；被中途打断（如任务超时）时，已补的部分必须留下，下次接着补。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]
            route = ("massive.com", lambda url: (200, massive_day(
                date.fromisoformat(url.split("/stocks/")[1][:10]), everyone)))
            calls = {"n": 0}

            def sleep_then_die(seconds):
                calls["n"] += 1
                if calls["n"] > 45:
                    raise KeyboardInterrupt("模拟任务超时被杀")
            with self.assertRaises(KeyboardInterrupt):
                data.update(home, RULES, fetch=FakeNet([wiki_route(), route]), sleep=sleep_then_die,
                            today=date(2026, 12, 4), env={"MASSIVE_API_KEY": "k"}, source="massive")
            saved = data.load_prices(home, "MMM")
            self.assertGreaterEqual(len(saved), 40)          # 至少保存到了第 40 天（每 20 天存一次）
            net2 = FakeNet([wiki_route(), route])
            r = data.update(home, RULES, fetch=net2, sleep=no_sleep, today=date(2026, 12, 4),
                            env={"MASSIVE_API_KEY": "k"}, source="massive")
            self.assertTrue(r["ok"], r)
            first_day = min(c.split("/stocks/")[1][:10] for c in net2.calls if "/stocks/" in c)
            self.assertGreater(first_day, saved[-1]["date"])  # 接着补，不从头来
            self.assertEqual(r["latest_date"], "2026-12-04")


class MassiveTradingDateTest(unittest.TestCase):
    """Massive 23/5 盘后跨 UTC 午夜时间戳归属美股交易日测试（防止 12-07 被错记成 12-08）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]

    def tearDown(self):
        self.tmp.cleanup()

    def _seed_until(self, end_day: date):
        days, d = [], end_day - timedelta(days=110)
        while d <= end_day:
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        days = days[-70:]
        data._write_json_atomic(self.home / "universe.json", {
            "updated": end_day.isoformat(), "source": "test",
            "members": [{"ticker": t, "name": t, "sector": "Industrials"} for t in SAMPLE_TICKERS],
        })
        for sym in self.everyone:
            bars = [{"date": ds, "open": 104.0, "high": 106.0, "low": 103.0, "close": 105.0, "volume": 1_000_000}
                    for ds in days]
            data.save_prices(self.home, sym, bars)

    def test_grouped_et_20_00_winter_and_summer_timestamps_stay_on_trading_day(self):
        """Grouped 接口打盘后美东 20:00（冬令时 UTC 次日 01:00 / 夏令时 UTC 次日 00:00）时，
        日期必须准确记为该美股交易日，且下一交易日不会被跳过。"""
        # 1) 冬令时：12-07 的真实 Massive 时间戳为 2026-12-08T01:00:00Z（ET 12-07 20:00）
        self._seed_until(date(2026, 12, 4))

        def grouped_winter(url):
            if "reference/splits" in url:
                return 200, {"status": "OK", "results": []}
            d = date.fromisoformat(url.split("/stocks/")[1][:10])
            # 美东冬令时 20:00 = UTC 次日 01:00
            t_ms = int(datetime(d.year, d.month, d.day, 1, 0, tzinfo=timezone.utc).timestamp() * 1000) + 86400 * 1000
            return 200, {"status": "OK", "resultsCount": len(self.everyone), "results": [
                {"T": sym, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1234.5, "t": t_ms}
                for sym in self.everyone
            ]}

        # 在美东 12-08 凌晨 04:00（UTC 12-08 09:00，12-08 尚未开盘）跑 update
        now_dec8_pre = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc).timestamp()
        r1 = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", grouped_winter)]),
                         sleep=no_sleep, today=date(2026, 12, 8), env={"MASSIVE_API_KEY": "k"},
                         source="massive", now=now_dec8_pre)
        self.assertTrue(r1["ok"], r1)
        self.assertEqual(r1["latest_date"], "2026-12-07")
        self.assertEqual([b["date"] for b in data.load_prices(self.home, "MMM")][-2:], ["2026-12-04", "2026-12-07"])

        # 次日 12-08 收盘后（UTC 12-09 02:00）再跑 update：12-08 绝不能被跳过
        now_dec8_post = datetime(2026, 12, 9, 2, 0, tzinfo=timezone.utc).timestamp()
        r2 = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", grouped_winter)]),
                         sleep=no_sleep, today=date(2026, 12, 9), env={"MASSIVE_API_KEY": "k"},
                         source="massive", now=now_dec8_post)
        self.assertTrue(r2["ok"], r2)
        self.assertEqual(r2["latest_date"], "2026-12-08")
        self.assertEqual([b["date"] for b in data.load_prices(self.home, "MMM")][-3:],
                         ["2026-12-04", "2026-12-07", "2026-12-08"])

        # 2) 夏令时：2026-07-06 美东 20:00 = UTC 2026-07-07T00:00:00Z
        with tempfile.TemporaryDirectory() as tmp2:
            self.home = Path(tmp2)
            self._seed_until(date(2026, 7, 3))

            def grouped_summer(url):
                if "reference/splits" in url:
                    return 200, {"status": "OK", "results": []}
                d = date.fromisoformat(url.split("/stocks/")[1][:10])
                t_ms = int(datetime(d.year, d.month, d.day, 0, 0, tzinfo=timezone.utc).timestamp() * 1000) + 86400 * 1000
                return 200, {"status": "OK", "resultsCount": len(self.everyone), "results": [
                    {"T": sym, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1234.5, "t": t_ms}
                    for sym in self.everyone
                ]}

            now_jul7_pre = datetime(2026, 7, 7, 8, 0, tzinfo=timezone.utc).timestamp()
            rs = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", grouped_summer)]),
                             sleep=no_sleep, today=date(2026, 7, 7), env={"MASSIVE_API_KEY": "k"},
                             source="massive", now=now_jul7_pre)
            self.assertTrue(rs["ok"], rs)
            self.assertEqual(rs["latest_date"], "2026-07-06")

    def test_grouped_mismatched_date_freezes_stock_and_range_23x5_stays_on_monday(self):
        """Grouped 返回错日时间戳时冻结该股不混入；单只整段接口 23/5 夜盘起点（周日美东 21:00 = 周一 UTC 02:00）归周一。"""
        self._seed_until(date(2026, 12, 4))

        def grouped_mismatch(url):
            if "reference/splits" in url:
                return 200, {"status": "OK", "results": []}
            t_ok = int(datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)
            t_wrong = int(datetime(2026, 12, 10, 1, 0, tzinfo=timezone.utc).timestamp() * 1000)
            return 200, {"status": "OK", "resultsCount": len(self.everyone), "results": [
                {"T": sym, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1234.5,
                 "t": t_wrong if sym == "AOS" else t_ok}
                for sym in self.everyone
            ]}

        now_dec8_pre = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc).timestamp()
        r = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", grouped_mismatch)]),
                        sleep=no_sleep, today=date(2026, 12, 8), env={"MASSIVE_API_KEY": "k"},
                        source="massive", now=now_dec8_pre)
        self.assertTrue(r["ok"], r)
        self.assertIn("AOS", data.load_meta(self.home)["massive_stale"])
        self.assertEqual(data.load_prices(self.home, "AOS")[-1]["date"], "2026-12-04")

        # 单只整段接口：实测 12-04 为 UTC 05:00，12-07（23/5 夜盘）为 UTC 12-07 02:00（ET 12-06 21:00）
        rows = [
            {"o": 100.0, "h": 101.0, "l": 99.0, "c": 100.5, "v": 1000,
             "t": int(datetime(2026, 12, 4, 5, 0, tzinfo=timezone.utc).timestamp() * 1000)},
            {"o": 100.5, "h": 102.0, "l": 100.0, "c": 101.0, "v": 1200,
             "t": int(datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)},
        ]
        bars = data._fetch_whole_series(
            lambda url: (200, json.dumps({"results": rows}).encode("utf-8")),
            "AAPL", date(2026, 12, 1), date(2026, 12, 7),
        )
        self.assertEqual([b["date"] for b in bars], ["2026-12-04", "2026-12-07"])

        # 非法 t 类型、超大整数溢出与脏成交量均被 _bad_bar 拦截，合法 v=0 与 None 放行
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": "bad"}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": True}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": float("nan")}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 10**400}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 1796691600000, "v": -1}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 1796691600000, "v": "bad"}))
        self.assertTrue(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 1796691600000, "v": True}))
        self.assertFalse(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 1796691600000, "v": 0}))
        self.assertFalse(data._bad_bar({"o": 10, "h": 11, "l": 9, "c": 10, "t": 1796691600000, "v": None}))

        # _fetch_whole_series 丢弃超过 end 上界的未收盘夜盘 K 线
        rows_over = rows + [
            {"o": 101.0, "h": 103.0, "l": 100.5, "c": 102.0, "v": 900,
             "t": int(datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc).timestamp() * 1000)},
        ]
        bars_clamped = data._fetch_whole_series(
            lambda url: (200, json.dumps({"results": rows_over}).encode("utf-8")),
            "AAPL", date(2026, 12, 1), date(2026, 12, 7),
        )
        self.assertEqual([b["date"] for b in bars_clamped], ["2026-12-04", "2026-12-07"])

        # 无 zoneinfo 时区库或缺少 tzdata（ZoneInfoNotFoundError）时均能精确区分冬/夏令时
        from unittest import mock
        import zoneinfo
        t_win = datetime(2026, 12, 8, 1, 0, tzinfo=timezone.utc).timestamp()   # 美东冬令时 12-07 20:00
        t_sum = datetime(2026, 7, 7, 0, 0, tzinfo=timezone.utc).timestamp()    # 美东夏令时 07-06 20:00
        with mock.patch.dict(sys.modules, {"zoneinfo": None}):
            self.assertEqual(data._et_date(t_win), "2026-12-07")
            self.assertEqual(data._et_date(t_sum), "2026-07-06")
            self.assertEqual(data._et_offset_hours(date(2026, 12, 7)), -5)
            self.assertEqual(data._et_offset_hours(date(2026, 7, 6)), -4)
        with mock.patch.object(zoneinfo, "ZoneInfo", side_effect=zoneinfo.ZoneInfoNotFoundError("no tzdata")):
            self.assertEqual(data._et_date(t_win), "2026-12-07")
            self.assertEqual(data._et_date(t_sum), "2026-07-06")
            self.assertEqual(data._et_offset_hours(date(2026, 12, 7)), -5)
            self.assertEqual(data._et_offset_hours(date(2026, 7, 6)), -4)

    def test_mass_mismatched_or_bad_day_aborts_without_freezing_whole_market(self):
        """复查阻塞项 1：Grouped 大面积错日或坏数据时直接中止本轮，绝不一次性把全市场冻结进 massive_stale。"""
        # 1) recent_day 全市场错日：中止且 0 只被冻结
        self._seed_until(date(2026, 12, 4))
        t_wrong = int(datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)  # 美东 12-08（错日）

        def all_wrong(url):
            if "reference/splits" in url:
                return 200, {"status": "OK", "results": []}
            return 200, {"status": "OK", "resultsCount": len(self.everyone), "results": [
                {"T": sym, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1000, "t": t_wrong}
                for sym in self.everyone
            ]}

        now_dec8_pre = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc).timestamp()
        r1 = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", all_wrong)]),
                         sleep=no_sleep, today=date(2026, 12, 8), env={"MASSIVE_API_KEY": "k"},
                         source="massive", now=now_dec8_pre)
        self.assertFalse(r1["ok"], r1)
        self.assertEqual(r1["reason"], "massive_error")
        self.assertEqual(data.load_meta(self.home)["massive_stale"], [])
        self.assertEqual(data.load_prices(self.home, "MMM")[-1]["date"], "2026-12-04")

        # 2) 非 recent_day 历史日大面积错日：同样直接中止，不批量冻结
        now_dec15 = datetime(2026, 12, 15, 22, 0, tzinfo=timezone.utc).timestamp()
        r2 = data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", all_wrong)]),
                         sleep=no_sleep, today=date(2026, 12, 15), env={"MASSIVE_API_KEY": "k"},
                         source="massive", now=now_dec15)
        self.assertFalse(r2["ok"], r2)
        self.assertEqual(r2["reason"], "massive_error")
        self.assertEqual(data.load_meta(self.home)["massive_stale"], [])

        # 3) 全新安装（本地无任何行情）第 1 天即遇全市场错日：立刻中止，不空转 300 天
        with tempfile.TemporaryDirectory() as tmp_fresh:
            calls = {"n": 0}

            def fresh_wrong(url):
                calls["n"] += 1
                return 200, {"status": "OK", "resultsCount": len(self.everyone), "results": [
                    {"T": sym, "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.0, "v": 1000, "t": t_wrong}
                    for sym in self.everyone
                ]}

            rf = data.update(Path(tmp_fresh), RULES, fetch=FakeNet([wiki_route(), ("massive.com", fresh_wrong)]),
                             sleep=no_sleep, today=date(2026, 12, 8), env={"MASSIVE_API_KEY": "k"},
                             source="massive", now=now_dec8_pre)
            self.assertFalse(rf["ok"])
            self.assertEqual(rf["reason"], "massive_error")
            self.assertEqual(calls["n"], 1)


class MassiveRetryTest(unittest.TestCase):
    """真实走查发现：补数据要连续请求近 300 次，偶尔超时一次就整体中断。临时错误要自动重试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]

    def tearDown(self):
        self.tmp.cleanup()

    def flaky(self, bad_day, failures, status=0):
        seen = {"n": 0}

        def route(url):
            d = date.fromisoformat(url.split("/stocks/")[1][:10])
            if d == bad_day and seen["n"] < failures:
                seen["n"] += 1
                return status, b""
            return 200, massive_day(d, self.everyone)
        return route

    def run_massive(self, route, sleeps):
        return data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("massive.com", route)]),
                           sleep=sleeps.append, today=date(2026, 3, 6), env={"MASSIVE_API_KEY": "k"},
                           source="massive")

    def test_transient_timeout_is_retried(self):
        sleeps = []
        r = self.run_massive(self.flaky(date(2026, 2, 10), failures=2, status=0), sleeps)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["latest_date"], "2026-03-06")
        self.assertEqual(r["days_fetched"], r["days_planned"])

    def test_rate_limit_waits_a_full_minute(self):
        sleeps = []
        r = self.run_massive(self.flaky(date(2026, 2, 10), failures=1, status=429), sleeps)
        self.assertTrue(r["ok"], r)
        self.assertIn(60, sleeps)

    def test_persistent_failure_stops_and_reports_progress(self):
        sleeps = []
        r = self.run_massive(self.flaky(date(2026, 2, 10), failures=99, status=503), sleeps)
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "massive_error")
        self.assertLess(r["days_fetched"], r["days_planned"])
        self.assertEqual(data.load_prices(self.home, "MMM")[-1]["date"], "2026-02-09")


class ReviewFixesDataTest(unittest.TestCase):
    """独立复查（2026-12-07）提出的数据问题，逐条钉成测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.everyone = SAMPLE_TICKERS + ["SPY"] + [v["etf"] for v in RULES["sector_etfs"].values()]

    def tearDown(self):
        self.tmp.cleanup()

    def seed(self, cut="2026-04-22", lagging=None):
        data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                    sleep=no_sleep, today=date(2026, 12, 7), env={})
        for t in self.everyone:
            bars = data.load_prices(self.home, t)
            limit = lagging[1] if lagging and t == lagging[0] else cut
            data.save_prices(self.home, t, [b for b in bars if b["date"] <= limit])
        (self.home / "prices-meta.json").unlink()   # 模拟"数据是在截止那天拉的"

    def grouped(self, overrides=None, splits=None, scale=None, absent=()):
        """splits：全市场拆股记录列表；scale：{股票: 比例}，模拟 Massive 按查询时刻调整过的价格；
        absent：Massive 结果里一直没有的股票。"""
        overrides, scale = overrides or {}, scale or {}
        self.split_queries = []

        self.ticker_fetches = []

        def route(url):
            if "/v2/aggs/ticker/" in url:
                tick = url.split("/v2/aggs/ticker/")[1].split("/")[0]
                self.ticker_fetches.append(tick)
                lo, hi = url.split("/range/1/day/")[1].split("?")[0].split("/")
                if tick in absent:
                    return 200, {"status": "OK", "resultsCount": 0, "results": []}
                f = scale.get(tick, 1.0)
                rows, d = [], date.fromisoformat(lo)
                while d <= date.fromisoformat(hi):
                    if d.weekday() < 5:
                        t_ms = int(datetime(d.year, d.month, d.day, 21, 0, tzinfo=timezone.utc).timestamp() * 1000)
                        row = {"o": 104.0 * f, "h": 106.0 * f, "l": 103.0 * f, "c": 105.0 * f, "v": 1234.5, "t": t_ms}
                        row.update(overrides.get((tick, d.isoformat()), {}))
                        rows.append(row)
                    d += timedelta(days=1)
                return 200, {"status": "OK", "resultsCount": len(rows), "results": rows}
            if "reference/splits" in url:
                self.split_queries.append(url)
                q = dict(x.split("=", 1) for x in url.split("?", 1)[1].split("&"))
                lo, hi = q.get("execution_date.gte", ""), q.get("execution_date.lte", "9999")
                return 200, {"status": "OK", "results": [r for r in (splits or [])
                                                          if lo <= r["execution_date"] <= hi]}
            d = date.fromisoformat(url.split("/stocks/")[1][:10])
            payload = massive_day(d, [t for t in self.everyone if t not in absent])
            for r in payload["results"]:
                f = scale.get(r["T"], 1.0)
                for k in ("o", "h", "l", "c"):
                    r[k] *= f
                r.update(overrides.get((r["T"], d.isoformat()), {}))
            return 200, payload
        return ("massive.com", route)

    def massive(self, route, today=date(2026, 4, 28), rules=RULES, sleeps=None):
        net = FakeNet([wiki_route(), route], own_splits=True)
        self.fake_calls = net.calls
        return data.update(self.home, rules, fetch=net,
                           sleep=(sleeps.append if sleeps is not None else no_sleep), today=today,
                           env={"MASSIVE_API_KEY": "k"}, source="massive")

    # A1：落后的股票不能留下"静默缺口"
    def test_lagging_ticker_is_filled_without_gap(self):
        self.seed(lagging=("AOS", "2026-04-15"))
        r = self.massive(self.grouped())
        self.assertTrue(r["ok"], r)
        spy = [b["date"] for b in data.load_prices(self.home, "SPY") if b["date"] > "2026-04-15"]
        aos = [b["date"] for b in data.load_prices(self.home, "AOS") if b["date"] > "2026-04-15"]
        self.assertEqual(aos, spy)

    def test_ticker_lagging_beyond_cap_is_refetched_not_stitched(self):
        tight = json.loads(json.dumps(RULES))
        tight["data"]["massive_backfill_trading_days"] = 5
        self.seed(lagging=("AOS", "2026-03-02"))
        r = self.massive(self.grouped(), rules=tight)
        self.assertNotIn("AOS", r["failed_tickers"])
        bars = data.load_prices(self.home, "AOS")
        self.assertEqual(bars[-1]["date"], "2026-04-28")
        for a, b in zip(bars, bars[1:]):                               # 整段重拉，没有缺口
            self.assertEqual(data._weekdays_after(date.fromisoformat(a["date"]), date.fromisoformat(b["date"]))[0].isoformat(), b["date"])
        self.assertTrue(any("AOS" in n and "整段重拉" in n for n in r["notes_zh"]))

    def test_ticker_lagging_beyond_cap_without_refetch_is_failed(self):
        tight = json.loads(json.dumps(RULES))
        tight["data"]["massive_backfill_trading_days"] = 5
        self.seed(lagging=("AOS", "2026-03-02"))
        r = self.massive(self.grouped(absent=("AOS",)), rules=tight)
        self.assertIn("AOS", r["failed_tickers"])
        self.assertEqual(data.load_prices(self.home, "AOS")[-1]["date"], "2026-03-02")   # 没有硬接

    # A2（第三轮复核后重做）：发生拆股的股票整段重拉，不再自己算比例
    def assert_continuous(self, ticker, lo=0.9, hi=1.1):
        bars = data.load_prices(self.home, ticker)
        for a, b in zip(bars, bars[1:]):
            self.assertTrue(lo <= b["open"] / a["close"] <= hi, (ticker, a["date"], b["date"], b["open"] / a["close"]))
        return bars

    def test_split_refetches_whole_series(self):
        self.seed()
        r = self.massive(self.grouped(
            scale={"AOS": 0.1},
            splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 10, "ticker": "AOS"}]))
        self.assertTrue(r["ok"], r)
        bars = self.assert_continuous("AOS")
        self.assertAlmostEqual([b for b in bars if b["date"] == "2026-04-22"][0]["close"], 10.5)
        self.assertEqual(bars[-1]["date"], "2026-04-28")
        self.assertEqual(self.ticker_fetches, ["AOS"])
        self.assertTrue(any("拆股" in n and "AOS" in n for n in r["notes_zh"]))

    def test_halving_without_split_record_is_suspect_not_adjusted(self):
        """没有拆股记录就不重拉；一晚腰斩以上按"数据可疑"处理，不接上（备用来源模式下的取舍）。"""
        self.seed()
        before = data.load_prices(self.home, "AOS")
        r = self.massive(self.grouped(overrides={("AOS", "2026-04-23"): {"o": 50.0, "h": 52.0, "l": 49.0, "c": 50.0}}))
        after = data.load_prices(self.home, "AOS")
        self.assertEqual(after[-1]["date"], before[-1]["date"])
        self.assertAlmostEqual(after[-1]["close"], before[-1]["close"])
        self.assertIn("AOS", r["failed_tickers"])

    def test_split_in_middle_of_multi_day_catch_up(self):
        self.seed()
        r = self.massive(self.grouped(
            scale={"AOS": 0.1},
            splits=[{"execution_date": "2026-04-24", "split_from": 1, "split_to": 10, "ticker": "AOS"}]))
        self.assertTrue(r["ok"], r)
        self.assert_continuous("AOS")
        self.assertEqual(len(self.split_queries), 1)                   # 每轮只查一次

    def test_three_for_two_split(self):
        self.seed()
        self.massive(self.grouped(
            scale={"AOS": 2 / 3},
            splits=[{"execution_date": "2026-04-23", "split_from": 2, "split_to": 3, "ticker": "AOS"}]))
        self.assert_continuous("AOS")

    def test_split_query_failure_then_retry_gives_no_fake_crash(self):
        """复核第三轮：拆股查询失败的那一轮什么都不接；下一轮查到拆股就整段重拉，不会推出假的暴跌。"""
        self.seed()
        base = self.grouped(scale={"AOS": 0.5},
                            splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 2, "ticker": "AOS"}])[1]
        r1 = self.massive(("massive.com", lambda url: (503, b"") if "reference/splits" in url else base(url)))
        self.assertFalse(r1["ok"])
        self.assertEqual(data.load_prices(self.home, "MMM")[-1]["date"], "2026-04-22")   # 一天都没接
        r2 = self.massive(("massive.com", base), today=date(2026, 4, 29))
        self.assertTrue(r2["ok"], r2)
        self.assertNotIn("AOS", r2["failed_tickers"])                 # 不是靠"冻结"躲过去的
        self.assertEqual(self.assert_continuous("AOS")[-1]["date"], "2026-04-29")

    def test_rerun_is_idempotent(self):
        self.seed()
        route = self.grouped(scale={"AOS": 0.1},
                             splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 10, "ticker": "AOS"}])
        self.massive(route)
        first = data.load_prices(self.home, "AOS")
        self.massive(route)                                            # 同一天再跑一次（比如中途打断后续跑）
        self.assertEqual(data.load_prices(self.home, "AOS"), first)

    def test_split_pages_are_followed(self):
        self.seed()
        pages = {"n": 0}
        base = self.grouped(scale={"AOS": 0.1})[1]

        def route(url):
            if "reference/splits" in url:
                pages["n"] += 1
                if "cursor=" not in url:
                    return 200, {"status": "OK", "results": [{"execution_date": "2026-04-23", "split_from": 1,
                                                              "split_to": 1, "ticker": "ZZZ"}],
                                 "next_url": "https://api.massive.com/v3/reference/splits?cursor=abc"}
                return 200, {"status": "OK", "results": [{"execution_date": "2026-04-23", "split_from": 1,
                                                          "split_to": 10, "ticker": "AOS"}]}
            return base(url)
        self.massive(("massive.com", route))
        self.assertEqual(pages["n"], 2)
        self.assert_continuous("AOS")

    def test_incomplete_day_freezes_nobody(self):
        """某天只返回了一部分股票：当作"数据还没出全"，这次先停，不冻结任何股票。"""
        self.seed()
        base = self.grouped()[1]

        def route(url):
            if "/stocks/2026-04-24" in url:
                return 200, massive_day(date(2026, 4, 24), ["SPY", "MMM"])
            return base(url)
        r = self.massive(("massive.com", route))
        self.assertEqual(data.load_meta(self.home)["massive_stale"], [])
        self.assertEqual(r["latest_date"], "2026-04-23")
        self.assertTrue(any("没出全" in n for n in r["notes_zh"]))

    def test_frozen_ticker_recovers_by_refetch(self):
        self.seed()
        self.massive(self.grouped(overrides={("AOS", "2026-04-23"): {"o": 50.0, "h": 52.0, "l": 49.0, "c": 50.0}}))
        self.assertIn("AOS", data.load_meta(self.home)["massive_stale"])
        r = self.massive(self.grouped(), today=date(2026, 4, 29))
        self.assertNotIn("AOS", data.load_meta(self.home)["massive_stale"])
        self.assertNotIn("AOS", r["failed_tickers"])
        self.assertEqual(self.assert_continuous("AOS")[-1]["date"], "2026-04-29")

    # ---- 第四轮复核 ----
    @staticmethod
    def span(ticker, start, end, values):
        out, d = {}, date.fromisoformat(start)
        while d <= date.fromisoformat(end):
            if d.weekday() < 5:
                out[(ticker, d.isoformat())] = dict(values)
            d += timedelta(days=1)
        return out

    def test_real_crash_freezes_one_day_then_recovers(self):
        """真实暴跌：按天接时先冻结（可能是拆股记录还没出来），下一轮整段重拉，确认是真跌就恢复。"""
        self.seed()
        crash = self.span("AOS", "2026-04-23", "2026-05-29", {"o": 50.0, "h": 51.0, "l": 49.0, "c": 50.0})
        r1 = self.massive(self.grouped(overrides=crash))
        self.assertIn("AOS", r1["failed_tickers"])
        r2 = self.massive(self.grouped(overrides=crash), today=date(2026, 4, 29))
        self.assertNotIn("AOS", r2["failed_tickers"])
        bars = data.load_prices(self.home, "AOS")
        self.assertEqual(bars[-1]["date"], "2026-04-29")
        self.assertAlmostEqual([b for b in bars if b["date"] == "2026-04-23"][0]["open"], 50.0)   # 暴跌保留在数据里

    def test_old_big_gap_does_not_block_split_refetch(self):
        self.seed()
        old_gap = {("AOS", "2025-08-19"): {"o": 96.6, "h": 97.5, "l": 95.0, "c": 96.5}}   # 一年前 +84%（已按拆股后价位）
        r = self.massive(self.grouped(
            overrides=old_gap, scale={"AOS": 0.5},
            splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 2, "ticker": "AOS"}]))
        self.assertNotIn("AOS", r["failed_tickers"])
        self.assertEqual(data.load_prices(self.home, "AOS")[-1]["date"], "2026-04-28")

    def test_ticker_reuse_inside_whole_series_is_still_rejected(self):
        self.seed()
        reuse = self.span("AOS", "2024-01-01", "2026-01-30", {"o": 8.0, "h": 8.2, "l": 7.9, "c": 8.0})
        r = self.massive(self.grouped(
            overrides=reuse,
            splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 1, "ticker": "AOS"},
                    {"execution_date": "2026-04-24", "split_from": 1, "split_to": 2, "ticker": "AOS"}],
            scale={"AOS": 0.5}))
        self.assertIn("AOS", r["failed_tickers"])                     # 整段里有 13 倍跳变：不接受

    def test_delayed_split_record_is_caught_next_run(self):
        """3 拆 2 当天没有拆股记录（比例 0.67 不算可疑，被接上了）；第二天记录出来后，要回头发现并整段重拉。"""
        self.seed()
        self.massive(self.grouped(scale={"AOS": 2 / 3}), today=date(2026, 4, 23))
        r = self.massive(self.grouped(
            scale={"AOS": 2 / 3},
            splits=[{"execution_date": "2026-04-23", "split_from": 2, "split_to": 3, "ticker": "AOS"}]),
            today=date(2026, 4, 24))
        self.assertIn("AOS", self.ticker_fetches)
        self.assert_continuous("AOS")
        self.assertTrue(any("拆股" in n and "AOS" in n for n in r["notes_zh"]))

    def test_already_adjusted_split_is_not_refetched_again(self):
        self.seed()
        route = self.grouped(scale={"AOS": 0.1},
                             splits=[{"execution_date": "2026-04-23", "split_from": 1, "split_to": 10, "ticker": "AOS"}])
        self.massive(route)
        self.ticker_fetches.clear()
        self.massive(route, today=date(2026, 4, 29))
        self.assertNotIn("AOS", self.ticker_fetches)                   # 本地已是调整后的价格，不再重拉

    def test_recovery_slots_rotate(self):
        self.seed()
        stuck = ["ABT", "AOS", "BRK.B", "MMM", "SPY"]                  # 字母排前面、一直恢复不了
        data.save_meta(self.home, {"massive_stale": stuck + ["XLB"]})
        tried = set()
        for k in range(6):
            route = self.grouped(absent=tuple(stuck))
            self.massive(route, today=date(2026, 4, 28) + timedelta(days=k))
            tried.update(self.ticker_fetches)
        self.assertIn("XLB", tried)
        self.assertNotIn("XLB", data.load_meta(self.home)["massive_stale"])

    def test_recovery_covers_whole_frozen_list_quickly(self):
        """第五轮复核：冻结名单不变时，每轮名额往后挪 5 位，几轮就能轮完一圈（原来每轮只挪 1 位）。"""
        self.seed()
        frozen = SAMPLE_TICKERS + ["SPY", "XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP"]   # 12 只
        data.save_meta(self.home, {"massive_stale": frozen})
        tried = set()
        for k in range(3):                                             # 3 个交易日（周二到周四）
            self.massive(self.grouped(absent=tuple(frozen)), today=date(2026, 4, 28) + timedelta(days=k))
            tried.update(self.ticker_fetches)
        self.assertEqual(tried, set(frozen))

    def test_old_incomplete_day_does_not_stall_forever(self):
        self.seed()
        base = self.grouped()[1]

        def route(url):
            if "/stocks/2026-04-23" in url:
                return 200, massive_day(date(2026, 4, 23), ["SPY", "MMM"])
            return base(url)
        r = self.massive(("massive.com", route), today=date(2026, 5, 6))   # 04-23 已经是很多天前
        self.assertEqual(r["latest_date"], "2026-05-06")
        self.assertFalse(any("没出全" in n for n in r["notes_zh"]))

    def test_new_member_is_backfilled_by_refetch(self):
        self.seed()
        (self.home / "prices" / "AOS.json").unlink()                  # 模拟新进标普、本地没有数据
        r = self.massive(self.grouped())
        self.assertNotIn("AOS", r["failed_tickers"])
        self.assertGreaterEqual(len(data.load_prices(self.home, "AOS")), RULES["min_history_days"])

    def test_refetch_never_reaches_past_free_history(self):
        long = json.loads(json.dumps(RULES))
        long["data"]["daily_range"] = "5y"
        self.seed()
        self.massive(self.grouped(scale={"AOS": 0.1}, splits=[
            {"execution_date": "2026-04-23", "split_from": 1, "split_to": 10, "ticker": "AOS"}]), rules=long)
        starts = [u.split("/range/1/day/")[1].split("/")[0] for u in self.fake_calls if "/v2/aggs/ticker/" in u]
        self.assertTrue(starts)
        for st in starts:
            self.assertGreaterEqual((date(2026, 4, 28) - date.fromisoformat(st)).days, 0)
            self.assertLessEqual((date(2026, 4, 28) - date.fromisoformat(st)).days, 2 * 365)

    def test_suspect_jump_thresholds_have_margin(self):
        """复核第三轮：2 拆 1 查不到记录时比例约 0.5，不能刚好落在边界内被接上。"""
        self.seed()
        r = self.massive(self.grouped(overrides={("AOS", "2026-04-23"): {"o": 53.0, "h": 54.0, "l": 52.0, "c": 53.0}}))
        self.assertIn("AOS", r["failed_tickers"])

    # 复核新问题：一直拿不到数据的股票记为失败，不再拖住补数起点
    def test_ticker_absent_from_massive_is_failed_and_does_not_pin_start(self):
        self.seed()
        r1 = self.massive(self.grouped(absent=("AOS",)), today=date(2026, 4, 28))
        self.assertIn("AOS", r1["failed_tickers"])
        self.assertTrue(any("AOS" in n for n in r1["notes_zh"]))
        r2 = self.massive(self.grouped(absent=("AOS",)), today=date(2026, 4, 29))
        self.assertEqual(r2["days_planned"], 1)                        # 只补新的一天，不从 AOS 那天重拉
        self.assertIn("AOS", r2["failed_tickers"])

    # 真实走查发现：备用来源按代码逐日拼接，代码换手（另一只证券先用这个代码）会拼出假的 13 倍跳变
    def test_ticker_reuse_jump_is_not_stitched(self):
        self.seed()
        r = self.massive(self.grouped(overrides={(t, d): {"o": 1300.0, "h": 1320.0, "l": 1290.0, "c": 1310.0}
                                                 for t in ("AOS",) for d in ("2026-04-24", "2026-04-27", "2026-04-28")}))
        dates = [b["date"] for b in data.load_prices(self.home, "AOS")]
        self.assertEqual(dates[-1], "2026-04-23")                  # 跳变那天起不再接
        self.assertIn("AOS", r["failed_tickers"])
        self.assertTrue(any("AOS" in n and "代码换手" in n for n in r["notes_zh"]))

    def test_large_but_plausible_move_is_kept(self):
        self.seed()
        self.massive(self.grouped(overrides={("AOS", "2026-04-23"): {"o": 180.0, "h": 190.0, "l": 175.0, "c": 185.0}}))
        self.assertIn("2026-04-23", [b["date"] for b in data.load_prices(self.home, "AOS")])

    def test_yahoo_success_clears_massive_stale_mark(self):
        self.seed()
        self.massive(self.grouped(absent=("AOS",)), today=date(2026, 4, 28))
        data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                    sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertNotIn("AOS", data.load_meta(self.home).get("massive_stale", []))

    def test_not_yet_available_is_in_summary(self):
        self.seed()
        base = self.grouped()[1]
        r = self.massive(("massive.com", lambda url: (403, b"") if "/stocks/2026-04-28" in url else base(url)))
        self.assertIn("还没开放", r["summary_zh"])

    def test_odd_payload_shapes_do_not_abort_run(self):
        self.seed()
        status, bars = data.fetch_yahoo_bars("X", "2y", lambda url, headers=None: (
            200, json.dumps({"chart": {"result": [None]}}).encode()))
        self.assertEqual(bars, [])
        r = self.massive(("massive.com", lambda url: (200, b"[1, 2]")))
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "massive_error")

    # B3：价格为 0 的日线要剔除
    def test_zero_prices_are_dropped(self):
        p = yahoo_payload(n=3)
        p["chart"]["result"][0]["indicators"]["quote"][0]["low"][1] = 0
        self.assertEqual(len(data.parse_yahoo_chart(p)), 2)
        self.seed()
        self.massive(self.grouped(overrides={("AOS", "2026-04-23"): {"l": 0.0}}))
        self.assertNotIn("2026-04-23", [b["date"] for b in data.load_prices(self.home, "AOS")])

    # B4：备用来源缺数据太多也要判失败（已补的照常保存）
    def test_massive_too_many_missing_is_not_ok(self):
        tight = json.loads(json.dumps(RULES))
        tight["data"]["massive_backfill_trading_days"] = 10
        tight["data"]["max_failures"] = 1
        r = self.massive(self.grouped(), today=date(2026, 3, 6), rules=tight)   # 全新安装只补 10 天，不够 60 天
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "too_many_failures")
        self.assertTrue(data.load_prices(self.home, "MMM"))

    # B5：最近一天被拒（数据还没开放）不算整轮失败
    def test_latest_day_not_yet_available_is_not_an_error(self):
        self.seed()
        base = self.grouped()[1]

        def route(url):
            if "/stocks/2026-04-28" in url:
                return 403, b""
            return base(url)
        r = self.massive(("massive.com", route))
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["latest_date"], "2026-04-27")
        self.assertTrue(any("还没开放" in n for n in r["notes_zh"]))

    # B1：Yahoo 跑到中途才开始拒绝，也要判定为"被拒"并改用备用来源
    def test_yahoo_blocked_midway_switches_to_massive(self):
        self.seed()
        seen = {"n": 0}

        def yahoo(url):
            seen["n"] += 1
            return (200, yahoo_payload()) if seen["n"] <= 3 else (429, b"")
        tight = json.loads(json.dumps(RULES))
        tight["data"]["yahoo_block_consecutive_failures"] = 5
        r = data.update(self.home, tight, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo),
                                                         self.grouped()]),
                        sleep=no_sleep, today=date(2026, 4, 28), env={"MASSIVE_API_KEY": "k"})
        self.assertEqual(r["source"], "massive", r)

    # B8：被强制打断留下的临时目录，下次运行时清理
    def test_stale_staging_dirs_are_cleaned(self):
        import os
        import time
        old, busy = self.home / ".staging-old", self.home / ".staging-busy"
        for d in (old, busy):
            d.mkdir(parents=True)
            (d / "X.json").write_text("[]")
        seven_hours_ago = time.time() - 7 * 3600
        os.utime(str(old), (seven_hours_ago, seven_hours_ago))
        data.update(self.home, RULES, fetch=FakeNet([wiki_route(), ("finance.yahoo.com", yahoo_ok)]),
                    sleep=no_sleep, today=date(2026, 12, 7), env={})
        self.assertFalse(old.exists())
        self.assertTrue(busy.exists())             # 可能是另一个正在跑的任务在用，不能删


class NetRobustnessTest(unittest.TestCase):
    # B2：传输中途断开之类的异常不能让整轮崩溃
    def test_incomplete_read_returns_status_zero(self):
        import http.client
        from unittest import mock
        with mock.patch("urllib.request.urlopen", side_effect=http.client.IncompleteRead(b"")):
            self.assertEqual(data.net.http_get("https://example.invalid/x"), (0, b""))

    def test_weird_yahoo_body_counts_as_one_failure(self):
        bad = {"chart": {"result": [{"timestamp": ["oops"], "indicators": {"quote": [
            {"open": [1], "high": [1], "low": [1], "close": [1], "volume": [1]}]}}]}}
        status, bars = data.fetch_yahoo_bars("X", "2y", lambda url, headers=None: (200, json.dumps(bad).encode()))
        self.assertNotEqual(status, 200)
        self.assertEqual(bars, [])


class SessionCheckTest(unittest.TestCase):
    # B6：交易时段信息和时钟只要有一个认为没收盘，就丢掉当天
    def test_either_check_saying_unfinished_drops_bar(self):
        p = yahoo_payload(n=3)
        last_open = p["chart"]["result"][0]["timestamp"][-1]
        p["chart"]["result"][0]["meta"] = {"currentTradingPeriod": {"regular": {
            "start": last_open, "end": last_open + 3600}}}
        self.assertEqual(len(data.parse_yahoo_chart(p, now=last_open + 2 * 3600)), 2)


class SelfcheckTest(unittest.TestCase):
    def test_reports_each_item_with_fix_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            net = FakeNet([("finance.yahoo.com", (429, b""))])
            r = data.selfcheck(Path(tmp), RULES, fetch=net, env={})
            items = {i["item"]: i for i in r["items"]}
            self.assertEqual(items["python"]["status"], "ok")
            self.assertEqual(items["home"]["status"], "ok")
            self.assertEqual(items["rules"]["status"], "ok")
            self.assertEqual(items["yahoo"]["status"], "fail")
            self.assertEqual(items["massive_key"]["status"], "warn")
            self.assertEqual(items["finnhub_key"]["status"], "warn")
            self.assertEqual(items["prices"]["status"], "warn")
            self.assertFalse(r["ready"])
            for i in r["items"]:
                if i["status"] != "ok":
                    self.assertTrue(i["fix_zh"], i)

    def test_three_states_no_keys_no_data_and_source_blocked(self):
        """T10 验收：没钥匙、没数据、来源不通三种状态下自检都给出清晰修复提示。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # 状态 1：Yahoo 通，但没配任何钥匙、也没数据 -> ready=True，但三项给出清晰提醒
            r1 = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]), env={})
            self.assertTrue(r1["ready"])
            it1 = {i["item"]: i for i in r1["items"]}
            self.assertEqual(it1["finnhub_key"]["status"], "warn")
            self.assertIn("FINNHUB_API_KEY", it1["finnhub_key"]["fix_zh"])
            self.assertEqual(it1["universe"]["status"], "warn")
            self.assertEqual(it1["prices"]["status"], "warn")

            # 状态 2：配齐钥匙但仍没数据 -> finnhub_key / massive_key 为 ok，仅缺数据给提醒
            r2 = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"})
            self.assertTrue(r2["ready"])
            it2 = {i["item"]: i for i in r2["items"]}
            self.assertEqual(it2["finnhub_key"]["status"], "ok")
            self.assertEqual(it2["massive_key"]["status"], "ok")
            self.assertEqual(it2["prices"]["status"], "warn")

            # 状态 3：来源不通（Yahoo 429 且无 Massive 钥匙）-> ready=False，明确给修复办法
            r3 = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", (429, b""))]),
                                env={"FINNHUB_API_KEY": "f"})
            self.assertFalse(r3["ready"])
            self.assertIn("暂时不能使用", r3["summary_zh"])
            self.assertIn("massive.com", {i["item"]: i for i in r3["items"]}["yahoo"]["fix_zh"])

    def test_stale_prices_and_corrupt_universe_give_warnings(self):
        """行情过旧（落后超过 7 天）和名单损坏都给出大白话修复提示。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            data._write_json_atomic(home / "universe.json", {
                "updated": "2026-12-01",
                "members": [{"ticker": "AAPL", "name": "Apple", "sector": "Information Technology"}],
            })
            data.save_prices(home, "AAPL", [{"date": "2026-11-20", "open": 100.0, "high": 101.0,
                                             "low": 99.0, "close": 100.0, "volume": 1000000}])
            r_fresh = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                     env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                     today=date(2026, 11, 24))
            it_fresh = {i["item"]: i for i in r_fresh["items"]}
            self.assertEqual(it_fresh["prices"]["status"], "ok")

            r_stale = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                     env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                     today=date(2026, 12, 7))
            it_stale = {i["item"]: i for i in r_stale["items"]}
            self.assertEqual(it_stale["prices"]["status"], "warn")
            self.assertIn("update", it_stale["prices"]["fix_zh"])

            (home / "universe.json").write_text("{bad json", encoding="utf-8")
            r_bad = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                   env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                   today=date(2026, 12, 7))
            it_bad = {i["item"]: i for i in r_bad["items"]}
            self.assertEqual(it_bad["universe"]["status"], "warn")
            self.assertIn("update --universe", it_bad["universe"]["fix_zh"])

    def test_selfcheck_and_universe_resilience_on_malformed_data_and_permissions(self):
        """T13 复查阻塞项 2/3/4：坏名单、坏行情、未来日期、权限受限均不崩溃且可恢复。"""
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # 1) 损坏的 universe.json 可经 ensure_universe 恢复，不再崩溃
            (home / "universe.json").write_text("{bad json", encoding="utf-8")
            uni = data.ensure_universe(home, RULES, fetch=FakeNet([("wikipedia.org", (200, FIXTURE_HTML))]),
                                       today=date(2026, 12, 7), force=True)
            self.assertTrue(uni["refreshed"])
            self.assertEqual(len(uni["members"]), len(SAMPLE_TICKERS))

            # 缺 members 字段的同月 JSON 也会触发重建而非原样返回
            (home / "universe.json").write_text('{"updated": "2026-12-07"}', encoding="utf-8")
            uni2 = data.ensure_universe(home, RULES, fetch=FakeNet([("wikipedia.org", (200, FIXTURE_HTML))]),
                                        today=date(2026, 12, 7), force=False)
            self.assertTrue(uni2["refreshed"])
            self.assertEqual(len(uni2["members"]), len(SAMPLE_TICKERS))

            # 2) ticker=null / 坏行情文件 / 非 ISO 日期 / 未来异常日期均不崩
            (home / "universe.json").write_text('{"updated":"2026-12-07","members":[{"ticker":null}]}', encoding="utf-8")
            (home / "prices").mkdir(exist_ok=True)
            (home / "prices" / "AAPL.json").write_text('[{}]', encoding="utf-8")
            r_null = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                    env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                    today=date(2026, 12, 7))
            self.assertEqual({i["item"]: i for i in r_null["items"]}["universe"]["status"], "warn")

            # 合法名单 + 坏行情 / 非 ISO 日期
            data._write_json_atomic(home / "universe.json", {
                "updated": "2026-12-07",
                "members": [{"ticker": "AAPL", "name": "Apple", "sector": "Information Technology"}],
            })
            (home / "prices" / "AAPL.json").write_text('[{"date":"not-a-date","close":100}]', encoding="utf-8")
            self.assertIsNone(data.latest_date(home, ["AAPL"]))
            r_badbar = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                      env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                      today=date(2026, 12, 7))
            self.assertEqual({i["item"]: i for i in r_badbar["items"]}["prices"]["status"], "warn")

            # 未来异常日期标 warn，绝不亮绿灯 ok
            data.save_prices(home, "AAPL", [{"date": "2099-01-01", "open": 100.0, "high": 101.0,
                                             "low": 99.0, "close": 100.0, "volume": 1000000}])
            r_future = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                      env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                      today=date(2026, 12, 7))
            self.assertEqual({i["item"]: i for i in r_future["items"]}["prices"]["status"], "warn")

            # load_meta 遇到列表 [] 不崩
            (home / "prices-meta.json").write_text("[]", encoding="utf-8")
            self.assertEqual(data.load_meta(home), {"massive_stale": []})

            # 3) 目录权限受限时（非 root 环境）selfcheck 不崩溃
            if os.geteuid() != 0:
                locked = home / "locked_home"
                locked.mkdir()
                locked.chmod(0o000)
                try:
                    r_lock = data.selfcheck(locked, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                            env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                            today=date(2026, 12, 7))
                    self.assertFalse(r_lock["ready"])
                    self.assertEqual({i["item"]: i for i in r_lock["items"]}["home"]["status"], "fail")
                finally:
                    locked.chmod(0o700)

                prices_dir = home / "prices"
                prices_dir.chmod(0o000)
                try:
                    r_plock = data.selfcheck(home, RULES, fetch=FakeNet([("finance.yahoo.com", yahoo_ok)]),
                                             env={"MASSIVE_API_KEY": "m", "FINNHUB_API_KEY": "f"},
                                             today=date(2026, 12, 7))
                    p_item = {i["item"]: i for i in r_plock["items"]}["prices"]
                    self.assertEqual(p_item["status"], "warn")
                    self.assertIn("权限", p_item["detail_zh"] + p_item["fix_zh"])
                finally:
                    prices_dir.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
