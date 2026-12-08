"""美股事件日历防撞车工具命令行接口。

退出码约定：
- 0 (EXIT_OK): 成功（含部分源未配置钥匙或单源降级但至少有一个可用数据源）
- 2 (EXIT_DATA_ERR): 所有数据源均不可用或 selfcheck 存在失败项
- 3 (EXIT_INPUT_ERR): 命令行参数格式错误、股票代码非法或数值越界
"""

import argparse
import datetime
import json
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import calendar_core, sources

EXIT_OK = 0
EXIT_DATA_ERR = 2
EXIT_INPUT_ERR = 3

# 合法美股代码：字母开头，允许内部 . 或 -（如 BRK.B / BF-B），禁止尾随 . 或 -
_TICKER_RE = re.compile(r"^[A-Za-z](?:[A-Za-z0-9.\-]{0,8}[A-Za-z0-9])?$")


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


def _parse_iso_date(raw: str, name: str) -> datetime.date:
    s = (raw or "").strip()
    try:
        d = datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError("{} 必须为 YYYY-MM-DD 格式，收到: {!r}".format(name, raw)) from exc
    if d.isoformat() != s:
        raise ValueError("{} 必须为 YYYY-MM-DD 格式，收到: {!r}".format(name, raw))
    return d


def _parse_tickers(raw: Optional[str]) -> List[str]:
    if raw is None:
        return []
    parts = [p for p in re.split(r"[,;\s]+", raw.strip()) if p]
    if not parts:
        raise ValueError("--tickers 不能为空白或仅含分隔符")
    out: List[str] = []
    seen = set()
    for part in parts:
        sym = part.upper()
        if not _TICKER_RE.match(sym):
            raise ValueError("非法股票代码: {!r}".format(part))
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def _collect_window(
    start_date: datetime.date,
    end_date: datetime.date,
    tickers: List[str],
    include_medium: bool = False,
    macro_window_cap_days: int = 31,
) -> Tuple[Dict[str, Any], int]:
    """拉取并汇总四大数据源，返回 (report_dict, exit_code)。"""
    sources_status: Dict[str, Dict[str, Any]] = {}
    notes: List[str] = []
    all_events: List[Dict[str, Any]] = []
    ok_sources = 0

    # 1. 美联储官网 FOMC（覆盖整个 start..end）
    fomc_dates_all = set()
    try:
        fomc_all = sources.fetch_fomc_events()
        fomc_dates_all = {e["date"] for e in fomc_all if e["importance"] == "high"}
        fomc_in_range = [
            e
            for e in fomc_all
            if start_date <= datetime.date.fromisoformat(e["date"]) <= end_date
            and (e["importance"] == "high" or include_medium)
        ]
        all_events.extend(fomc_in_range)
        sources_status["federalreserve_fomc"] = {
            "status": "ok",
            "note": "已覆盖 FOMC 黄金日程（窗口命中 {} 场）".format(len(fomc_in_range)),
        }
        ok_sources += 1
    except sources.SourceError as exc:
        sources_status["federalreserve_fomc"] = {"status": "error", "note": str(exc)}

    # 2. Nasdaq 宏观日历（并发拉取 + 日期/夏令时双校准 + 缺失日如实回报）
    nasdaq_end = min(end_date, start_date + datetime.timedelta(days=macro_window_cap_days))
    if nasdaq_end < end_date:
        notes.append(
            "Nasdaq 逐日宏观明细覆盖至 {}（前 {} 天）；更远期仍完整覆盖 FOMC 会议、个股财报与除息日".format(
                nasdaq_end.isoformat(), macro_window_cap_days
            )
        )
    try:
        calibrated, offset, cal_note, missing_dates = sources.fetch_nasdaq_macro_window(
            start_date, nasdaq_end, fomc_decision_dates=fomc_dates_all
        )
        macro_events = calendar_core.classify_and_merge_nasdaq_macro(
            calibrated,
            include_medium=include_medium,
            fomc_dates_already_covered=fomc_dates_all,
        )
        all_events.extend(macro_events)
        if missing_dates:
            sources_status["nasdaq_macro"] = {
                "status": "partial",
                "offset_days": offset,
                "missing_dates": missing_dates,
                "note": "{}；窗口命中 {} 条，但有 {} 天拉取失败（缺失: {}）".format(
                    cal_note, len(macro_events), len(missing_dates), ", ".join(missing_dates[:6])
                ),
            }
        else:
            sources_status["nasdaq_macro"] = {
                "status": "ok",
                "offset_days": offset,
                "missing_dates": [],
                "note": "{}；窗口命中 {} 条".format(cal_note, len(macro_events)),
            }
        ok_sources += 1
    except sources.SourceError as exc:
        sources_status["nasdaq_macro"] = {"status": "error", "note": str(exc)}

    # 3. Finnhub 财报日历
    if tickers:
        earn_events, earn_st = sources.fetch_finnhub_earnings(tickers, start_date, end_date)
        all_events.extend(earn_events)
        sources_status["finnhub_earnings"] = earn_st
        if earn_st["status"] in ("ok", "partial"):
            ok_sources += 1
    else:
        sources_status["finnhub_earnings"] = {"status": "skipped", "note": "仅查宏观模式，未指定个股代码"}

    # 4. Massive 除息日
    if tickers:
        div_events, div_st = sources.fetch_massive_dividends(tickers, start_date, end_date)
        all_events.extend(div_events)
        sources_status["massive_dividends"] = div_st
        if div_st["status"] in ("ok", "partial"):
            ok_sources += 1
    else:
        sources_status["massive_dividends"] = {"status": "skipped", "note": "仅查宏观模式，未指定个股代码"}

    if ok_sources == 0:
        return (
            {
                "ok": False,
                "exit_code": EXIT_DATA_ERR,
                "error": "全部已启用数据源均拉取失败，无法生成可靠事件日历",
                "sources_status": sources_status,
            },
            EXIT_DATA_ERR,
        )

    all_events.sort(
        key=lambda e: (
            e["date"],
            0 if e["importance"] == "high" else 1,
            e.get("time_et") or "99:99",
            e.get("ticker") or "",
            e["subtype"],
        )
    )
    enriched = calendar_core.enrich_event_times(all_events)
    warnings = calendar_core.detect_collisions(enriched, ref_date=start_date)

    report = {
        "ok": True,
        "window": {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "macro_detail_end": nasdaq_end.isoformat(),
            "days": (end_date - start_date).days,
            "timezone_anchor": "US/Eastern",
        },
        "tickers": tickers,
        "include_medium": include_medium,
        "event_count": len(enriched),
        "events": enriched,
        "collision_warnings": warnings,
        "sources_status": sources_status,
        "notes": notes,
        "disclaimer": "仅为公开财经日历与公司事件聚合，不构成买卖建议；突发政策、临时监管调查与公司突击公告不在预定日历内，仍须配合实时新闻搜索。",
    }
    return report, EXIT_OK


