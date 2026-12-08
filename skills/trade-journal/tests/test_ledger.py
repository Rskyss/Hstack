"""交易全生命周期、按比例费摊销、时间线单调、做空期权、币种与补录隔离回归测试（纯虚构示例）。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))
from jrnlib import ledger as ld
from jrnlib import store


class TestLedgerDomain(unittest.TestCase):
    def test_option_full_lifecycle_fee_amortization_and_locked_plan(self):
        lgr = store.empty_ledger()
        t = ld.open_trade(
            lgr,
            ticker="DEMO",
            asset="call",
            qty=1,
            price=10.0,
            fee=2.0,
            thesis="示例波段逻辑，分两笔建仓",
            invalidation="跌破示例支撑位 90",
            currency="USD",
            expiry="2027-06-18",
            strike=100.0,
            target_rule="权利金 +80% 卖出",
            target_gain_pct=0.80,
            trade_date="2026-12-01",
        )
        # 刚开仓未平仓时，已实现盈亏为 0，开仓费暂记入未摊销池
        self.assertAlmostEqual(t["position"]["realized_pnl"], 0.0, places=2)
        self.assertAlmostEqual(t["position"]["unamortized_entry_fee"], 2.0, places=2)
        self.assertAlmostEqual(t["initial_plan"]["breakeven_spot"], 110.0, places=2)
        self.assertEqual(t["initial_plan"]["breakeven_profit_side"], ">=")
        self.assertAlmostEqual(t["initial_plan"]["target_price"], 18.0, places=2)

        # 加仓 1 张 @ 12.0（均价 11.0，未摊销开仓费合计 4.0）
        ld.add_position(lgr, t["id"], qty=1, price=12.0, fee=2.0, trade_date="2026-12-03")
        self.assertAlmostEqual(t["position"]["avg_entry_price"], 11.0, places=4)
        self.assertAlmostEqual(t["position"]["unamortized_entry_fee"], 4.0, places=2)

        # 部分止盈 1 张 @ 18.0（卖费 2.0）：摊入一半开仓费 2.0 -> 净盈 (18-11)*100 - 2 - 2 = +696.0
        ld.trim_position(lgr, t["id"], qty=1, price=18.0, fee=2.0, trade_date="2026-12-10")
        self.assertAlmostEqual(t["position"]["realized_pnl"], 696.0, places=2)
        self.assertAlmostEqual(t["position"]["unamortized_entry_fee"], 2.0, places=2)
        self.assertAlmostEqual(t["position"]["realized_return_pct"], round(696.0 / 1100.0, 4), places=4)

        # 清仓剩余 1 张 @ 20.0（卖费 2.0）：摊完剩余开仓费 2.0 -> 净盈 +696 + (20-11)*100 - 2 - 2 = +1592.0
        ld.close_trade(
            lgr,
            t["id"],
            price=20.0,
            fee=2.0,
            close_reason="target_hit",
            followed_plan=True,
            lesson="按计划分批止盈",
            trade_date="2026-12-15",
        )
        self.assertEqual(t["status"], "closed")
        self.assertAlmostEqual(t["position"]["realized_pnl"], 1592.0, places=2)
        self.assertAlmostEqual(t["position"]["unamortized_entry_fee"], 0.0, places=2)
        self.assertAlmostEqual(t["position"]["total_fees"], 8.0, places=2)
        self.assertAlmostEqual(t["initial_plan"]["breakeven_spot"], 110.0, places=2)

        # 结案后可补笔记，禁加仓与二次平仓
        ld.append_note(lgr, t["id"], "事后复盘：守纪律执行良好", note_date="2026-12-20")
        with self.assertRaises(ValueError):
            ld.add_position(lgr, t["id"], qty=1, price=10.0, trade_date="2026-12-21")

    def test_short_option_target_price_and_expired_worthless(self):
        # 回归 P0-2 & P0-5：卖 Put 目标止盈 50% 必须是权利金跌到 5.0（而非 15.0），到期归零全额获利
        lgr = store.empty_ledger()
        t = ld.open_trade(
            lgr,
            ticker="BETA",
            asset="put",
            direction="short",
            qty=1,
            price=10.0,
            expiry="2027-03-19",
            strike=100.0,
            target_gain_pct=0.50,
            thesis="卖出虚值看跌收权利金",
            invalidation="正股跌破 88 止损",
            trade_date="2026-12-01",
        )
        self.assertAlmostEqual(t["initial_plan"]["target_price"], 5.0, places=2)
        self.assertAlmostEqual(t["initial_plan"]["breakeven_spot"], 90.0, places=2)
        self.assertEqual(t["initial_plan"]["breakeven_profit_side"], ">=")

        # 做空目标收益率 >= 100% 拒绝静默钳位
        with self.assertRaises(ValueError):
            ld.open_trade(
                lgr, ticker="BETA", asset="stock", direction="short", qty=10, price=100.0,
                target_gain_pct=1.50, thesis="做空", invalidation="涨破 110", trade_date="2026-12-01",
            )
        # --target-premium 与 --target-gain 同时提供互斥报错
        with self.assertRaises(ValueError):
            ld.open_trade(
                lgr, ticker="BETA", asset="stock", qty=10, price=100.0,
                target_premium=120.0, target_gain_pct=0.20, thesis="测试", invalidation="跌破 90", trade_date="2026-12-01",
            )

        # 做空期权到期归零盈利 +1000
        ld.close_trade(
            lgr, t["id"], price=0.0, close_reason="expired_worthless",
            followed_plan=True, lesson="到期安全收全权利金", trade_date="2027-03-19",
        )
        self.assertAlmostEqual(t["position"]["realized_pnl"], 1000.0, places=2)

    def test_monotonic_dates_expiry_and_guards(self):
        # 回归 P0-1 & P0-5：乱序加减仓/平仓、过期期权、超到期日操作、0 价 trim、正股到期归零、破戒标 yes 全部拦截
        lgr = store.empty_ledger()
        # 过期期权拒收
        with self.assertRaises(ValueError):
            ld.open_trade(
                lgr, ticker="GAMMA", asset="call", qty=1, price=5.0,
                expiry="2025-01-01", strike=50.0, thesis="x", invalidation="y", trade_date="2026-12-01",
            )
        # 极小碎股下溢拒收
        with self.assertRaises(ValueError):
            ld.open_trade(
                lgr, ticker="GAMMA", asset="stock", qty=1e-7, price=50.0, thesis="x", invalidation="y", trade_date="2026-12-01",
            )

        t = ld.open_trade(
            lgr, ticker="GAMMA", asset="call", qty=10, price=5.0,
            expiry="2026-12-20", strike=50.0, thesis="波段", invalidation="跌破 45", trade_date="2026-12-01",
        )
        ld.trim_position(lgr, t["id"], qty=5, price=7.0, trade_date="2026-12-10")
        # 乱序补录早于 12-10 的 add 或 close 必须拒绝
        with self.assertRaises(ValueError):
            ld.add_position(lgr, t["id"], qty=5, price=6.0, trade_date="2026-12-05")
        with self.assertRaises(ValueError):
            ld.close_trade(lgr, t["id"], price=6.0, close_reason="stop_loss", followed_plan=True, lesson="x", trade_date="2026-12-02")
        # 晚于到期日 12-20 的操作必须拒绝
        with self.assertRaises(ValueError):
            ld.close_trade(lgr, t["id"], price=6.0, close_reason="stop_loss", followed_plan=True, lesson="x", trade_date="2026-12-25")
        # trim 不允许 0 价
        with self.assertRaises(ValueError):
            ld.trim_position(lgr, t["id"], qty=1, price=0.0, trade_date="2026-12-12")
        # held_past_stop 不能选 followed_plan=True
        with self.assertRaises(ValueError):
            ld.close_trade(lgr, t["id"], price=2.0, close_reason="held_past_stop", followed_plan=True, lesson="x", trade_date="2026-12-15")

        # 正股不能选 expired_worthless
        ts = ld.open_trade(
            lgr, ticker="ALPHA", asset="stock", qty=10, price=50.0, thesis="波段", invalidation="跌破 45", trade_date="2026-12-01",
        )
        with self.assertRaises(ValueError):
            ld.close_trade(lgr, ts["id"], price=0.0, close_reason="expired_worthless", followed_plan=False, lesson="x", trade_date="2026-12-10")

    def test_currency_backfill_isolation_and_max_win_loss_semantics(self):
        # 回归 P1-1：全胜时 max_loss 为 None，全负时 max_win 为 None；币种与补录严格隔离
        lgr = store.empty_ledger()
        t1 = ld.open_trade(
            lgr, ticker="ALPHA", asset="stock", qty=100, price=100.0,
            thesis="回调", invalidation="跌破 95", currency="USD", trade_date="2026-12-01",
        )
        ld.close_trade(lgr, t1["id"], price=110.0, close_reason="target_hit", followed_plan=True, lesson="好", trade_date="2026-12-05")

        t2 = ld.open_trade(
            lgr, ticker="00700", asset="stock", qty=100, price=300.0,
            thesis="港股反弹", invalidation="跌破 280", currency="HKD", trade_date="2026-12-02",
        )
        ld.close_trade(lgr, t2["id"], price=280.0, close_reason="stop_loss", followed_plan=True, lesson="及时止损", trade_date="2026-12-06")

        t3 = ld.open_trade(
            lgr, ticker="DEMO", asset="call", qty=2, price=5.0,
            expiry="2026-12-18", strike=80.0, thesis="历史补录", invalidation="到期",
            currency="USD", trade_date="2026-11-15", is_backfill=True,
        )
        ld.close_trade(lgr, t3["id"], price=2.0, close_reason="early_panic", followed_plan=False, lesson="补录教训", trade_date="2026-11-28")

        st = ld.compute_stats(lgr, scope="split")
        # 实时 USD 全胜 1 笔：max_win=+1000，max_loss 必须为 None（不能误报 +1000）
        usd_live = st["live"]["by_currency"]["USD"]["overall"]
        self.assertAlmostEqual(usd_live["max_win"], 1000.0)
        self.assertIsNone(usd_live["max_loss"])

        # 实时 HKD 全负 1 笔：max_loss=-2000，max_win 必须为 None
        hkd_live = st["live"]["by_currency"]["HKD"]["overall"]
        self.assertIsNone(hkd_live["max_win"])
        self.assertAlmostEqual(hkd_live["max_loss"], -2000.0)

        # 补录 USD 隔离在 backfill 桶 (-600 USD)
        bf_usd = st["backfill"]["by_currency"]["USD"]["overall"]
        self.assertAlmostEqual(bf_usd["total_pnl"], -600.0)


if __name__ == "__main__":
    unittest.main()
