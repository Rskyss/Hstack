#!/usr/bin/env python3
"""股票猎手的统一命令入口。用法：python3 scripts/hunter.py [--home 目录] <子命令> [参数]

子命令一览见 --help。每个子命令的详细用法写在 SKILL.md。
除 rules 外，所有子命令都往标准输出写一份 JSON，固定带 summary_zh（可直接转述的中文摘要）、
data_date（数据是哪天收盘的）、disclaimer（免责提示）。
退出码：0 成功；2 数据来源整体失败；3 配置问题；1 其他错误。
"""

import argparse
import json
import math
import sys
import time
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

# 显式加入本脚本所在目录：agent 用 python3 -I（隔离模式）运行时，Python 不会自动加
sys.path.insert(0, str(Path(__file__).resolve().parent))
# 不生成 __pycache__：缓存文件里带着运行者电脑上的完整路径，随文件夹被复制出去会泄露
sys.dont_write_bytecode = True

from hunterlib import backtest, checker, data, ledger, net, rules as rules_mod, scanner, tracker  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_DATA, EXIT_CONFIG = 0, 1, 2, 3
FALLBACK_DISCLAIMER = "仅为筛选结果，不构成买卖建议。"


def emit(result: Dict[str, Any], rules: Dict[str, Any]) -> None:
    result.setdefault("data_date", result.get("latest_date"))
    result["disclaimer"] = rules["disclaimer_zh"]
    print(json.dumps(result, ensure_ascii=False, indent=2))