def _print_all_failed_zh(report: Dict[str, Any]) -> None:
    print("错误: " + str(report.get("error")))
    for src, st in (report.get("sources_status") or {}).items():
        print("- {}: [{}] {}".format(src, st.get("status", "unknown"), st.get("note", "")))


def cmd_upcoming(args: argparse.Namespace) -> int:
    try:
        start_d = _parse_iso_date(args.from_date, "--from") if args.from_date else calendar_core.today_et()
        if args.days < 1 or args.days > 90:
            raise ValueError("--days 须在 1 到 90 之间，收到: {}".format(args.days))
        tickers = _parse_tickers(args.tickers)
    except ValueError as exc:
        return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)

    end_d = start_d + datetime.timedelta(days=args.days)
    report, rc = _collect_window(start_d, end_d, tickers=tickers, include_medium=args.include_medium)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if rc != EXIT_OK:
            _print_all_failed_zh(report)
        else:
            print(calendar_core.format_calendar_zh(report))
    return rc


def cmd_macro(args: argparse.Namespace) -> int:
    args.tickers = None
    return cmd_upcoming(args)


def _tri_state_flag(
    hit: bool, source_status: str, is_truncated: bool
) -> Optional[bool]:
    """命中返回 True；未命中但源不可用或窗口截断返回 None（未知，杜绝假阴性 false）。"""
    if hit:
        return True
    if source_status != "ok" or is_truncated:
        return None
    return False


def _fmt_tri_zh(val: Optional[bool], unknown_reason: str, unannounced_hint: bool = False) -> str:
    if val is True:
        return "是"
    if val is None:
        return "未知（{}）".format(unknown_reason)
    if unannounced_hint:
        return "暂未排定（远期季度财报日可能尚未官宣）"
    return "否"


