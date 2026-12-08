"""Black-Scholes-Merton 数学引擎单元测试（含极端边界与贴水回归测试）。"""

import math
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from optlib import bs


class TestBSMEngine(unittest.TestCase):
    def test_call_put_parity_exact(self):
        for spot, strike, years, r, q, sig in [
            (340.75, 370.0, 73 / 365.0, 0.042, 0.0, 0.45),
            (100.0, 100.0, 1.0, 0.05, 0.02, 0.25),
            (500.0, 420.0, 30 / 365.0, 0.03, 0.015, 0.60),
        ]:
            c = bs.bsm_price("call", spot, strike, years, r, sig, q)
            p = bs.bsm_price("put", spot, strike, years, r, sig, q)
            expected = spot * math.exp(-q * years) - strike * math.exp(-r * years)
            self.assertAlmostEqual(c - p, expected, places=9)

    def test_greeks_match_finite_differences(self):
        spot, strike, years, r, q, sig = 340.75, 370.0, 73 / 365.0, 0.042, 0.01, 0.46
        for opt in ("call", "put"):
            g = bs.bsm_greeks(opt, spot, strike, years, r, sig, q)
            eps_s = 1e-3
            p_up = bs.bsm_price(opt, spot + eps_s, strike, years, r, sig, q)
            p_dn = bs.bsm_price(opt, spot - eps_s, strike, years, r, sig, q)
            p_mid = bs.bsm_price(opt, spot, strike, years, r, sig, q)
            self.assertAlmostEqual(g["delta"], (p_up - p_dn) / (2 * eps_s), places=5)
            self.assertAlmostEqual(g["gamma"], (p_up - 2 * p_mid + p_dn) / (eps_s ** 2), places=5)

            eps_v = 1e-4
            v_up = bs.bsm_price(opt, spot, strike, years, r, sig + eps_v, q)
            v_dn = bs.bsm_price(opt, spot, strike, years, r, sig - eps_v, q)
            self.assertAlmostEqual(g["vega_per_1pct"], ((v_up - v_dn) / (2 * eps_v)) / 100.0, places=5)

            eps_t = 1e-5
            t_less = bs.bsm_price(opt, spot, strike, years - eps_t, r, sig, q)
            t_more = bs.bsm_price(opt, spot, strike, years + eps_t, r, sig, q)
            self.assertAlmostEqual(g["theta_per_day"], ((t_less - t_more) / (2 * eps_t)) / 365.0, places=4)

            eps_r = 1e-4
            r_up = bs.bsm_price(opt, spot, strike, years, r + eps_r, sig, q)
            r_dn = bs.bsm_price(opt, spot, strike, years, r - eps_r, sig, q)
            self.assertAlmostEqual(g["rho_per_1pct"], ((r_up - r_dn) / (2 * eps_r)) / 100.0, places=5)

    def test_implied_volatility_roundtrip_and_bounds(self):
        spot, strike, years, r, q = 340.75, 370.0, 73 / 365.0, 0.042, 0.0
        for opt in ("call", "put"):
            for true_iv in (0.12, 0.35, 0.48, 0.95, 1.80):
                px = bs.bsm_price(opt, spot, strike, years, r, true_iv, q)
                iv_est, err = bs.implied_volatility(opt, px, spot, strike, years, r, q)
                self.assertIsNone(err)
                self.assertIsNotNone(iv_est)
                self.assertAlmostEqual(iv_est, true_iv, places=6)

        # 低于欧式无套利下界（贴水异常价）必须拒算
        iv_disc, err_disc = bs.implied_volatility("put", 40.0, 50.0, 100.0, 1.0, 0.042, 0.0)
        self.assertIsNone(iv_disc)
        self.assertIn("下界", err_disc)

        # 低于欧式无套利下界
        iv_bad, err_bad = bs.implied_volatility("call", 10.0, 400.0, 350.0, 0.5, 0.04, 0.0)
        self.assertIsNone(iv_bad)
        self.assertIn("下界", err_bad)

        # 到期日为 0
        iv_exp, err_exp = bs.implied_volatility("call", 15.0, 350.0, 370.0, 0.0, 0.04, 0.0)
        self.assertIsNone(iv_exp)
        self.assertIsNotNone(err_exp)

    def test_solve_spot_for_price_and_boundaries(self):
        k, years, r, sig = 370.0, 43 / 365.0, 0.042, 0.45
        for opt, target in (("call", 31.0), ("put", 40.0)):
            s = bs.solve_spot_for_price(opt, target, k, years, r, sig, 0.0, ref_spot=345.0)
            self.assertIsNotNone(s)
            px = bs.bsm_price(opt, s, k, years, r, sig, 0.0)
            self.assertAlmostEqual(px, target, places=3)

        # 负波动率或 target=0 必须返回 None
        self.assertIsNone(bs.solve_spot_for_price("call", 10.0, 370.0, years, r, -0.3))
        self.assertIsNone(bs.solve_spot_for_price("call", 0.0, 370.0, years, r, sig))

        # 极端高波/极小目标 Put 也可求解
        s_far = bs.solve_spot_for_price("put", 0.01, 100.0, 2.0, 0.04, 2.0, 0.0, ref_spot=100.0)
        self.assertIsNotNone(s_far)
        self.assertAlmostEqual(bs.bsm_price("put", s_far, 100.0, 2.0, 0.04, 2.0, 0.0), 0.01, places=4)


if __name__ == "__main__":
    unittest.main()
