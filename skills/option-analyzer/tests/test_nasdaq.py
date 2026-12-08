"""Nasdaq 行情、期权链、单边/倒挂盘口与 Greeks 双行防坑回归测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from optlib import nasdaq


class TestNasdaqParsers(unittest.TestCase):
    def test_parse_number_hardening(self):
        self.assertIsNone(nasdaq.parse_number(True))
        self.assertIsNone(nasdaq.parse_number(False))
        self.assertIsNone(nasdaq.parse_number("NaN"))
        self.assertIsNone(nasdaq.parse_number("inf"))
        self.assertIsNone(nasdaq.parse_number("45.2%"))
        self.assertAlmostEqual(nasdaq.parse_number("($-5.10)"), -5.10)
        self.assertAlmostEqual(nasdaq.parse_number("(5.10)"), -5.10)
        self.assertAlmostEqual(nasdaq.parse_number("$1,234.56"), 1234.56)
        self.assertAlmostEqual(nasdaq.parse_percent_string("45.2%"), 0.452, places=4)

    def test_classify_quote_rejects_one_sided_and_crossed(self):
        # 正常双边
        st, mid, sp = nasdaq.classify_quote(16.85, 17.60)
        self.assertEqual(st, "two_sided")
        self.assertAlmostEqual(mid, 17.225)
        self.assertGreater(sp, 0.04)

        # 单边 0 Bid：绝不可算 mid=2.50
        st1, mid1, sp1 = nasdaq.classify_quote(0.0, 5.0)
        self.assertEqual(st1, "one_sided")
        self.assertIsNone(mid1)
        self.assertIsNone(sp1)

        # 单边 0 Ask：绝不可算负数 spread_pct
        st2, mid2, sp2 = nasdaq.classify_quote(10.0, 0.0)
        self.assertEqual(st2, "one_sided")
        self.assertIsNone(mid2)
        self.assertIsNone(sp2)

        # 倒挂盘口 Bid > Ask
        st3, mid3, sp3 = nasdaq.classify_quote(5.0, 4.0)
        self.assertEqual(st3, "crossed")
        self.assertIsNone(mid3)
        self.assertIsNone(sp3)

    def test_parse_stock_info_separates_primary_and_secondary(self):
        payload = {
            "data": {
                "companyName": "Sample Corp",
                "marketStatus": "Global Trading Session",
                "primaryData": {
                    "lastSalePrice": "$345.90",
                    "netChange": "+5.10",
                    "percentageChange": "+1.50%",
                    "lastTradeTimestamp": "Dec 8, 2026 6:26 AM ET",
                    "isRealTime": True,
                },
                "secondaryData": {
                    "lastSalePrice": "$340.75",
                    "netChange": "-17.66",
                    "percentageChange": "-4.93%",
                    "lastTradeTimestamp": "Closed at Dec 7, 2026 4:00 PM ET",
                    "isRealTime": False,
                },
            }
        }
        info = nasdaq.parse_stock_info_payload(payload, "TSM", "stocks")
        self.assertAlmostEqual(info["primary"]["price"], 345.90)
        self.assertAlmostEqual(info["regular_close"], 340.75)

    def test_parse_option_chain_one_sided_and_group_fallback(self):
        payload = {
            "data": {
                "lastTrade": "LAST TRADE: $340.75 (AS OF DEC 8, 2026)",
                "table": {
                    "rows": [
                        {"expirygroup": "February 19, 2027", "strike": None},
                        {
                            "expirygroup": "",
                            "expiryDate": "Feb 19",
                            "strike": "370.00",
                            "c_Last": "0.30",
                            "c_Bid": "0.00",
                            "c_Ask": "5.00",
                            "c_Volume": "10",
                            "c_Openinterest": "50",
                            "p_Last": "43.75",
                            "p_Bid": "44.00",
                            "p_Ask": "42.00",
                            "p_Volume": "151",
                            "p_Openinterest": "6,170",
                            "drillDownURL": "",
                        },
                    ]
                },
            }
        }
        parsed = nasdaq.parse_option_chain_payload(payload, "TSM", "stocks")
        call = [c for c in parsed["contracts"] if c["option_type"] == "call"][0]
        self.assertEqual(call["expiry"], "2027-02-19")
        self.assertEqual(call["quote_status"], "one_sided")
        self.assertIsNone(call["mid"])

        put = [c for c in parsed["contracts"] if c["option_type"] == "put"][0]
        self.assertEqual(put["quote_status"], "crossed")
        self.assertIsNone(put["mid"])

    def test_parse_option_greeks_prevents_call_put_mixup_and_url_override(self):
        # 回归 1：只有 1 条 url=...p 的奇异行时，查 call 绝不能返回负 delta
        only_put_quirk = {
            "data": {
                "table": {
                    "rows": [
                        {
                            "cDelta": -0.61016,
                            "cGamma": 0.00565,
                            "cTheta": -0.152,
                            "cVega": 0.58673,
                            "cIV": 0.0,
                            "strike": 370.0,
                            "pDelta": 0.0,
                            "pGamma": 0.0,
                            "pTheta": 0.0,
                            "pVega": 0.0,
                            "pIV": 0.0,
                            "url": "/tsm---270219p00370000",
                        }
                    ]
                }
            }
        }
        self.assertIsNone(nasdaq.parse_option_greeks_payload(only_put_quirk, 370.0, "Call"))
        put_ok = nasdaq.parse_option_greeks_payload(only_put_quirk, 370.0, "Put")
        self.assertIsNotNone(put_ok)
        self.assertAlmostEqual(put_ok["delta"], -0.61016, places=5)

        # 回归 2：c 行 p* 全 0、p 行规范填写 p*，查 put 绝不能被 c 行的 URL 权重覆盖
        split_rows = {
            "data": {
                "table": {
                    "rows": [
                        {
                            "cDelta": 0.39, "cGamma": 0.005, "cTheta": -0.18, "cVega": 0.58, "cIV": 0.0,
                            "strike": 370.0,
                            "pDelta": 0.0, "pGamma": 0.0, "pTheta": 0.0, "pVega": 0.0, "pIV": 0.0,
                            "url": "/tsm---270219c00370000",
                        },
                        {
                            "cDelta": 0.0, "cGamma": 0.0, "cTheta": 0.0, "cVega": 0.0, "cIV": 0.0,
                            "strike": 370.0,
                            "pDelta": -0.61, "pGamma": 0.005, "pTheta": -0.15, "pVega": 0.58, "pIV": 0.0,
                            "url": "/tsm---270219p00370000",
                        },
                    ]
                }
            }
        }
        put_split = nasdaq.parse_option_greeks_payload(split_rows, 370.0, "put")
        self.assertIsNotNone(put_split)
        self.assertAlmostEqual(put_split["delta"], -0.61, places=5)


if __name__ == "__main__":
    unittest.main()