def cmd_check_window(args: argparse.Namespace) -> int:
    try:
        tickers = _parse_tickers(args.ticker)
        if len(tickers) != 1:
            raise ValueError("check-window 每次只接受单个标的代码，收到: {!r}".format(args.ticker))
        start_d = _parse_iso_date(args.from_date, "--from") if args.from_date else calendar_core.today_et()
        expiry_d = _parse_iso_date(args.expiry, "--expiry")
        if expiry_d < start_d:
            raise ValueError("到期日 {} 早于起始日 {}".format(expiry_d.isoformat(), start_d.isoformat()))
        if args.max_days < 1 or args.max_days > 365:
            raise ValueError("--max-days 须在 1 到 365 之间，收到: {}".format(args.max_days))
    except ValueError as exc:
        return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)

    capped_end = min(expiry_d, start_d + datetime.timedelta(days=args.max_days))
    is_truncated = capped_end < expiry_d
    dte = (expiry_d - start_d).days
    report, rc = _collect_window(
        start_d,
        capped_end,
        tickers=tickers,
        include_medium=args.include_medium,
        macro_window_cap_days=min(21, (capped_end - start_d).days),
    )
    if rc == EXIT_OK:
        if is_truncated:
            report["notes"].append(
                "合约到期日 {} 超过 --max-days({})，本次已覆盖至 {}，截断区间内未命中项标记为未知(null)".format(
                    expiry_d.isoformat(), args.max_days, capped_end.isoformat()
                )
            )
        ss = report["sources_status"]
        earn_st = ss.get("finnhub_earnings", {}).get("status", "error")
        div_st = ss.get("massive_dividends", {}).get("status", "error")
        fomc_st = ss.get("federalreserve_fomc", {}).get("status", "error")

        hit_earn = any(e["category"] == "earnings" for e in report["events"])
        hit_div = any(e["category"] == "dividend" for e in report["events"])
        hit_fomc = any(e["subtype"] == "fomc" and e["importance"] == "high" for e in report["events"])

        cross_earn = _tri_state_flag(hit_earn, earn_st, is_truncated)
        cross_div = _tri_state_flag(hit_div, div_st, is_truncated)
        cross_fomc = _tri_state_flag(hit_fomc, fomc_st, is_truncated)

        if cross_earn is False and dte >= 30:
            report["notes"].append(
                "该合约存续期达 {} 天，当前财报日历暂未排定远期财报日（美股公司常提前 2–4 周才官宣），仍须留意季度财报窗口".format(dte)
            )

        near_14d = [
            e
            for e in report["events"]
            if (datetime.date.fromisoformat(e["date"]) - start_d).days <= 14
        ]
        beyond_14d = [
            e
            for e in report["events"]
            if (datetime.date.fromisoformat(e["date"]) - start_d).days > 14
        ]
        report["option_window_split"] = {
            "expiry": expiry_d.isoformat(),
            "dte": dte,
            "scanned_end": capped_end.isoformat(),
            "macro_detail_end": report["window"]["macro_detail_end"],
            "is_truncated": is_truncated,
            "near_14d_count": len(near_14d),
            "beyond_14d_count": len(beyond_14d),
            "crosses_earnings": cross_earn,
            "crosses_ex_dividend": cross_div,
            "crosses_fomc": cross_fomc,
        }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if rc != EXIT_OK:
            _print_all_failed_zh(report)
        else:
            sp = report["option_window_split"]
            ss = report["sources_status"]
            status_zh_map = {
                "unconfigured": "未配置密钥",
                "error": "接口异常",
                "partial": "部分失败",
                "skipped": "已跳过",
            }
            def _unk_reason(st_code: str) -> str:
                parts = []
                if is_truncated:
                    parts.append("窗口截断")
                if st_code != "ok":
                    parts.append(status_zh_map.get(st_code, st_code))
                return "、".join(parts) or "源不可用"

            earn_reason = _unk_reason(ss.get("finnhub_earnings", {}).get("status", "error"))
            div_reason = _unk_reason(ss.get("massive_dividends", {}).get("status", "error"))
            fomc_reason = _unk_reason(ss.get("federalreserve_fomc", {}).get("status", "error"))
            print(
                "【期权存续期快览：{} 到期 {}（剩余 {} 天）】横跨财报: {} ｜ 横跨除息: {} ｜ 横跨 FOMC: {} ｜ 14天内事件: {} 条 ｜ 15天至到期事件: {} 条\n".format(
                    tickers[0],
                    sp["expiry"],
                    sp["dte"],
                    _fmt_tri_zh(sp["crosses_earnings"], earn_reason, unannounced_hint=(dte >= 30)),
                    _fmt_tri_zh(sp["crosses_ex_dividend"], div_reason),
                    _fmt_tri_zh(sp["crosses_fomc"], fomc_reason),
                    sp["near_14d_count"],
                    sp["beyond_14d_count"],
                )
            )
            print(calendar_core.format_calendar_zh(report))
    return rc


