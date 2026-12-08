"""个人自由交易复盘账本命令行接口与中文报表渲染。

退出码约定：
- 0 (EXIT_OK): 正常成功
- 2 (EXIT_STORE_ERR): 账本文件损坏、读写失败或 selfcheck 失败
- 3 (EXIT_INPUT_ERR): 参数格式错、必填纪律项缺失、交易不存在或状态/数量非法
"""

import argparse
import json
import math
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import ledger as ld
from . import store

EXIT_OK = 0
EXIT_STORE_ERR = 2
EXIT_INPUT_ERR = 3


class _CliParseError(Exception):
    pass


class JsonFriendlyArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliParseError(message)


def _emit_error(use_json: bool, message: str, exit_code: int) -> int:
    if use_json:
        print(json.dumps({"ok": False, "exit_code": exit_code, "error": message}, ensure_ascii=False))
    else:
        print("错误: {}".format(message))
    return exit_code


def _parse_yes_no(raw: str) -> bool:
    s = (raw or "").strip().lower()
    if s in ("yes", "y", "true", "1", "是"):
        return True
    if s in ("no", "n", "false", "0", "否"):
        return False
    raise ValueError("--followed-plan 须为 yes/no（或 是/否），收到: {!r}".format(raw))


def _parse_pct(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s or s == "%":
        raise ValueError("--target-gain 必须是有效正数或百分比（如 0.80 或 80%），收到: {!r}".format(raw))
    try:
        if s.endswith("%"):
            val = float(s[:-1].strip()) / 100.0
        else:
            val = float(s)
    except ValueError as exc:
        raise ValueError("--target-gain 必须是有效正数或百分比（如 0.80 或 80%），收到: {!r}".format(raw)) from exc
    if not math.isfinite(val) or val <= 0:
        raise ValueError("--target-gain 必须为有限正数，收到: {!r}".format(raw))
    return val


def _fmt_signed_opt(val: Optional[float]) -> str:
    if val is None:
        return "--"
    return "{:+,.2f}".format(val)


def _fmt_asset_zh(trade: Dict[str, Any]) -> str:
    a = trade["asset"]
    if a == "stock":
        return "正股"
    c = trade.get("contract") or {}
    side = "Call" if a == "option_call" else "Put"
    return "期权 {} {:.2f} {}".format(c.get("expiry") or "--", c.get("strike") or 0.0, side)


def _format_trade_detail_zh(t: Dict[str, Any]) -> str:
    pos = t["position"]
    plan = t["initial_plan"]
    cur = t["currency"]
    bf = " [历史补录]" if t.get("is_backfill") else ""
    lines = [
        "=== {} ｜ {} ({}) ｜ 状态: {}{} ===".format(
            t["id"], t["ticker"], _fmt_asset_zh(t), t["status"], bf
        ),
        "- 方向/币种/乘数: {} / {} / {:g} ｜ 开仓日: {} ｜ 平仓日: {}".format(
            t["direction"], cur, float(t["multiplier"]), t["opened_date"], t.get("closed_date") or "持仓中"
        ),
        "- 仓位与盈亏: 累计入场 {:g} ｜ 剩余 {:g} ｜ 加权成本 {:.4f} ｜ 累计费用 {:.2f} {} ｜ 已实现盈亏 {:+.2f} {}{}".format(
            pos["total_entry_qty"],
            pos["remaining_qty"],
            pos["avg_entry_price"],
            pos["total_fees"],
            cur,
            pos["realized_pnl"],
            cur,
            " ({:+.1%})".format(pos["realized_return_pct"]) if pos["realized_return_pct"] is not None else "",
        ),
        "【开仓锁死计划（防事后改口）】",
        "- 核心逻辑: {}".format(plan["thesis"]),
        "- 认错线:   {}".format(plan["invalidation"]),
    ]
    if plan.get("target_rule"):
        lines.append("- 止盈规则: {}".format(plan["target_rule"]))
    if plan.get("breakeven_spot") is not None or plan.get("target_price") is not None:
        be_side = plan.get("breakeven_profit_side") or ""
        be_txt = (
            "{}{:.2f}".format(be_side, plan["breakeven_spot"])
            if plan.get("breakeven_spot") is not None
            else "--"
        )
        tp_txt = "{:.2f}".format(plan["target_price"]) if plan.get("target_price") is not None else "--"
        lines.append("- 锁定锚点: 保本价 {} ｜ 目标止盈价 {}".format(be_txt, tp_txt))
    if plan.get("tags"):
        lines.append("- 策略标签: {}".format("、".join(plan["tags"])))
    if t.get("review"):
        rv = t["review"]
        lines.append("【平仓复盘结论】")
        lines.append(
            "- 平仓原因: {} ｜ 是否守纪律: {}".format(
                rv["close_reason_zh"], "是（守住原定计划）" if rv["followed_plan"] else "否（破戒）"
            )
        )
        lines.append("- 一句话教训: {}".format(rv["lesson"]))
    if t.get("void_reason"):
        lines.append("- 作废原因: {}".format(t["void_reason"]))
    lines.append("【操作流水】")
    for ev in t["events"]:
        if "qty" in ev:
            lines.append(
                "- {} [{}] 数量 {:g} @ {:.4f} (费 {:.2f}) ｜ {}".format(
                    ev["date"], ev["kind"], ev["qty"], ev["price"], ev.get("fee") or 0.0, ev.get("note") or ""
                )
            )
        else:
            lines.append("- {} [{}] {}".format(ev["date"], ev["kind"], ev.get("note") or ""))
    return "\n".join(lines)


def _format_bucket_zh(title: str, bucket: Dict[str, Any]) -> List[str]:
    lines = ["=== {}（持仓中 {} 笔 ｜ 已结案 {} 笔） ===".format(title, bucket["total_open"], bucket["total_closed"])]
    by_cur = bucket.get("by_currency") or {}
    if not by_cur:
        lines.append("- 暂无交易记录。")
        return lines
    for cur, data in by_cur.items():
        ov = data["overall"]
        lines.append("")
        short_part = (
            "；空头名义 {:,.2f} {}".format(data["open_short_notional"], cur)
            if data.get("open_short_notional", 0) > 0
            else ""
        )
        lines.append(
            "【币种: {}】持仓中 {} 笔（多头成本 {:,.2f} {}{}）".format(
                cur, data["open_count"], data["open_long_cost"], cur, short_part
            )
        )
        if ov["count"] == 0:
            lines.append("- 暂无已结案交易。")
            continue
        wr = "{:.1%}".format(ov["win_rate"]) if ov["win_rate"] is not None else "--"
        plr = "{:.2f}".format(ov["profit_loss_ratio"]) if ov["profit_loss_ratio"] is not None else "--"
        lines.append(
            "- 总览（{} 笔）: 胜 {} / 负 {} / 平 {}（胜率 {}）｜ 净盈亏 {:+,.2f} {} ｜ 盈亏比 {} ｜ 累计费用 {:,.2f}".format(
                ov["count"], ov["wins"], ov["losses"], ov["breakevens"], wr, ov["total_pnl"], cur, plr, ov["total_fees"]
            )
        )
        for label, key in (("正股", "stock"), ("期权", "option")):
            sub = data["by_asset"][key]
            if sub["count"] > 0:
                swr = "{:.1%}".format(sub["win_rate"]) if sub["win_rate"] is not None else "--"
                lines.append(
                    "  · {}（{} 笔）: 胜率 {} ｜ 净盈亏 {:+,.2f} {} ｜ 最大单笔盈 {} / 亏 {}".format(
                        label,
                        sub["count"],
                        swr,
                        sub["total_pnl"],
                        cur,
                        _fmt_signed_opt(sub["max_win"]),
                        _fmt_signed_opt(sub["max_loss"]),
                    )
                )
        disc = data["discipline_comparison"]
        f_g = disc["followed_plan"]
        v_g = disc["violated_plan"]
        dr = "{:.1%}".format(disc["discipline_rate"]) if disc["discipline_rate"] is not None else "--"
        lines.append("- 纪律照妖镜（守纪律率 {}）:".format(dr))
        lines.append(
            "  · 守住原定计划（{} 笔）: 胜率 {} ｜ 净盈亏 {:+,.2f} {} ｜ 单笔均值 {}".format(
                f_g["count"],
                "{:.1%}".format(f_g["win_rate"]) if f_g["win_rate"] is not None else "--",
                f_g["total_pnl"],
                cur,
                _fmt_signed_opt(f_g["avg_pnl"]),
            )
        )
        lines.append(
            "  · 破戒操作（{} 笔）:     胜率 {} ｜ 净盈亏 {:+,.2f} {} ｜ 单笔均值 {}".format(
                v_g["count"],
                "{:.1%}".format(v_g["win_rate"]) if v_g["win_rate"] is not None else "--",
                v_g["total_pnl"],
                cur,
                _fmt_signed_opt(v_g["avg_pnl"]),
            )
        )
        if data["by_close_reason"]:
            parts = [
                "{} {}笔({:+,.2f})".format(v["label_zh"], v["count"], v["total_pnl"])
                for v in data["by_close_reason"].values()
            ]
            lines.append("- 平仓归因分布: " + "；".join(parts))
    return lines


def _get_home(args: argparse.Namespace) -> Optional[str]:
    return getattr(args, "home", None)


def _get_json(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "json", False))


