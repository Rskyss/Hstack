"""情景精算、低 IV 钳位、盘中延迟重定价、CLI 校验与 JSON 契约全套回归测试。"""

import datetime
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from optlib import cli, scenario


class TestScenarioAndCLI(unittest.TestCase):
    def test_today_et_winter_and_summer_dst(self):
        d_winter = scenario.today_et(datetime.datetime(2026, 12, 8, 3, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual(d_winter, datetime.date(2026, 12, 7))
        d_summer = scenario.today_et(datetime.datetime(2026, 7, 10, 4, 30, tzinfo=datetime.timezone.utc))
        self.assertEqual(d_summer, datetime.date(2026, 7, 10))

    def test_low_iv_clamping_never_increases_iv_or_alters_unchanged_column(self):
        # 回归 P0-6：iv = 2% 时，IV不变必须仍为 2%，压降列必须 <= 2%
        rep = scenario.build_scenario_report(
            ticker="LOWV", option_type="call", strike=100.0, dte=60,
            eval_spot=100.0, entry_premium=1.0, iv=0.02,
        )
        self.assertLessEqual(rep["inputs"]["crush_test_iv"], 0.02)
        cols = {c["iv_shift"]: c for c in rep["iv_matrix_columns"]}
        self.assertAlmostEqual(cols[0.0]["iv"], 0.02, places=5)
        self.assertFalse(cols[0.0]["clamped"])
        self.assertLessEqual(cols[-0.10]["iv"], 0.02)
        self.assertIn("下限", cols[-0.15]["label"])

        # iv = 4% 时止盈表 crush_test_iv 绝不可反向抬高到 5%
        rep4 = scenario.build_scenario_report(
            ticker="LOWV", option_type="call", strike=100.0, dte=60,
            eval_spot=100.0, entry_premium=1.5, iv=0.04,
        )
        self.assertLessEqual(rep4["inputs"]["crush_test_iv"], 0.04)

    def test_put_mirror_moves_and_unrecoverable_breakeven(self):
        rep = scenario.build_scenario_report(
            ticker="PUTX", option_type="put", strike=20.0, dte=30,
            eval_spot=15.0, entry_premium=25.0, iv=0.50,
        )
        self.assertIsNone(rep["anchors"]["breakeven_spot"])
        moves = [r["spot_move_pct"] for r in rep["time_matrix"]]
        self.assertEqual(moves, [-0.20, -0.15, -0.10, -0.05, 0.0, 0.05, 0.10])
        zh = scenario.format_scenario_zh(rep)
        self.assertIn("到期不可回本", zh)

    def test_intraday_delay_repricing_and_override_consistency(self):
        # 回归 P0-4：盘中 Market Open 延迟错配仍须重定价；手动覆写 --spot/--entry/--iv 不混拼旧重定价且保留 MANUAL_IV
        fake_stock = {
            "ticker": "TSM", "asset_class": "stocks", "company_name": "TSMC",
            "market_status": "Market Open",
            "primary": {"price": 345.90, "timestamp": "Dec 8, 2026 10:15 AM ET", "is_real_time": True},
            "secondary": {"price": 340.75, "timestamp": "Closed at Dec 7, 2026 4:00 PM ET", "is_real_time": False},
            "regular_close": 340.75, "regular_close_timestamp": "Closed at Dec 7, 2026 4:00 PM ET",
        }
        fake_chain = {
            "ticker": "TSM", "asset_class": "stocks",
            "chain_spot": 340.75, "chain_as_of": "2026-12-08",
            "expiry_ranges": [],
            "contracts": [{
                "ticker": "TSM", "option_type": "call", "expiry": "2027-02-19",
                "strike": 370.0, "bid": 16.85, "ask": 17.60, "mid": 17.225,
                "last": 17.38, "quote_status": "two_sided", "volume": 373,
                "open_interest": 1106, "spread_pct": 0.0435,
            }],
        }
        with mock.patch("optlib.nasdaq.fetch_stock_info", return_value=fake_stock), \
             mock.patch("optlib.nasdaq.fetch_option_chain", return_value=fake_chain), \
             mock.patch("optlib.nasdaq.fetch_option_greeks", return_value=None):
            # 1) 盘中延迟偏离必须触发 INTRADAY_DELAY_REPRICED 并按重定价作为 entry
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["scenario", "TSM", "--expiry", "2027-02-19", "--strike", "370", "--type", "call", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            codes = {f["code"] for f in out["risk_flags"]}
            self.assertIn("INTRADAY_DELAY_REPRICED", codes)
            self.assertGreater(out["inputs"]["entry_premium"], 18.5)

            # 2) 手动覆写 --spot 380 --entry 25 --iv 0.60 不得混拼旧盘前重定价，且必含 MANUAL_IV
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli.main([
                    "scenario", "TSM", "--expiry", "2027-02-19", "--strike", "370", "--type", "call",
                    "--spot", "380", "--entry", "25", "--iv", "0.60", "--json",
                ])
            self.assertEqual(rc2, 0)
            out2 = json.loads(buf2.getvalue())
            self.assertIsNone(out2["market_meta"]["repricing"])
            codes2 = {f["code"] for f in out2["risk_flags"]}
            self.assertIn("MANUAL_IV", codes2)

    def test_cli_validation_exit_code_3_and_json_contract(self):
        # 回归 P0-5 & P1-1：所有参数错误均返回 EXIT_INPUT_ERR (3) 且输出合法 JSON
        bad_cases = [
            ["scenario", "TSM", "--offline", "--expiry", "2027/02/19", "--strike", "370", "--type", "call", "--spot", "345", "--iv", "0.45", "--json"],
            ["scenario", "TSM", "--offline", "--expiry", "2020-01-01", "--strike", "370", "--type", "call", "--spot", "345", "--iv", "0.45", "--json"],
            ["scenario", "TSM", "--offline", "--dte", "-10", "--strike", "370", "--type", "call", "--spot", "345", "--iv", "0.45", "--json"],
            ["scenario", "TSM", "--offline", "--dte", "30", "--strike", "-10", "--type", "call", "--spot", "345", "--iv", "0.45", "--json"],
            ["scenario", "TSM", "--offline", "--dte", "30", "--strike", "370", "--type", "call", "--spot", "345", "--entry", "-5", "--iv", "0.45", "--json"],
            ["scenario", "TSM", "--offline", "--dte", "30", "--strike", "370", "--type", "call", "--spot", "345", "--iv", "0.45", "--event-days", "-5", "--json"],
            ["scenario", "TSM", "--offline", "--dte", "30", "--strike", "370", "--type", "call", "--spot", "345", "--iv", "0.45", "--target-gain", "-1.5", "--json"],
            ["scenario", "TSM", "--offline", "--strike", "370", "--type", "call", "--spot", "345", "--json"],  # 缺 dte/expiry
            ["quote", "TSM", "--json"],  # argparse 缺少必填项，也必须返回 3 而非 2
        ]
        for argv in bad_cases:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(argv)
            self.assertEqual(rc, cli.EXIT_INPUT_ERR, "用例退出码不是 3: {}".format(argv))
            parsed = json.loads(buf.getvalue())
            self.assertFalse(parsed["ok"], "用例未返回 ok=False: {}".format(argv))
            self.assertEqual(parsed["exit_code"], cli.EXIT_INPUT_ERR)

    def test_one_sided_quote_triggers_warning_and_falls_back_to_last(self):
        fake_stock = {
            "ticker": "XYZ", "asset_class": "stocks", "company_name": "XYZ",
            "market_status": "Market Closed",
            "primary": {"price": 100.0, "timestamp": "Closed", "is_real_time": False},
            "secondary": None, "regular_close": 100.0, "regular_close_timestamp": "Closed",
        }
        fake_chain = {
            "ticker": "XYZ", "asset_class": "stocks", "chain_spot": 100.0, "chain_as_of": "2026-12-08",
            "expiry_ranges": [],
            "contracts": [{
                "ticker": "XYZ", "option_type": "call", "expiry": "2027-02-19",
                "strike": 120.0, "bid": 0.0, "ask": 5.0, "mid": None,
                "last": 0.80, "quote_status": "one_sided", "volume": 12,
                "open_interest": 40, "spread_pct": None,
            }],
        }
        with mock.patch("optlib.nasdaq.fetch_stock_info", return_value=fake_stock), \
             mock.patch("optlib.nasdaq.fetch_option_chain", return_value=fake_chain), \
             mock.patch("optlib.nasdaq.fetch_option_greeks", return_value=None):
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(["quote", "XYZ", "--expiry", "2027-02-19", "--strike", "120", "--type", "call", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertAlmostEqual(out["option_price_used"], 0.80)
            codes = {f["code"] for f in out["risk_flags"]}
            self.assertIn("ONE_SIDED_QUOTE", codes)


if __name__ == "__main__":
    unittest.main()