def cmd_selfcheck(args: argparse.Namespace) -> int:
    checks = []
    ok = True

    # 1. FOMC HTML 解析（含跨月、星号、脚注防护、注释剥离）
    sample_html = (
        '<!-- 2099 FOMC Meetings -->'
        '<div class="panel-heading"><h4>2026 FOMC Meetings</h4></div>'
        '<div class="fomc-meeting"><div class="fomc-meeting__month"><strong>April–May</strong></div>'
        '<div class="fomc-meeting__date">30-1* (1)</div></div>'
        '<div class="fomc-meeting"><div class="fomc-meeting__month"><strong>December</strong></div>'
        '<div class="fomc-meeting__date">8-9*</div></div>'
    )
    parsed_fomc = sources.parse_fomc_html(sample_html)
    fomc_ok = (
        len(parsed_fomc) == 2
        and parsed_fomc[0]["date"] == "2026-05-01"
        and parsed_fomc[0]["has_sep"] is True
        and parsed_fomc[1]["date"] == "2026-12-09"
    )
    checks.append({"name": "fomc_parser", "ok": fomc_ok})
    if not fomc_ok:
        ok = False

    # 2. Nasdaq 偏移自校准 + 夏令时小时校准
    fake_raw = {"2026-12-10": [{"event_name": "Fed Interest Rate Decision", "time_et": "14:00"}]}
    off, _, verified = sources.detect_nasdaq_date_offset(fake_raw, fomc_decision_dates={"2026-12-09"})
    dst_rows = sources._apply_hour_shift_to_rows(
        datetime.date(2026, 6, 10), [{"event_name": "CPI", "time_et": "07:30"}]
    )
    cal_ok = off == -1 and verified and dst_rows[0][1]["time_et"] == "08:30"
    checks.append({"name": "nasdaq_date_and_dst_calibration", "ok": cal_ok, "detected_offset": off})
    if not cal_ok:
        ok = False

    # 3. 宏观纪要正则与双时区换算
    merged_min = calendar_core.classify_and_merge_nasdaq_macro(
        {"2026-07-08": [{"event_name": "FOMC Meeting Minutes", "time_et": "14:00"}]}
    )
    _, bj_w = calendar_core.et_to_beijing_label("2026-12-09", "14:00")
    _, bj_s = calendar_core.et_to_beijing_label("2026-06-17", "14:00")
    tz_ok = len(merged_min) == 1 and bj_w == "2026-12-10 03:00 北京" and bj_s == "2026-06-18 02:00 北京"
    checks.append({"name": "macro_rules_and_dst", "ok": tz_ok})
    if not tz_ok:
        ok = False

    if args.online:
        fomc_dates_live = set()
        try:
            fomc_live = sources.fetch_fomc_events()
            fomc_dates_live = {e["date"] for e in fomc_live if e["importance"] == "high"}
            checks.append({"name": "online_fomc", "ok": len(fomc_live) >= 8, "count": len(fomc_live)})
            if len(fomc_live) < 8:
                ok = False
        except Exception as exc:
            checks.append({"name": "online_fomc", "ok": False, "error": str(exc)})
            ok = False

        try:
            ref = calendar_core.today_et()
            _, off_live, note_live, missing_live = sources.fetch_nasdaq_macro_window(
                ref, ref + datetime.timedelta(days=3), fomc_decision_dates=fomc_dates_live
            )
            n_ok = len(missing_live) == 0
            checks.append({"name": "online_nasdaq_macro", "ok": n_ok, "offset": off_live, "note": note_live})
            if not n_ok:
                ok = False
        except Exception as exc:
            checks.append({"name": "online_nasdaq_macro", "ok": False, "error": str(exc)})
            ok = False

        fk = os.environ.get("FINNHUB_API_KEY", "").strip()
        if fk:
            _, st_f = sources.fetch_finnhub_earnings(["SPY"], calendar_core.today_et(), calendar_core.today_et() + datetime.timedelta(days=7), api_key=fk)
            f_ok = st_f["status"] == "ok"
            checks.append({"name": "online_finnhub_earnings", "ok": f_ok, "status": st_f["status"]})
            if not f_ok:
                ok = False
        else:
            checks.append({"name": "online_finnhub_earnings", "ok": True, "status": "unconfigured"})

        mk = os.environ.get("MASSIVE_API_KEY", "").strip()
        if mk:
            _, st_m = sources.fetch_massive_dividends(["SPY"], calendar_core.today_et(), calendar_core.today_et() + datetime.timedelta(days=30), api_key=mk)
            m_ok = st_m["status"] == "ok"
            checks.append({"name": "online_massive_dividends", "ok": m_ok, "status": st_m["status"]})
            if not m_ok:
                ok = False
        else:
            checks.append({"name": "online_massive_dividends", "ok": True, "status": "unconfigured"})

    res = {"ok": ok, "summary_zh": "自检全部通过，可以使用" if ok else "自检存在异常项", "checks": checks}
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print("自检结果: {}".format(res["summary_zh"]))
        for item in checks:
            extra = " ({})".format(item["status"]) if "status" in item else ""
            print("- {}: {}{}".format(item["name"], "OK" if item["ok"] else "FAIL", extra))
    return EXIT_OK if ok else EXIT_DATA_ERR


