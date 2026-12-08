"""命令入口的测试：直接以子进程运行 scripts/hunter.py，和 agent 的用法一致。"""

import subprocess
import sys
import unittest
from pathlib import Path

HUNTER = Path(__file__).resolve().parent.parent / "scripts" / "hunter.py"


def run(*args):
    return subprocess.run([sys.executable, str(HUNTER)] + list(args),
                          capture_output=True, text=True, timeout=60)


class RulesCommandTest(unittest.TestCase):
    def test_rules_prints_chinese_explanation(self):
        r = run("rules")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("急跌型", r.stdout)
        self.assertIn("不构成买卖建议", r.stdout)

    def test_runs_in_isolated_mode(self):
        """agent 可能用 python3 -I 运行（隔离模式不会自动把脚本目录加进模块搜索路径）。"""
        r = subprocess.run([sys.executable, "-I", str(HUNTER), "rules"],
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_unknown_command_fails_with_help(self):
        r = run("no-such-command")
        self.assertNotEqual(r.returncode, 0)

    def test_help_lists_rules(self):
        r = run("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("rules", r.stdout)



# ---------- update / selfcheck：在进程内调用 main()，把网络换成模拟回应 ----------

import contextlib  # noqa: E402
import importlib.util  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import tempfile  # noqa: E402
from unittest import mock  # noqa: E402

sys.path.insert(0, str(HUNTER.parent))
_spec = importlib.util.spec_from_file_location("hunter_cli", HUNTER)
hunter_cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hunter_cli)

from test_data import FIXTURE_HTML, yahoo_payload  # noqa: E402


def fake_http(yahoo_status=200):
    def _get(url, headers=None, timeout=30):
        if "wikipedia.org" in url:
            return 200, FIXTURE_HTML
        if "finance.yahoo.com" in url:
            if yahoo_status != 200:
                return yahoo_status, b""
            return 200, json.dumps(yahoo_payload()).encode()
        return 404, b""
    return _get


def call_main(args, http):
    out = io.StringIO()
    with mock.patch.object(hunter_cli.net, "http_get", http), \
            mock.patch.object(hunter_cli.time, "sleep", lambda s: None), \
            mock.patch.dict("os.environ", {"MASSIVE_API_KEY": "", "FINNHUB_API_KEY": ""}), \
            contextlib.redirect_stdout(out):
        code = hunter_cli.main(args)
    return code, json.loads(out.getvalue())


class DataCommandsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_update_success(self):
        code, out = call_main(["--home", self.tmp.name, "update"], fake_http())
        self.assertEqual(code, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["data_date"], out["latest_date"])
        self.assertIn("不构成买卖建议", out["disclaimer"])
        self.assertTrue(out["summary_zh"])

    def test_update_blocked_returns_exit_code_2(self):
        code, out = call_main(["--home", self.tmp.name, "update"], fake_http(yahoo_status=429))
        self.assertEqual(code, 2)
        self.assertEqual(out["reason"], "yahoo_blocked")

    def test_selfcheck_outputs_items(self):
        code, out = call_main(["--home", self.tmp.name, "selfcheck"], fake_http(yahoo_status=429))
        self.assertEqual(code, 0)
        self.assertFalse(out["ready"])
        self.assertIn("items", out)
        self.assertIn("disclaimer", out)

    def test_corrupt_universe_returns_exit_2_and_recovers_via_update(self):
        """T13 复查阻塞项 2/4/5：损坏名单时各命令返回退出码 2 而非崩溃，且按提示 update --universe 可恢复。"""
        uni_path = Path(self.tmp.name) / "universe.json"
        uni_path.write_text('{"members": 123}', encoding="utf-8")

        # selfcheck 在 members 非列表时不崩溃
        code_sc, out_sc = call_main(["--home", self.tmp.name, "selfcheck"], fake_http())
        self.assertEqual(code_sc, 0, out_sc)
        self.assertEqual({i["item"]: i for i in out_sc["items"]}["universe"]["status"], "warn")

        # 坏 JSON 下 scan / check / backtest 一律返回数据错误退出码 2
        uni_path.write_text("{bad json", encoding="utf-8")
        for argv in (
            ["--home", self.tmp.name, "scan", "--no-enrich"],
            ["--home", self.tmp.name, "check", "AAPL", "--no-enrich", "--no-fetch"],
            ["--home", self.tmp.name, "backtest", "--no-fetch", "--source", "daily"],
        ):
            code, out = call_main(argv, fake_http())
            self.assertEqual(code, 2, (argv, out))
            self.assertFalse(out["ok"])
            self.assertEqual(out["reason"], "universe_corrupt")

        # 按 selfcheck 提示执行 update --universe 可直接恢复成功
        code_up, out_up = call_main(["--home", self.tmp.name, "update", "--universe"], fake_http())
        self.assertEqual(code_up, 0, out_up)
        self.assertTrue(out_up["ok"])

    def test_verdict_rejects_non_trading_date_with_exit_3(self):
        """T13b：CLI 写回周末或未来日期排雷结论时，以退出码 3 拒收。"""
        code_up, _ = call_main(["--home", self.tmp.name, "update"], fake_http())
        self.assertEqual(code_up, 0)
        for bad_date in ("2026-12-06", "2027-01-04"):
            code, out = call_main([
                "--home", self.tmp.name, "verdict", "MMM",
                "--date", bad_date, "--type", "unclear", "--decision", "keep", "--reason", "测试",
            ], fake_http())
            self.assertEqual(code, 3, (bad_date, out))
            self.assertFalse(out["ok"])
            self.assertEqual(out["reason"], "non_trading_date")


class BacktestCommandTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_backtest_fetches_history_and_writes_report(self):
        code, out = call_main(["--home", self.tmp.name, "backtest"], fake_http())
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertEqual(out["folder"], "history")
        self.assertEqual(out["signals"], 0)                  # 模拟数据一路上涨，没有信号
        self.assertIn("没有挑出", out["summary_zh"])
        self.assertTrue(Path(out["report_path"]).is_file())
        self.assertTrue(any(Path(self.tmp.name, "history").glob("*.json")))
        self.assertFalse(Path(self.tmp.name, "prices").exists())   # 不碰每天扫描用的数据

    def test_backtest_blocked_without_any_data(self):
        code, out = call_main(["--home", self.tmp.name, "backtest"], fake_http(yahoo_status=429))
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])
        self.assertTrue(any("10 年历史数据没拉到" in n for n in out["notes_zh"]))

    def test_backtest_falls_back_to_daily_prices(self):
        call_main(["--home", self.tmp.name, "update"], fake_http())            # 先有每天扫描用的数据
        code, out = call_main(["--home", self.tmp.name, "backtest"], fake_http(yahoo_status=429))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["folder"], "prices")
        self.assertTrue(any("改用每天扫描的数据（实际时长见报告开头）" in n for n in out["notes_zh"]))


class ReviewFixesCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def test_massive_without_key_is_config_problem(self):
        code, out = call_main(["--home", self.tmp.name, "update", "--source", "massive"], fake_http())
        self.assertEqual(code, 3)
        self.assertEqual(out["reason"], "massive_key_missing")

    def test_unexpected_error_still_outputs_json(self):
        with mock.patch.object(hunter_cli.data, "update", side_effect=RuntimeError("boom")):
            code, out = call_main(["--home", self.tmp.name, "update"], fake_http())
        self.assertEqual(code, 1)
        self.assertFalse(out["ok"])
        self.assertIn("boom", out["summary_zh"])

    def test_bad_rules_file_outputs_json(self):
        with mock.patch.object(hunter_cli.rules_mod, "load_rules",
                               side_effect=hunter_cli.rules_mod.RulesError("缺少：quality")):
            code, out = call_main(["--home", self.tmp.name, "selfcheck"], fake_http())
        self.assertEqual(code, 3)
        self.assertEqual(out["reason"], "rules_invalid")

    def test_backtest_reuses_fresh_history(self):
        counter = {"yahoo": 0}
        base = fake_http()

        def counting(url, headers=None, timeout=30):
            if "finance.yahoo.com" in url:
                counter["yahoo"] += 1
            return base(url, headers, timeout)
        call_main(["--home", self.tmp.name, "update"], counting)
        call_main(["--home", self.tmp.name, "backtest"], counting)
        before = counter["yahoo"]
        code, out = call_main(["--home", self.tmp.name, "backtest", "--years", "1"], counting)
        self.assertEqual(code, 0, out)
        self.assertEqual(counter["yahoo"], before)            # 历史数据和每日数据一样新，不重拉
        self.assertTrue(any("沿用" in n for n in out["notes_zh"]))

    def test_bad_arguments_output_json_with_config_code(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                hunter_cli.main(["backtest", "--years", "abc"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(json.loads(out.getvalue())["reason"], "bad_arguments")

    def test_non_positive_years_rejected(self):
        for bad in ("0", "-5", "nan", "NaN", "inf", "-inf", "Infinity"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    hunter_cli.main(["backtest", "--years", bad])
            self.assertEqual(cm.exception.code, 3, bad)
            self.assertEqual(json.loads(out.getvalue())["reason"], "bad_arguments")

    def test_huge_finite_years_does_not_crash(self):
        call_main(["--home", self.tmp.name, "update"], fake_http())
        code, out = call_main(["--home", self.tmp.name, "backtest", "--source", "daily", "--years", "1e9"], fake_http())
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])

    def test_scan_command_and_bad_date(self):
        call_main(["--home", self.tmp.name, "update"], fake_http())
        code, out = call_main(["--home", self.tmp.name, "scan"], fake_http())
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertFalse(out["market_closed"])
        self.assertIn("不构成买卖建议", out["disclaimer"])
        self.assertTrue(out["summary_zh"])

        # --no-enrich 参数正常通过
        code_ne, out_ne = call_main(["--home", self.tmp.name, "scan", "--date", out["data_date"], "--no-enrich"], fake_http())
        self.assertEqual(code_ne, 0, out_ne)
        self.assertTrue(out_ne["ok"])

        # 带 FINNHUB_API_KEY 模拟扫描端到端通过（有候选时调用 Finnhub 并附财报/分析师）
        from hunterlib import data as data_mod
        from test_scan import _v2_only_bars
        bars = _v2_only_bars()
        data_mod.save_prices(Path(self.tmp.name), "MMM", bars)
        for sym in ("AOS", "ABT", "BRK.B", "SPY"):
            data_mod.save_prices(Path(self.tmp.name), sym, [
                {"date": b["date"], "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 5_000_000.0}
                for b in bars
            ])

        def fh_http(url, headers=None, timeout=30):
            if "/stock/earnings?" in url:
                return 200, json.dumps([{"symbol": "MMM", "actual": 2.1, "estimate": 2.0,
                                         "period": bars[-1]["date"], "year": 2015, "quarter": 3}]).encode()
            if "/calendar/earnings?" in url:
                return 200, json.dumps({"earningsCalendar": []}).encode()
            if "/stock/recommendation?" in url:
                return 200, json.dumps([{"symbol": "MMM", "period": bars[-1]["date"][:7] + "-01",
                                         "strongBuy": 5, "buy": 6, "hold": 4, "sell": 1, "strongSell": 0}]).encode()
            return fake_http()(url, headers=headers, timeout=timeout)

        out_fh = io.StringIO()
        with mock.patch.object(hunter_cli.net, "http_get", fh_http), \
                mock.patch.object(hunter_cli.time, "sleep", lambda s: None), \
                mock.patch.dict("os.environ", {"MASSIVE_API_KEY": "", "FINNHUB_API_KEY": "test-key"}), \
                contextlib.redirect_stdout(out_fh):
            code_fh = hunter_cli.main(["--home", self.tmp.name, "scan", "--date", bars[-1]["date"]])
        self.assertEqual(code_fh, 0)
        res_fh = json.loads(out_fh.getvalue())
        self.assertEqual(res_fh["candidates"][0]["earnings_status"], "ok")
        self.assertEqual(res_fh["candidates"][0]["analyst_status"], "ok")
        self.assertNotIn("test-key", out_fh.getvalue())

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                hunter_cli.main(["--home", self.tmp.name, "scan", "--date", "2026/12/04"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(json.loads(out_buf.getvalue())["reason"], "bad_arguments")

    def test_scan_without_data_returns_exit_code_2(self):
        code, out = call_main(["--home", self.tmp.name, "scan"], fake_http())
        self.assertEqual(code, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["reason"], "no_universe")

    def test_check_command_and_invalid_ticker(self):
        call_main(["--home", self.tmp.name, "update"], fake_http())
        code, out = call_main(["--home", self.tmp.name, "check", "MMM", "--no-enrich"], fake_http())
        self.assertEqual(code, 0, out)
        self.assertTrue(out["ok"])
        self.assertTrue(out["in_universe"])
        self.assertIn("checks", out)
        self.assertIn("不构成买卖建议", out["disclaimer"])

        # 非法代码格式退出码 3
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                hunter_cli.main(["--home", self.tmp.name, "check", "../BAD"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(json.loads(out_buf.getvalue())["reason"], "bad_arguments")

        # 查不到日期返回退出码 2
        code_d, out_d = call_main(["--home", self.tmp.name, "check", "MMM", "--date", "2020-01-01", "--no-enrich", "--no-fetch"], fake_http())
        self.assertEqual(code_d, 2)
        self.assertEqual(out_d["reason"], "date_not_found")

        # 不允许标普外时退出码 3
        r_no_out = hunter_cli.rules_mod.load_rules()
        r_no_out["single_check"]["allow_outside_universe"] = False
        with mock.patch.object(hunter_cli.rules_mod, "load_rules", return_value=r_no_out):
            code_o, out_o = call_main(["--home", self.tmp.name, "check", "TSM", "--no-enrich"], fake_http())
        self.assertEqual(code_o, 3)
        self.assertEqual(out_o["reason"], "outside_universe_disallowed")

    def test_verdict_and_recent_cli_commands(self):
        # 准备含 2026-12-04 收盘的大盘交易日历
        hunter_cli.data.save_prices(Path(self.tmp.name), "SPY", [
            {"date": "2026-12-04", "open": 500.0, "high": 502.0, "low": 499.0, "close": 501.0, "volume": 10_000_000}
        ])
        # 写一条保留、一条暂缓（缺参数被拒）、然后查 recent
        c_bad, out_bad = call_main([
            "--home", self.tmp.name, "verdict", "ORCL",
            "--date", "2026-12-04", "--type", "bad_type", "--decision", "keep", "--reason", "测试",
        ], fake_http())
        self.assertEqual(c_bad, 3)
        self.assertEqual(out_bad["reason"], "bad_arguments")

        c_def_bad, out_def_bad = call_main([
            "--home", self.tmp.name, "verdict", "ORCL",
            "--date", "2026-12-04", "--type", "after_earnings", "--decision", "defer", "--reason", "观望",
        ], fake_http())
        self.assertEqual(c_def_bad, 3)
        self.assertEqual(out_def_bad["reason"], "bad_arguments")

        c_ok, out_ok = call_main([
            "--home", self.tmp.name, "verdict", "ORCL",
            "--date", "2026-12-04", "--type", "after_earnings", "--decision", "defer",
            "--reason", "等财报验证", "--wait-for", "等 Q2 财报", "--wait-until", "2026-12-14",
        ], fake_http())
        self.assertEqual(c_ok, 0, out_ok)
        self.assertTrue(out_ok["ok"])
        self.assertEqual(out_ok["verdict"]["decision"], "defer")

        # 用中文别名覆盖并留痕
        c_ov, out_ov = call_main([
            "--home", self.tmp.name, "verdict", "ORCL",
            "--date", "2026-12-04", "--type", "被大盘或行业拖累", "--decision", "保留",
            "--reason", "复查确认无硬伤",
        ], fake_http())
        self.assertEqual(c_ov, 0, out_ov)
        self.assertTrue(out_ov["is_override"])
        self.assertEqual(out_ov["verdict"]["revision"], 2)
        self.assertEqual(out_ov["verdict"]["decision"], "keep")

        c_rec, out_rec = call_main(["--home", self.tmp.name, "recent", "--days", "5"], fake_http())
        self.assertEqual(c_rec, 0, out_rec)
        self.assertTrue(out_rec["ok"])
        self.assertIn("不构成买卖建议", out_rec["disclaimer"])
        self.assertEqual(out_rec["standalone_verdicts"][0]["decision"], "keep")

        # recent --days 0 被参数校验拦截，退出码 3
        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                hunter_cli.main(["--home", self.tmp.name, "recent", "--days", "0"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(json.loads(out_buf.getvalue())["reason"], "bad_arguments")

    def test_track_cli_command_and_bad_month(self):
        c_ok, out_ok = call_main(["--home", self.tmp.name, "track"], fake_http())
        self.assertEqual(c_ok, 0, out_ok)
        self.assertTrue(out_ok["ok"])
        self.assertIn("不构成买卖建议", out_ok["disclaimer"])

        c_m, out_m = call_main(["--home", self.tmp.name, "track", "--month", "2026-12"], fake_http())
        self.assertEqual(c_m, 0, out_m)
        self.assertEqual(out_m["month"], "2026-12")
        self.assertIsNone(out_m["settled_month"])

        # T13b：--settled-month 正常调用、与 --month 互斥（退出码 3）、非法格式（退出码 3）
        c_sm, out_sm = call_main(["--home", self.tmp.name, "track", "--settled-month", "2026-11"], fake_http())
        self.assertEqual(c_sm, 0, out_sm)
        self.assertEqual(out_sm["settled_month"], "2026-11")
        self.assertIsNone(out_sm["month"])

        c_both, out_both = call_main(
            ["--home", self.tmp.name, "track", "--month", "2026-10", "--settled-month", "2026-11"], fake_http()
        )
        self.assertEqual(c_both, 3, out_both)
        self.assertEqual(out_both["reason"], "bad_arguments")

        out_buf_sm = io.StringIO()
        with contextlib.redirect_stdout(out_buf_sm), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm_sm:
                hunter_cli.main(["--home", self.tmp.name, "track", "--settled-month", "2026-99"])
        self.assertEqual(cm_sm.exception.code, 3)
        self.assertEqual(json.loads(out_buf_sm.getvalue())["reason"], "bad_arguments")

        out_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                hunter_cli.main(["--home", self.tmp.name, "track", "--month", "2026-13"])
        self.assertEqual(cm.exception.code, 3)
        self.assertEqual(json.loads(out_buf.getvalue())["reason"], "bad_arguments")

        # 快照损坏时 CLI 退出码为 2（数据错误，而非参数错误 3）
        snap = Path(self.tmp.name) / "ledger" / "track-snapshots.json"
        snap.parent.mkdir(parents=True, exist_ok=True)
        snap.write_text("{broken", encoding="utf-8")
        c_corrupt, out_corrupt = call_main(["--home", self.tmp.name, "track"], fake_http())
        self.assertEqual(c_corrupt, 2)
        self.assertEqual(out_corrupt["reason"], "snapshot_corrupt")

    def test_years_without_benchmark_is_reported(self):
        call_main(["--home", self.tmp.name, "update"], fake_http())
        (Path(self.tmp.name) / "prices" / "SPY.json").unlink()
        code, out = call_main(["--home", self.tmp.name, "backtest", "--source", "daily", "--years", "1"], fake_http())
        self.assertTrue(any("没有大盘数据" in n for n in out["notes_zh"]), out["notes_zh"])

    def test_no_bytecode_written_by_entry_point(self):
        """缓存文件里会带上运行者电脑上的完整路径；入口程序必须关掉缓存，免得随文件夹被复制出去。"""
        self.assertIn("sys.dont_write_bytecode = True", HUNTER.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
