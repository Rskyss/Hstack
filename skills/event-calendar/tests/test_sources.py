"""四大数据源解析、FOMC 防错配、Nasdaq 日期+夏令时双校准与并发缺失日回报回归测试。"""

import datetime
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from callib import sources


class TestSourcesParsers(unittest.TestCase):
    def test_parse_fomc_html_hardening(self):
        # 回归 P0-6：注释剥离、en-dash、脚注 (1) 不污染日期、缺 date 不跨行吞噬、canceled 过滤
        sample = """
        <!-- 2099 FOMC Meetings <div class="fomc-meeting__month"><strong>Jan</strong></div> -->
        <div class="panel-heading"><h4>2026 FOMC Meetings</h4></div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>March</strong></div>
            <!-- 故意缺少 date 模拟畸形行，绝不能吞下一行 April 的日期 -->
        </div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>April–May</strong></div>
            <div class="fomc-meeting__date">30-1* (1)</div>
        </div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>June</strong></div>
            <div class="fomc-meeting__date">16-17* (2)</div>
        </div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>July</strong></div>
            <div class="fomc-meeting__date">28-29 (canceled)</div>
        </div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>December</strong></div>
            <div class="fomc-meeting__date">8-9*</div>
        </div>
        <div class="panel-heading"><h4>2027 FOMC Meetings</h4></div>
        <div class="fomc-meeting">
            <div class="fomc-meeting__month"><strong>January</strong></div>
            <div class="fomc-meeting__date">26-27</div>
        </div>
        """
        events = sources.parse_fomc_html(sample)
        dates = [e["date"] for e in events]
        self.assertEqual(dates, ["2026-05-01", "2026-06-17", "2026-12-09", "2027-01-27"])
        # 确认 March 没吞掉 April 的日期，也没解析出 2026-07-01 或 2099
        self.assertNotIn("2026-03-29", dates)
        self.assertNotIn("2026-07-01", dates)

    def test_nasdaq_dst_hour_calibration(self):
        # 回归 P0-2：夏令时 Nasdaq 输出 07:30 CPI / 13:00 FOMC，必须校准回 08:30 EDT / 14:00 EDT
        dst_day = datetime.date(2026, 6, 10)
        shifted = sources._apply_hour_shift_to_rows(
            dst_day,
            [
                {"event_name": "CPI", "time_et": "07:30"},
                {"event_name": "Late Event", "time_et": "23:30"},
            ],
        )
        self.assertEqual(shifted[0][0], dst_day)
        self.assertEqual(shifted[0][1]["time_et"], "08:30")
        # 23:30 + 1h 正确跨午夜进位到次日 00:30
        self.assertEqual(shifted[1][0], datetime.date(2026, 6, 11))
        self.assertEqual(shifted[1][1]["time_et"], "00:30")

        # 冬令时 08:30 不应再加 1 小时
        win_day = datetime.date(2026, 12, 10)
        shifted_w = sources._apply_hour_shift_to_rows(
            win_day, [{"event_name": "CPI", "time_et": "08:30"}]
        )
        self.assertEqual(shifted_w[0][1]["time_et"], "08:30")

    def test_detect_nasdaq_offset_three_modes(self):
        # FOMC 锚点：-1 / 0 / +1
        off1, _, v1 = sources.detect_nasdaq_date_offset(
            {"2026-12-10": [{"event_name": "Fed Interest Rate Decision", "time_et": "14:00"}]},
            fomc_decision_dates={"2026-12-09"},
        )
        self.assertEqual((off1, v1), (-1, True))

        off2, _, v2 = sources.detect_nasdaq_date_offset(
            {"2026-12-09": [{"event_name": "FOMC Statement", "time_et": "14:00"}]},
            fomc_decision_dates={"2026-12-09"},
        )
        self.assertEqual((off2, v2), (0, True))

        off3, _, v3 = sources.detect_nasdaq_date_offset(
            {"2026-12-08": [{"event_name": "Fed Interest Rate Decision", "time_et": "14:00"}]},
            fomc_decision_dates={"2026-12-09"},
        )
        self.assertEqual((off3, v3), (1, True))

        # 周末空档 +1 模式（周五/周六=0，周日>=3）
        raw_p1 = {
            "2026-12-11": [],
            "2026-12-12": [],
            "2026-12-13": [{"event_name": f"E{i}", "time_et": "08:30"} for i in range(4)],
        }
        off4, _, v4 = sources.detect_nasdaq_date_offset(raw_p1)
        self.assertEqual((off4, v4), (1, True))

    def test_fetch_nasdaq_window_covers_plus1_start_and_reports_missing_days(self):
        # 回归 P0-4：offset=+1 时仍覆盖 start_date（0DTE），且单日失败如实返回 missing_dates
        start_d = datetime.date(2026, 12, 9)
        end_d = datetime.date(2026, 12, 10)

        def fake_fetch(dates, timeout=15):
            ok = {}
            failed = []
            for d in dates:
                ds = d.isoformat()
                if ds == "2026-12-08":
                    ok[ds] = [{"event_name": "Fed Interest Rate Decision", "time_et": "14:00", "consensus": None, "previous": None, "actual": None}]
                elif ds == "2026-12-09":
                    failed.append(ds)  # 对应 offset=+1 时的 12-10 缺失
                else:
                    ok[ds] = []
            return ok, failed

        with mock.patch("callib.sources._fetch_nasdaq_dates_concurrent", side_effect=fake_fetch):
            cal, off, _, missing = sources.fetch_nasdaq_macro_window(
                start_d, end_d, fomc_decision_dates={"2026-12-09"}
            )
        self.assertEqual(off, 1)
        self.assertIn("2026-12-09", cal)
        self.assertEqual(missing, ["2026-12-10"])

    def test_finnhub_and_massive_defensive_parsing(self):
        # 非法日期、范围外记录、bool 金额、字符串金额、不匹配 ticker 均安全处理
        f_payload = {
            "earningsCalendar": [
                {"symbol": "TSM", "date": "bad-date", "hour": "bmo"},
                {"symbol": "TSM", "date": "2026-12-10", "hour": "bmo", "quarter": 4, "year": 2026, "revenueEstimate": "26500000000"},
                {"symbol": "TSM", "date": "2027-05-01", "hour": "bmo"},
            ]
        }
        fe = sources.parse_finnhub_earnings_payload(
            f_payload, {"TSM"}, datetime.date(2026, 12, 8), datetime.date(2026, 12, 22)
        )
        self.assertEqual(len(fe), 1)
        self.assertAlmostEqual(fe[0]["details"]["revenue_estimate"], 26500000000.0)

        m_payload = {
            "results": [
                {"ticker": "OTHER", "ex_dividend_date": "2026-12-10", "cash_amount": 1.5},
                {"ticker": "TSM", "ex_dividend_date": "2026-12-10", "cash_amount": True, "currency": "USD"},
                {"ticker": "TSM", "ex_dividend_date": "2026-12-11", "cash_amount": "1.06", "currency": "USD", "dividend_type": "CD"},
            ]
        }
        me = sources.parse_massive_dividends_payload(
            m_payload, "TSM", datetime.date(2026, 12, 8), datetime.date(2026, 12, 22)
        )
        self.assertEqual(len(me), 2)
        self.assertIsNone(me[0]["details"]["cash_amount"])  # bool 绝不被当成 1.0
        self.assertAlmostEqual(me[1]["details"]["cash_amount"], 1.06)


if __name__ == "__main__":
    unittest.main()