def cmd_rules(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    print(rules_mod.explain_rules(rules))
    return EXIT_OK


def cmd_update(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    try:
        result = data.update(home, rules, fetch=net.http_get, sleep=time.sleep,
                             source=args.source, force_universe=args.universe)
    except data.DataSourceError as exc:
        result = {"ok": False, "reason": "universe_unavailable", "summary_zh": str(exc)}
    emit(result, rules)
    if result["ok"]:
        return EXIT_OK
    return EXIT_CONFIG if result.get("reason") == "massive_key_missing" else EXIT_DATA


def cmd_selfcheck(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    result = data.selfcheck(home, rules, fetch=net.http_get)
    emit(result, rules)
    return EXIT_OK


def _history_is_fresh(home: Path, rules: Dict[str, Any]) -> bool:
    """长历史数据已经和每天扫描用的数据一样新（没有每天数据时，看是不是一周内拉的）就不重拉。"""
    bench = [rules["benchmark"]["symbol"]]
    hist = data.latest_date(home, bench, "history")
    if not hist:
        return False
    daily = data.latest_date(home, bench, "prices")
    if daily:
        return hist >= daily
    from datetime import date, timedelta
    return hist >= (date.today() - timedelta(days=7)).isoformat()


def cmd_scan(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    result = scanner.run_scan(
        home, rules, target_date=args.date,
        fetch=net.http_get, sleep=time.sleep, enrich_enabled=not args.no_enrich,
    )
    emit(result, rules)
    return EXIT_OK if result["ok"] else EXIT_DATA


def cmd_check(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    result = checker.run_check(
        home, args.ticker, rules,
        target_date=args.date,
        fetch=net.http_get, sleep=time.sleep,
        enrich_enabled=not args.no_enrich,
        no_fetch=args.no_fetch,
    )
    emit(result, rules)
    if result["ok"]:
        return EXIT_OK
    if result.get("reason") in ("bad_arguments", "outside_universe_disallowed"):
        return EXIT_CONFIG
    return EXIT_DATA


def cmd_verdict(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    try:
        result = ledger.record_verdict(
            home, args.ticker, args.date, args.drop_type, args.decision, args.reason, rules,
            wait_for=args.wait_for or "", wait_until=args.wait_until or "",
        )
    except OSError as exc:
        result = {"ok": False, "reason": "ledger_io_error", "summary_zh": "读写台账失败：{}。".format(exc)}
        emit(result, rules)
        return EXIT_DATA
    emit(result, rules)
    return EXIT_OK if result["ok"] else EXIT_CONFIG


def cmd_recent(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    try:
        result = ledger.get_recent(home, rules, days=args.days)
    except OSError as exc:
        result = {"ok": False, "reason": "ledger_io_error", "summary_zh": "读取台账失败：{}。".format(exc)}
        emit(result, rules)
        return EXIT_DATA
    emit(result, rules)
    return EXIT_OK if result["ok"] else EXIT_CONFIG


def cmd_track(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    result = tracker.run_track(home, rules, month=args.month, settled_month=args.settled_month)
    emit(result, rules)
    if result["ok"]:
        return EXIT_OK
    return EXIT_CONFIG if result.get("reason") == "bad_arguments" else EXIT_DATA


def cmd_backtest(args: argparse.Namespace, rules: Dict[str, Any]) -> int:
    home = data.resolve_home(args.home)
    long_range = "{} 年".format(data._range_years(rules["data"]["history_range"]))
    notes: List[str] = []
    warnings: List[str] = []
    folder = "history"
    if args.source == "daily":
        folder = "prices"
        notes.append("按要求只用每天扫描的数据（实际时长见报告开头）")
    elif not args.no_fetch and not args.refresh and _history_is_fresh(home, rules):
        notes.append("{}历史数据已经是最新的，沿用，不重拉".format(long_range))
    elif not args.no_fetch:
        try:
            res = data.update_history(home, rules, fetch=net.http_get, sleep=time.sleep)
            if not res["ok"]:
                notes.append("{}历史数据没拉到：{}".format(long_range, res["summary_zh"]))
        except data.DataSourceError as exc:
            notes.append("{}历史数据没拉到：{}".format(long_range, exc))
    if folder == "history" and not any((home / "history").glob("*.json")):
        folder = "prices"
        msg = "没有 {}历史数据，改用每天扫描的数据（实际时长见报告开头）：样本少、时间短，结论参考价值有限".format(long_range)
        notes.append(msg)
        warnings.append(msg)
    if folder == "prices" and args.source == "daily":
        warnings.append("这份报告只用了每天扫描的数据（实际时长见上一行），样本少、时间短，结论参考价值有限")
    result = backtest.run_backtest(home, rules, folder=folder, years=args.years, warnings=warnings)
    result["notes_zh"] = notes + result.get("notes_zh", [])
    emit(result, rules)
    return EXIT_OK if result["ok"] else EXIT_DATA


def _positive_years(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("年数要是数字")
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("年数必须是大于 0 的有限数字")
    return value


def _iso_date(text: str) -> str:
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        raise argparse.ArgumentTypeError("日期格式要是 YYYY-MM-DD（例如 2026-12-04）")
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        raise argparse.ArgumentTypeError("不是合法的日期：{}".format(text))


def _positive_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是大于 0 的整数")
    if value < 1:
        raise argparse.ArgumentTypeError("必须是大于 0 的整数")
    return value


def _year_month(text: str) -> str:
    m = tracker._valid_month(text)
    if not m:
        raise argparse.ArgumentTypeError("月份格式要是 YYYY-MM（例如 2026-12）")
    return m


def _ticker_arg(text: str) -> str:
    norm = checker.normalize_ticker(text)
    if not norm:
        raise argparse.ArgumentTypeError("股票代码格式不对（只能包含字母、数字、点或连字符，例如 AAPL、BRK.B）")
    return norm


class JsonArgumentParser(argparse.ArgumentParser):
    """参数写错时也输出 JSON，退出码 3（配置问题），不和"数据来源失败"的 2 混在一起。"""

    def error(self, message: str) -> None:
        _emit_failure("bad_arguments", "命令参数有误：{}。运行 --help 查看用法。".format(message))
        sys.exit(EXIT_CONFIG)


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(
        prog="hunter.py",
        description="股票猎手：标普 500「好公司被错杀」筛选工具。仅为筛选结果，不构成买卖建议。",
    )
    parser.add_argument("--home", help="状态目录（默认读环境变量 STOCK_HUNTER_HOME，再默认 ~/.stock-hunter）")
    sub = parser.add_subparsers(dest="command", metavar="<子命令>")
    sub.required = True

    p = sub.add_parser("rules", help="用中文讲解当前生效的全部规则")
    p.set_defaults(func=cmd_rules)

    p = sub.add_parser("selfcheck", help="环境自检：能不能跑、数据来源通不通、钥匙配没配、数据是哪天的")
    p.set_defaults(func=cmd_selfcheck)

    p = sub.add_parser("update", help="更新标普 500 名单（每月一次）和日线行情（Yahoo 为主，Massive 为备）")
    p.add_argument("--source", choices=["auto", "yahoo", "massive"], default="auto",
                   help="数据来源，默认 auto：先 Yahoo，被拒且配置了 MASSIVE_API_KEY 时自动改用 Massive")
    p.add_argument("--universe", action="store_true", help="强制刷新标普 500 名单")
    p.set_defaults(func=cmd_update)

    p = sub.add_parser("scan", help="全市场扫描：按规则筛选候选、分两档并附上情绪指标、财报和分析师数据，自动写入留底")
    p.add_argument("--date", type=_iso_date, help="指定扫描某一天（格式 YYYY-MM-DD）；不填则自动扫最新交易日并补扫跳过的日子")
    p.add_argument("--no-enrich", action="store_true", help="跳过财报和分析师数据查询（仅跑价格形态与前 3 项情绪指标）")
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("check", help="单只股票体检：列出每条规则当前值、门槛与离触发还差多少；标普外股票按需拉取并标注")
    p.add_argument("ticker", type=_ticker_arg, help="股票代码，例如 AAPL、ORCL、BRK.B")
    p.add_argument("--date", type=_iso_date, help="指定按哪天收盘数据体检（格式 YYYY-MM-DD）；不填则用最新收盘日")
    p.add_argument("--no-enrich", action="store_true", help="跳过财报和分析师数据查询")
    p.add_argument("--no-fetch", action="store_true", help="不联网拉取行情，仅使用本地已有数据")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("verdict", help="写回排雷结论（保留 / 暂缓 / 排除）；同一只同一天再写会覆盖并保留修改痕迹")
    p.add_argument("ticker", type=_ticker_arg, help="股票代码，例如 ORCL")
    p.add_argument("--date", type=_iso_date, required=True, help="候选所属交易日（格式 YYYY-MM-DD）")
    p.add_argument("--type", dest="drop_type", required=True,
                   help="下跌类型：dragged_by_market / after_earnings / company_news / unclear（或对应中文名）")
    p.add_argument("--decision", required=True, help="排雷结论：keep（保留）/ defer（暂缓）/ exclude（排除）（或对应中文名）")
    p.add_argument("--reason", required=True, help="大白话排雷理由")
    p.add_argument("--wait-for", help="结论为 defer（暂缓）时必填：在等什么事")
    p.add_argument("--wait-until", help="结论为 defer（暂缓）时必填：大约哪天（如 2026-12-14 或 2026年12月中旬）")
    p.set_defaults(func=cmd_verdict)

    p = sub.add_parser("recent", help="查看最近 N 个交易日的猎手候选与排雷结论（无结论显示未排雷）")
    p.add_argument("--days", type=_positive_int, default=5, help="查看最近几个交易日（默认 5）")
    p.set_defaults(func=cmd_recent)

    p = sub.add_parser("track", help="战绩统计：按次日开盘买与规则考核周期收盘对账，规则去重窗口内同股只算第一次，分组对比标普 500")
    p.add_argument("--month", type=_year_month, help="按发现月份汇总（格式 YYYY-MM，例如 2026-10，与 --settled-month 互斥）")
    p.add_argument("--settled-month", type=_year_month,
                   help="按主周期到期结算月份汇总，适合每月初汇总上月刚到期结算的一批（格式 YYYY-MM，与 --month 互斥）")
    p.set_defaults(func=cmd_track)

    p = sub.add_parser("backtest", help="历史验证：按规则回看长历史（规则文件 data.history_range），生成中文报告；"
                                        "长历史数据缺少或过期时先拉一次，约 10–15 分钟")
    p.add_argument("--years", type=_positive_years, help="只统计最近 N 年出现的信号（大于 0；默认用全部历史）")
    p.add_argument("--no-fetch", action="store_true", help="不拉数据，直接用已有的")
    p.add_argument("--refresh", action="store_true", help="即使长历史数据看起来是新的，也重新拉一次")
    p.add_argument("--source", choices=["history", "daily"], default="history",
                   help="history（默认）：长历史数据；daily：只用每天扫描的数据")
    p.set_defaults(func=cmd_backtest)
    return parser


def _emit_failure(reason: str, summary: str) -> None:
    print(json.dumps({"ok": False, "reason": reason, "summary_zh": summary, "data_date": None,
                      "disclaimer": FALLBACK_DISCLAIMER}, ensure_ascii=False, indent=2))


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rules = rules_mod.load_rules()
    except rules_mod.RulesError as exc:
        _emit_failure("rules_invalid", "规则文件有问题：{}".format(exc))
        return EXIT_CONFIG
    try:
        return args.func(args, rules)
    except Exception as exc:                      # 兜底：任何意外都给 agent 一份能读懂的 JSON
        _emit_failure("internal_error", "程序出错：{}: {}".format(type(exc).__name__, exc))
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