def cmd_open(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    tags = [s.strip() for s in (args.tags or "").split(",") if s.strip()]
    tg_pct = _parse_pct(args.target_gain)
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.open_trade(
            ledger,
            ticker=args.ticker,
            asset=args.asset,
            qty=args.qty,
            price=args.price,
            thesis=args.thesis,
            invalidation=args.invalidation,
            currency=args.currency,
            direction=args.direction,
            trade_date=args.date,
            fee=args.fee,
            multiplier=args.multiplier,
            expiry=args.expiry,
            strike=args.strike,
            breakeven_spot=args.breakeven_spot,
            target_rule=args.target_rule,
            target_premium=args.target_premium,
            target_gain_pct=tg_pct,
            tags=tags,
            is_backfill=args.backfill,
            backfill_source=args.backfill_source,
        )
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已开仓入账并锁死原定计划：\n" + _format_trade_detail_zh(trade))
    return EXIT_OK


def cmd_add(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.add_position(
            ledger, args.trade_id, qty=args.qty, price=args.price, trade_date=args.date, fee=args.fee, note=args.note or ""
        )
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已记录分批加仓：\n" + _format_trade_detail_zh(trade))
    return EXIT_OK


def cmd_trim(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.trim_position(
            ledger, args.trade_id, qty=args.qty, price=args.price, trade_date=args.date, fee=args.fee, note=args.note or ""
        )
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已记录部分减仓/分批止盈：\n" + _format_trade_detail_zh(trade))
    return EXIT_OK


def cmd_close(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    followed = _parse_yes_no(args.followed_plan)
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.close_trade(
            ledger,
            args.trade_id,
            price=args.price,
            close_reason=args.reason,
            followed_plan=followed,
            lesson=args.lesson,
            trade_date=args.date,
            fee=args.fee,
        )
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已平仓结案并保存复盘：\n" + _format_trade_detail_zh(trade))
    return EXIT_OK


def cmd_note(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.append_note(ledger, args.trade_id, note=args.text, note_date=args.date)
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已追加复盘笔记（{}）。".format(trade["id"]))
    return EXIT_OK


def cmd_void(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    with store.ledger_lock(home):
        ledger = store.load_ledger(home)
        trade = ld.void_trade(ledger, args.trade_id, reason=args.reason)
        store.save_ledger(home, ledger)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print("已软作废误录单 {}（原因: {}），不计入复盘统计。".format(trade["id"], args.reason))
    return EXIT_OK


def cmd_show(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    ledger = store.load_ledger(home)
    trade = ld.find_trade(ledger, args.trade_id)
    if _get_json(args):
        print(json.dumps({"ok": True, "trade": trade}, ensure_ascii=False, indent=2))
    else:
        print(_format_trade_detail_zh(trade))
    return EXIT_OK


def cmd_list(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    ledger = store.load_ledger(home)
    items = list(ledger["trades"])
    if args.status != "all":
        items = [t for t in items if t["status"] == args.status]
    if args.asset == "stock":
        items = [t for t in items if t["asset"] == "stock"]
    elif args.asset == "option":
        items = [t for t in items if ld.is_option_asset(t["asset"])]
    if args.ticker:
        sym = ld.normalize_ticker(args.ticker)
        items = [t for t in items if t["ticker"] == sym]
    if args.scope == "live":
        items = [t for t in items if not t.get("is_backfill")]
    elif args.scope == "backfill":
        items = [t for t in items if t.get("is_backfill")]

    items.sort(key=lambda t: (t["opened_date"], t["id"]))

    if _get_json(args):
        print(json.dumps({"ok": True, "count": len(items), "trades": items}, ensure_ascii=False, indent=2))
        return EXIT_OK

    if not items:
        print("暂无符合条件的交易记录。")
        return EXIT_OK

    print("共 {} 条交易记录：".format(len(items)))
    for t in items:
        pos = t["position"]
        bf = "[补录]" if t.get("is_backfill") else "[实时]"
        if t["status"] == "void":
            summary = "已作废（原因: {}）".format(t.get("void_reason") or "未明")
        elif t["status"] == "closed":
            summary = "{:+.2f} {}".format(pos["realized_pnl"], t["currency"])
        else:
            summary = "持仓余 {:g} @ {:.2f}".format(pos["remaining_qty"], pos["avg_entry_price"])
        print(
            "- {} {} [{}] {} ({}) ｜ {} ｜ 认错线: {}".format(
                t["id"], bf, t["status"], t["ticker"], _fmt_asset_zh(t), summary, t["initial_plan"]["invalidation"]
            )
        )
    return EXIT_OK


def cmd_stats(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    ledger = store.load_ledger(home)
    rep = ld.compute_stats(ledger, from_date=args.from_date, to_date=args.to_date, scope=args.scope)
    rep["ok"] = True
    if _get_json(args):
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return EXIT_OK

    lines = []
    if "live" in rep:
        lines.extend(_format_bucket_zh("实时交易复盘统计（主口径）", rep["live"]))
    if "backfill" in rep and (rep["backfill"]["total_open"] > 0 or rep["backfill"]["total_closed"] > 0 or args.scope == "backfill"):
        lines.append("")
        lines.extend(_format_bucket_zh("历史补录单参考统计（独立隔离，不污染纪律率）", rep["backfill"]))
    if "combined_all" in rep:
        lines.append("")
        lines.extend(_format_bucket_zh("全部合计参考", rep["combined_all"]))
    lines.append("")
    lines.append("说明: " + rep["note"])
    print("\n".join(lines))
    return EXIT_OK


def cmd_export(args: argparse.Namespace) -> int:
    home = store.resolve_home_dir(_get_home(args))
    ledger = store.load_ledger(home)
    out_path = store.export_ledger_atomic(home, ledger, args.output, force=args.force)
    if _get_json(args):
        print(json.dumps({"ok": True, "exported_path": str(out_path), "count": len(ledger["trades"])}, ensure_ascii=False))
    else:
        print("已导出 {} 条交易记录至: {}".format(len(ledger["trades"]), out_path))
    return EXIT_OK


def cmd_selfcheck(args: argparse.Namespace) -> int:
    """在隔离临时目录运行纯虚构样例全生命周期闭环自检（绝不污染真实账本）。"""
    checks = []
    ok = True
    tmp_dir = Path(tempfile.mkdtemp(prefix="tj-selfcheck-"))
    try:
        try:
            store.resolve_home_dir(str(store.SKILL_ROOT / "bad-home"))
            iso_ok = False
        except ValueError:
            iso_ok = True
        checks.append({"name": "home_isolation_guard", "ok": iso_ok})
        if not iso_ok:
            ok = False

        lgr = store.load_ledger(tmp_dir)
        t1 = ld.open_trade(
            lgr, ticker="DEMO", asset="call", qty=1, price=10.0, fee=2.0,
            thesis="示例波段逻辑", invalidation="跌破示例支撑位 90",
            currency="USD", expiry="2027-06-18", strike=100.0, target_gain_pct=0.80,
            trade_date="2026-12-01",
        )
        ld.add_position(lgr, t1["id"], qty=1, price=12.0, fee=2.0, trade_date="2026-12-03")
        ld.trim_position(lgr, t1["id"], qty=1, price=18.0, fee=2.0, trade_date="2026-12-10")
        ld.close_trade(
            lgr, t1["id"], price=20.0, fee=2.0, close_reason="target_hit",
            followed_plan=True, lesson="分批止盈守纪律示例", trade_date="2026-12-15",
        )
        t2 = ld.open_trade(
            lgr, ticker="00700", asset="stock", qty=100, price=100.0,
            thesis="历史补录示例", invalidation="跌破 90",
            currency="HKD", trade_date="2026-11-01", is_backfill=True,
        )
        ld.close_trade(
            lgr, t2["id"], price=90.0, close_reason="held_past_stop",
            followed_plan=False, lesson="历史补录复盘示例", trade_date="2026-11-10",
        )
        store.save_ledger(tmp_dir, lgr)
        reloaded = store.load_ledger(tmp_dir)
        st = ld.compute_stats(reloaded)

        # 2张均价 11.0；1张18卖(+700) + 1张20卖(+900) - 总费 8 = +1592 USD；保本 110.0；目标 18.0
        usd_live = st["live"]["by_currency"]["USD"]
        math_ok = (
            abs(usd_live["overall"]["total_pnl"] - 1592.0) < 1e-6
            and usd_live["discipline_comparison"]["discipline_rate"] == 1.0
            and "HKD" not in st["live"]["by_currency"]
            and "HKD" in st["backfill"]["by_currency"]
            and abs(t1["initial_plan"]["breakeven_spot"] - 110.0) < 1e-6
            and abs(t1["initial_plan"]["target_price"] - 18.0) < 1e-6
        )
        checks.append({"name": "ledger_lifecycle_and_isolation", "ok": math_ok})
        if not math_ok:
            ok = False
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    res = {"ok": ok, "summary_zh": "自检全部通过，可以使用" if ok else "自检存在异常项", "checks": checks}
    if _get_json(args):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("自检结果: {}".format(res["summary_zh"]))
        for c in checks:
            print("- {}: {}".format(c["name"], "OK" if c["ok"] else "FAIL"))
    return EXIT_OK if ok else EXIT_STORE_ERR


def build_parser() -> JsonFriendlyArgumentParser:
    # 共享父解析器：让 --home 与 --json 放在子命令前或后均能正常识别
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--home",
        default=argparse.SUPPRESS,
        help="显式指定账本数据目录（默认读 TRADE_JOURNAL_HOME 或 ~/.trade-journal）",
    )
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出结构化 JSON")

    p = JsonFriendlyArgumentParser(
        prog="trade_journal.py",
        parents=[common],
        description="个人自由交易复盘账本（正股/期权全生命周期、分币种、补录隔离与纪律照妖镜）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_op = sub.add_parser("open", parents=[common], help="记录新开仓并锁死买入逻辑、认错线与止盈锚点")
    p_op.add_argument("ticker", help="标的代码，如 AAPL / 00700")
    p_op.add_argument("--asset", required=True, help="stock / call(option_call) / put(option_put)")
    p_op.add_argument("--qty", required=True, type=float, help="股数或期权张数")
    p_op.add_argument("--price", required=True, type=float, help="开仓成交价（期权为每股权利金）")
    p_op.add_argument("--thesis", required=True, help="买入核心逻辑（必填，写死不可改）")
    p_op.add_argument("--invalidation", required=True, help="逻辑证伪认错线（必填，明确价位或事件）")
    p_op.add_argument("--currency", default="USD", help="币种：USD / HKD / CNY（默认 USD）")
    p_op.add_argument("--direction", default="long", choices=["long", "short"], help="方向（默认 long）")
    p_op.add_argument("--date", help="开仓日期 YYYY-MM-DD（默认今日）")
    p_op.add_argument("--fee", type=float, default=0.0, help="手续费（默认 0）")
    p_op.add_argument("--multiplier", type=float, help="合约乘数（默认正股 1、期权 100）")
    p_op.add_argument("--expiry", help="期权到期日 YYYY-MM-DD（期权必填）")
    p_op.add_argument("--strike", type=float, help="期权行权价（期权必填）")
    p_op.add_argument("--breakeven-spot", type=float, help="保本正股价（期权未填时自动算并锁死）")
    p_op.add_argument("--target-rule", help="止盈目标规则文字（如 权利金涨+80%卖出）")
    p_op.add_argument("--target-premium", type=float, help="锁定的目标止盈价/权利金（与 --target-gain 互斥）")
    p_op.add_argument("--target-gain", help="按目标收益率自动算目标价（如 0.80 或 80%，与 --target-premium 互斥）")
    p_op.add_argument("--tags", help="逗号分隔策略标签，如 波段,财报后")
    p_op.add_argument("--backfill", action="store_true", help="标记为历史补录单（统计时与实时记录隔离）")
    p_op.add_argument("--backfill-source", help="补录来源备注（如 历史成交单）")
    p_op.set_defaults(func=cmd_open)

    p_ad = sub.add_parser("add", parents=[common], help="对持仓中的交易记录分批加仓")
    p_ad.add_argument("trade_id", help="交易编号，如 TJ-20261201-0001")
    p_ad.add_argument("--qty", required=True, type=float)
    p_ad.add_argument("--price", required=True, type=float)
    p_ad.add_argument("--date", help="加仓日期 YYYY-MM-DD")
    p_ad.add_argument("--fee", type=float, default=0.0)
    p_ad.add_argument("--note", help="加仓理由备注")
    p_ad.set_defaults(func=cmd_add)

    p_tr = sub.add_parser("trim", parents=[common], help="对持仓中的交易记录部分减仓/分批止盈")
    p_tr.add_argument("trade_id", help="交易编号")
    p_tr.add_argument("--qty", required=True, type=float)
    p_tr.add_argument("--price", required=True, type=float)
    p_tr.add_argument("--date", help="减仓日期 YYYY-MM-DD")
    p_tr.add_argument("--fee", type=float, default=0.0)
    p_tr.add_argument("--note", help="减仓备注")
    p_tr.set_defaults(func=cmd_trim)

    p_cl = sub.add_parser("close", parents=[common], help="平掉全部剩余仓位并填写复盘结案")
    p_cl.add_argument("trade_id", help="交易编号")
    p_cl.add_argument("--price", required=True, type=float, help="平仓成交价（仅期权到期归零填 0）")
    p_cl.add_argument("--reason", required=True, choices=list(ld.VALID_CLOSE_REASONS.keys()), help="平仓原因分类")
    p_cl.add_argument("--followed-plan", required=True, help="是否遵守原定纪律：yes 或 no")
    p_cl.add_argument("--lesson", required=True, help="一句话复盘教训（必填）")
    p_cl.add_argument("--date", help="平仓日期 YYYY-MM-DD")
    p_cl.add_argument("--fee", type=float, default=0.0)
    p_cl.set_defaults(func=cmd_close)

    p_nt = sub.add_parser("note", parents=[common], help="为某笔交易追加持仓日志或事后复盘笔记")
    p_nt.add_argument("trade_id")
    p_nt.add_argument("--text", required=True, help="笔记正文")
    p_nt.add_argument("--date", help="日期 YYYY-MM-DD")
    p_nt.set_defaults(func=cmd_note)

    p_vd = sub.add_parser("void", parents=[common], help="软作废误录单（留痕审计，不计入统计）")
    p_vd.add_argument("trade_id")
    p_vd.add_argument("--reason", required=True, help="作废原因")
    p_vd.set_defaults(func=cmd_void)

    p_sh = sub.add_parser("show", parents=[common], help="查看单笔交易的锁死计划、完整流水与复盘结论")
    p_sh.add_argument("trade_id")
    p_sh.set_defaults(func=cmd_show)

    p_ls = sub.add_parser("list", parents=[common], help="列出持仓中或历史交易记录（按开仓日排序）")
    p_ls.add_argument("--status", default="open", choices=["open", "closed", "void", "all"])
    p_ls.add_argument("--asset", default="all", choices=["stock", "option", "all"])
    p_ls.add_argument("--ticker")
    p_ls.add_argument("--scope", default="all", choices=["live", "backfill", "all"])
    p_ls.set_defaults(func=cmd_list)

    p_st = sub.add_parser("stats", parents=[common], help="分币种、分资产与「守纪律 vs 破戒」对照复盘统计")
    p_st.add_argument("--from", dest="from_date", help="开始日期 YYYY-MM-DD")
    p_st.add_argument("--to", dest="to_date", help="结束日期 YYYY-MM-DD")
    p_st.add_argument("--scope", default="split", choices=list(ld.VALID_SCOPES), help="默认 split 将实时与补录严格分开")
    p_st.set_defaults(func=cmd_stats)

    p_ex = sub.add_parser("export", parents=[common], help="将当前账本完整原子导出到外部 JSON 文件备份")
    p_ex.add_argument("--output", required=True, help="导出文件路径（禁止导出到技能目录或覆盖活跃账本）")
    p_ex.add_argument("--force", action="store_true", help="允许覆盖已存在的导出目标文件")
    p_ex.set_defaults(func=cmd_export)

    p_ck = sub.add_parser("selfcheck", parents=[common], help="在隔离临时目录运行全生命周期闭环自检")
    p_ck.set_defaults(func=cmd_selfcheck)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
        return args.func(args)
    except _CliParseError as exc:
        return _emit_error(want_json, "命令行参数错误: {}".format(exc), EXIT_INPUT_ERR)
    except (ValueError, ld.TradeNotFoundError) as exc:
        return _emit_error(want_json, str(exc), EXIT_INPUT_ERR)
    except store.StoreError as exc:
        return _emit_error(want_json, str(exc), EXIT_STORE_ERR)
    except Exception as exc:
        return _emit_error(want_json, "运行发生未预期异常: {}".format(type(exc).__name__), EXIT_STORE_ERR)


if __name__ == "__main__":
    sys.exit(main())
