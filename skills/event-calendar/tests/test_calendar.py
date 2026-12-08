"""宏观纪要/别名归并、中后段撞车、三态未知标志与 CLI 契约回归测试。"""

import datetime
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from callib import calendar_core, cli


class TestCalendarCoreAndCLI(unittest.TestCase):
    def test_fomc_meeting_minutes_and_aliases_matched(self):
        # 回归 P0-1 & P1-3：FOMC Meeting Minutes、Non-Farm Payrolls、Consumer Price Index 全部命中；周度 ADP 过滤
        calibrated = {
            "2026-07-08": [{"event_name": "FOMC Meeting Minutes", "time_et": "14:00", "consensus": None, "previous": None, "actual": None}],
            "2026-07-10": [
                {"event_name": "Non-Farm Payrolls", "time_et": "08:30", "consensus": "180K", "previous": "175K", "actual": None},
                {"event_name": "ADP Employment Change Weekly", "time_et": "08:15", "consensus": None, "previous": "21K", "actual": None},
            ],
            "2026-12-10": [
                {"event_name": "Core CPI", "time_et": "08:30", "consensus": "0.2%", "previous": "0.3%", "actual": None},
                {"event_name": "Core CPI", "time_et": "08:30", "consensus": "2.9%", "previous": "2.6%", "actual": None},
                {"event_name": "Core CPI Index", "time_et": "08:30", "consensus": None, "previous": "339.9", "actual": None},
                {"event_name": "CPI", "time_et": "08:30", "consensus": "3.7%", "previous": "3.7%", "actual": None},
            ],
        }
        evs = calendar_core.classify_and_merge_nasdaq_macro(calibrated, include_medium=True)
        subtypes = {e["subtype"] for e in evs}
        self.assertIn("fomc_minutes", subtypes)
        self.assertIn("nfp", subtypes)
        self.assertNotIn("adp", subtypes)  # 周度 ADP 不误入月度 ADP

        # CPI 明细多样性排序：前 3 条必须同时包含 Core CPI 和 CPI
        cpi_ev = [e for e in evs if e["subtype"] == "cpi"][0]
        top_names = [it["name"] for it in cpi_ev["details"]["items"][:3]]
        self.assertIn("CPI", top_names)
        self.assertIn("Core CPI", top_names)

    def test_detect_collisions_future_from_and_midwindow_cluster(self):
        # 回归 P1-4：未来 --from 不写「未来 48 小时/0天后」，且中后段宏观隔日撞车能被检测
        events = [
            {"date": "2027-01-10", "category": "earnings", "subtype": "earnings", "importance": "high", "title": "AAA 财报", "ticker": "AAA"},
            {"date": "2027-01-15", "category": "macro", "subtype": "cpi", "importance": "high", "title": "美国 CPI", "ticker": None},
            {"date": "2027-01-16", "category": "macro", "subtype": "retail", "importance": "high", "title": "美国零售销售", "ticker": None},
            {"date": "2027-01-12", "category": "dividend", "subtype": "ex_dividend", "importance": "medium", "title": "TSM 除息 1", "ticker": "TSM"},
            {"date": "2027-01-12", "category": "dividend", "subtype": "ex_dividend", "importance": "medium", "title": "TSM 除息 2", "ticker": "TSM"},
        ]
        warnings = calendar_core.detect_collisions(
            events, ref_date=datetime.date(2027, 1, 10), actual_today=datetime.date(2026, 12, 8)
        )
        codes = [w["code"] for w in warnings]
        self.assertIn("MIDWINDOW_MACRO_CLUSTER", codes)
        # 同日同标的除息只告警 1 次
        self.assertEqual(codes.count("UPCOMING_EX_DIV_14D"), 1)
        # 未来窗口文案不写「0 天后」
        all_msg = "\n".join(w["message"] for w in warnings)
        self.assertNotIn("0 天后", all_msg)
        self.assertIn("窗口起始当日", all_msg)

    def test_check_window_tristate_unknown_when_unconfigured_or_truncated(self):
        # 回归 P0-5：未配钥匙或窗口截断时 crosses_* 必须为 None（未知）而非 false
        with mock.patch("callib.sources.fetch_fomc_events", return_value=[]), \
             mock.patch("callib.sources.fetch_nasdaq_macro_window", return_value=({}, -1, "ok", [])), \
             mock.patch("callib.sources.fetch_finnhub_earnings", return_value=([], {"status": "unconfigured", "note": "未配置"})), \
             mock.patch("callib.sources.fetch_massive_dividends", return_value=([], {"status": "ok", "note": "ok"})):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main([
                    "check-window", "TSM", "--from", "2026-12-08", "--expiry", "2027-06-18",
                    "--max-days", "120", "--json",
                ])
            self.assertEqual(rc, 0)
            rep = json.loads(buf.getvalue())
            sp = rep["option_window_split"]
            self.assertTrue(sp["is_truncated"])
            self.assertIsNone(sp["crosses_earnings"])
            self.assertIsNone(sp["crosses_ex_dividend"])
            self.assertIsNone(sp["crosses_fomc"])

    def test_cli_validation_and_json_top_level_safety(self):
        bad_cases = [
            ["upcoming", "--days", "0", "--json"],
            ["upcoming", "--tickers", " , ", "--json"],
            ["upcoming", "--tickers", "BRK.", "--json"],
            ["upcoming", "--from", "2026/12/08", "--json"],
            ["check-window", "TSM", "--expiry", "2026-12-01", "--from", "2026-12-08", "--json"],
            ["check-window", "TSM", "--json"],
        ]
        for argv in bad_cases:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(argv)
            self.assertEqual(rc, cli.EXIT_INPUT_ERR, "退出码应为 3: {}".format(argv))
            data = json.loads(buf.getvalue())
            self.assertFalse(data["ok"])

        # 顶层未预期异常兜底维持 --json 契约
        with mock.patch("callib.cli.cmd_macro", side_effect=RuntimeError("boom")):
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main(["macro", "--json"])
            self.assertEqual(rc2, cli.EXIT_DATA_ERR)
            self.assertFalse(json.loads(buf2.getvalue())["ok"])

    def test_format_calendar_handles_string_revenue_without_crashing(self):
        # 回归 P1-2：字符串 revenue_estimate 渲染绝不崩溃
        rep = {
            "window": {"start_date": "2026-12-08", "end_date": "2026-12-22"},
            "tickers": ["TSM"],
            "events": [{
                "date": "2026-12-10", "et_label": "2026-12-10 08:00 EST", "beijing_label": "2026-12-10 21:00 北京",
                "category": "earnings", "importance": "high", "title": "TSM 财报", "source": "finnhub",
                "details": {"eps_estimate": 2.4, "revenue_estimate": "26500000000"},
            }],
            "collision_warnings": [],
            "sources_status": {},
            "notes": [],
            "disclaimer": "不构成买卖建议",
        }
        zh = calendar_core.format_calendar_zh(rep)
        self.assertIn("26,500,000,000", zh)


if __name__ == "__main__":
    unittest.main()