def build_parser() -> JsonFriendlyArgumentParser:
    p = JsonFriendlyArgumentParser(
        prog="event_calendar.py",
        description="美股持仓与宏观事件日历防撞车工具（FOMC + Nasdaq 宏观双校准 + Finnhub 财报 + Massive 除息）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("upcoming", help="汇总未来 N 天持仓财报、除息与美国高影响宏观事件并做防撞车预警")
    p_up.add_argument("--tickers", help="逗号分隔美股代码，如 TSM,NVDA,MSFT")
    p_up.add_argument("--days", type=int, default=14, help="向前查看天数（1-90，默认 14 天）")
    p_up.add_argument("--from", dest="from_date", help="起始美东日期 YYYY-MM-DD（默认美东今日）")
    p_up.add_argument("--include-medium", action="store_true", help="同时包含中级宏观事件（初请失业金、ISM PMI、官员讲话等）")
    p_up.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_up.set_defaults(func=cmd_upcoming)

    p_cw = sub.add_parser("check-window", help="排查单只标的在期权存续期内（至到期日）的全部财报、除息与 FOMC/宏观地雷")
    p_cw.add_argument("ticker", help="单个美股代码，如 TSM")
    p_cw.add_argument("--expiry", required=True, help="期权到期日 YYYY-MM-DD")
    p_cw.add_argument("--from", dest="from_date", help="起始美东日期 YYYY-MM-DD（默认美东今日）")
    p_cw.add_argument("--max-days", type=int, default=120, help="最长扫描天数（1-365，默认 120 天）")
    p_cw.add_argument("--include-medium", action="store_true", help="包含中级宏观事件")
    p_cw.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_cw.set_defaults(func=cmd_check_window)

    p_mc = sub.add_parser("macro", help="仅查看未来 N 天美国重要宏观事件（免 API 钥匙）")
    p_mc.add_argument("--days", type=int, default=14, help="向前查看天数（1-90，默认 14 天）")
    p_mc.add_argument("--from", dest="from_date", help="起始美东日期 YYYY-MM-DD（默认美东今日）")
    p_mc.add_argument("--include-medium", action="store_true", help="包含中级宏观事件")
    p_mc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_mc.set_defaults(func=cmd_macro)

    p_ck = sub.add_parser("selfcheck", help="运行离线解析/校准自检（加 --online 顺带检查联网源）")
    p_ck.add_argument("--online", action="store_true", help="联网检测数据源")
    p_ck.add_argument("--json", action="store_true", help="输出结构化 JSON")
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
    except Exception as exc:
        return _emit_error(want_json, "运行发生未预期异常: {}".format(type(exc).__name__), EXIT_DATA_ERR)


if __name__ == "__main__":
    sys.exit(main())
