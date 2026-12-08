"""全市场扫描：对标普 500 跑形态、标注和情绪指标，识别休市与普跌日，按两档排序并自动留底。

支持补扫被跳过的日子（例如备用来源某天数据还没开放、次日一口气补了两天时，不会漏掉前一天）。
"""

import bisect
import json
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import data, engine, enrich, ledger, net

Bars = List[Dict[str, Any]]


def _state_path(home: Path) -> Path:
    return home / "scan-state.json"


def load_scan_state(home: Path) -> Dict[str, Any]:
    path = _state_path(home)
    if not path.is_file():
        return {"last_scanned_date": None}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"last_scanned_date": None}
    if not isinstance(raw, dict):
        return {"last_scanned_date": None}
    return {"last_scanned_date": raw.get("last_scanned_date")}


def save_scan_state(home: Path, state: Dict[str, Any]) -> None:
    data._write_json_atomic(_state_path(home), {"last_scanned_date": state.get("last_scanned_date")})


def _slice_up_to(bars: Optional[Bars], target_date: str) -> Bars:
    """按日期升序截断到 <= target_date，避免扫描历史/补扫日时偷看未来数据。"""
    if not bars:
        return []
    if bars[-1]["date"] <= target_date:
        return bars
    dates = [b["date"] for b in bars]
    pos = bisect.bisect_right(dates, target_date)
    return bars[:pos]


def _resolve_market_dates(member_bars: Dict[str, Bars], total_members: int) -> Tuple[Optional[str], List[str]]:
    """按标普全名单统计真实交易日历，直接复用 data.resolve_majority_market_dates 保持全局同构。"""
    return data.resolve_majority_market_dates(member_bars, total_members)


def _coverage_error(day_res: Dict[str, Any], total_members: int, rules: Dict[str, Any]) -> Optional[str]:
    """检查当日有效评估覆盖率：太少或缺失/不足历史超过上限时拒绝出残缺结果。"""
    evaluated = day_res["evaluated"]
    unavailable = day_res["skipped_stale"] + day_res["skipped_short_history"]
    max_fail = rules["data"]["max_failures"]
    if evaluated == 0 or evaluated * 2 <= total_members or unavailable > max_fail:
        return (
            "{} 可用成分股不足（名单 {} 只，可评估 {} 只，滞后/缺失 {} 只，历史不足 {} 天 {} 只；"
            "请先运行 update 补齐行情后再扫描）。"
        ).format(
            day_res["data_date"], total_members, evaluated,
            day_res["skipped_stale"], rules["min_history_days"], day_res["skipped_short_history"],
        )
    return None


def _pct_text(val: Optional[float]) -> str:
    if val is None:
        return "查不到"
    return "{:+.1f}%".format(val)


def _build_market_info(target_date: str, bench_cut: Bars, vix_cut: Bars,
                       n_candidates: int, rules: Dict[str, Any]) -> Dict[str, Any]:
    bench_sym = rules["benchmark"]["symbol"]
    bench_name = rules["benchmark"]["name_zh"]
    has_bench = bool(bench_cut and bench_cut[-1]["date"] == target_date)
    if has_bench:
        closes = [b["close"] for b in bench_cut]
        b_close = closes[-1]
        b_1d = engine.pct_change(closes, 1)
        b_3d = engine.pct_change(closes, 3)
        b_10d = engine.pct_change(closes, engine.V2_WINDOW_DAYS)
    else:
        b_close = b_1d = b_3d = b_10d = None

    has_vix = bool(vix_cut and vix_cut[-1]["date"] == target_date)
    vix_val = vix_cut[-1]["close"] if has_vix else None
    vix_key = engine.vix_label(vix_val, rules)
    vix_zh = rules["vix"]["labels_zh"][vix_key]

    ms = rules["market_selloff"]
    selloff = engine.is_selloff_day(b_1d, n_candidates, rules)
    reasons: List[str] = []
    if b_1d is not None and b_1d <= ms["benchmark_drop_1d_pct"]:
        reasons.append("大盘（{}）当天跌 {:.1f}%（达到 {:g}% 门槛）".format(
            bench_sym, abs(b_1d), abs(ms["benchmark_drop_1d_pct"])))
    if n_candidates >= ms["min_candidates"]:
        reasons.append("候选达到 {} 只（达到 {} 只门槛）".format(n_candidates, ms["min_candidates"]))

    return {
        "benchmark_symbol": bench_sym,
        "benchmark_name_zh": bench_name,
        "benchmark_close": b_close,
        "benchmark_change_1d_pct": b_1d,
        "benchmark_change_3d_pct": b_3d,
        "benchmark_change_10d_pct": b_10d,
        "vix": vix_val,
        "vix_label": vix_key,
        "vix_label_zh": vix_zh,
        "is_selloff_day": selloff,
        "selloff_reasons_zh": reasons,
    }


def _build_day_summary(day_res: Dict[str, Any], rules: Dict[str, Any]) -> str:
    d = day_res["data_date"]
    mkt = day_res["market"]
    cands = day_res["candidates"]
    focus = day_res["focus_candidates"]
    ref = day_res["reference_candidates"]
    deep = day_res["deep_check_tickers"]
    vix_part = "恐慌指数 {:.1f}（{}）".format(mkt["vix"], mkt["vix_label_zh"]) if mkt["vix"] is not None else "恐慌指数查不到"
    mkt_part = "大盘（{}）{}，{}".format(
        mkt["benchmark_symbol"], _pct_text(mkt["benchmark_change_1d_pct"]), vix_part)

    parts: List[str] = []
    if day_res["is_selloff_day"]:
        parts.append("今天普跌（{}）。".format("；".join(mkt["selloff_reasons_zh"])))
    if not cands:
        parts.append("按 {} 收盘数据，标普 500 共评估 {} 只，今天没有命中候选。{}。".format(
            d, day_res["evaluated"], mkt_part))
    else:
        focus_name = rules["triage"]["tiers"]["focus"]["name_zh"]
        ref_name = rules["triage"]["tiers"]["reference"]["name_zh"]
        parts.append("按 {} 收盘数据，共发现 {} 只候选（{} {} 只，{} {} 只）。{}。".format(
            d, len(cands), focus_name, len(focus), ref_name, len(ref), mkt_part))
        if deep:
            parts.append("建议逐只排雷细查 {} 只：{}。".format(len(deep), "、".join(deep)))
        elif not focus:
            parts.append("{}没有候选，今日无需默认细查（{}可按需查看）。".format(focus_name, ref_name))
        else:
            parts.append("当前细查上限为 {}，今日不安排默认细查（{}有 {} 只可按需查看）。".format(
                rules["triage"]["max_deep_checks"], focus_name, len(focus)))
        suspects = [c["ticker"] for c in cands if c.get("needs_verification")]
        if suspects:
            parts.append("注意：{} 跌幅接近常见拆股比例，已标\"待核实\"，请先核实是否刚发生拆股。".format("、".join(suspects)))
    return "".join(parts)


def _scan_one_date(target_date: str, members: List[Dict[str, str]],
                   member_bars: Dict[str, Bars], bench_bars: Bars,
                   sector_bars_map: Dict[str, Bars], vix_bars: Bars,
                   trading_dates: List[str], existing_ledger_rows: List[Dict[str, Any]],
                   rules: Dict[str, Any]) -> Dict[str, Any]:
    bench_cut = _slice_up_to(bench_bars, target_date)
    vix_cut = _slice_up_to(vix_bars, target_date)
    sec_cuts = {name: _slice_up_to(bars, target_date) for name, bars in sector_bars_map.items()}
    sector_cfg = rules["sector_etfs"]
    min_hist = rules["min_history_days"]

    raw_candidates: List[Dict[str, Any]] = []
    evaluated = 0
    skipped_stale: List[str] = []
    skipped_short: List[str] = []

    for m in members:
        ticker = m["ticker"]
        bars = _slice_up_to(member_bars.get(ticker), target_date)
        if not bars or bars[-1]["date"] != target_date:
            skipped_stale.append(ticker)
            continue
        if len(bars) < min_hist:
            skipped_short.append(ticker)
            continue
        evaluated += 1
        sector = m.get("sector", "")
        sec_info = sector_cfg.get(sector) or {}
        sec_cut = sec_cuts.get(sector) or None
        cand = engine.evaluate(ticker, bars, rules, benchmark_bars=bench_cut or None, sector_bars=sec_cut)
        if cand is None:
            continue
        cand["name"] = m.get("name", "")
        cand["sector"] = sector
        cand["sector_zh"] = sec_info.get("name_zh")
        cand["sector_etf"] = sec_info.get("etf")
        cand["sector_change_1d_pct"] = engine.window_change_on_date(sec_cut, target_date, 1)
        cand["consecutive_days"] = ledger.consecutive_hit_days(
            ticker, target_date, trading_dates, existing_ledger_rows)
        raw_candidates.append(cand)

    ranked = engine.rank_candidates(raw_candidates, rules)
    focus = [c for c in ranked if c["tier"] == "focus"]
    reference = [c for c in ranked if c["tier"] == "reference"]
    deep_tickers = [c["ticker"] for c in ranked if c["deep_check"]]
    market = _build_market_info(target_date, bench_cut, vix_cut, len(ranked), rules)

    day_res: Dict[str, Any] = {
        "ok": True,
        "market_closed": False,
        "data_date": target_date,
        "universe_total": len(members),
        "evaluated": evaluated,
        "skipped_stale": len(skipped_stale),
        "skipped_stale_tickers": skipped_stale[:50],
        "skipped_short_history": len(skipped_short),
        "market": market,
        "is_selloff_day": market["is_selloff_day"],
        "candidates": ranked,
        "focus_candidates": focus,
        "reference_candidates": reference,
        "deep_check_tickers": deep_tickers,
    }
    day_res["summary_zh"] = _build_day_summary(day_res, rules)
    return day_res


def _persist_day(home: Path, day_res: Dict[str, Any], rules: Dict[str, Any],
                 ledger_rows: List[Dict[str, Any]]) -> Tuple[str, int]:
    run_path = home / "runs" / "scan-{}.json".format(day_res["data_date"])
    saved = dict(day_res, disclaimer=rules["disclaimer_zh"])
    data._write_json_atomic(run_path, saved)
    records = [ledger.build_candidate_record(c, day_res["market"]) for c in day_res["candidates"]]
    added = ledger.append_candidates(home, records)
    if records:
        existing_keys = {(r.get("data_date"), r.get("ticker")) for r in ledger_rows}
        for rec in records:
            key = (rec["data_date"], rec["ticker"])
            if key not in existing_keys:
                ledger_rows.append(rec)
                existing_keys.add(key)
    return str(run_path), added


def _market_closed_response(data_date: Optional[str], summary_zh: str,
                            notes: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "ok": True,
        "market_closed": True,
        "data_date": data_date,
        "is_selloff_day": False,
        "candidates": [],
        "focus_candidates": [],
        "reference_candidates": [],
        "deep_check_tickers": [],
        "scanned_dates": [],
        "catchup_dates": [],
        "catchup_scans": [],
        "notes_zh": list(notes or []),
        "summary_zh": summary_zh,
    }


def _enrichment_note_zh(cands: List[Dict[str, Any]]) -> str:
    if not cands:
        return ""
    statuses = {c.get("earnings_status") for c in cands} | {c.get("analyst_status") for c in cands}
    if statuses == {"not_configured"}:
        return "财报与分析师数据未配置（需设置环境变量 FINNHUB_API_KEY）。"
    if statuses == {"skipped"}:
        return "本次按参数跳过了财报与分析师查询。"
    notes: List[str] = []
    if "rate_limited" in statuses:
        notes.append("部分财报或分析师数据因 Finnhub 限流暂时查不到")
    if "unavailable" in statuses:
        notes.append("部分财报或分析师数据暂时查不到")
    return ("注：" + "；".join(notes) + "。") if notes else ""


def _attach_enrichment(day_results: List[Dict[str, Any]], rules: Dict[str, Any],
                       enrich_enabled: bool, fetch: Any, sleep: Any,
                       env: Optional[Dict[str, str]], yf_revenue: Any) -> None:
    all_cands = [c for r in day_results for c in r["candidates"]]
    if not all_cands:
        return
    if enrich_enabled:
        enrich.enrich_candidates(
            all_cands, rules,
            fetch=net.http_get if fetch is None else fetch, sleep=sleep, env=env, yf_revenue=yf_revenue,
        )
    else:
        for c in all_cands:
            sk = enrich.skipped_enrichment()
            c["earnings"] = sk["earnings"]
            c["analyst"] = sk["analyst"]
            c["earnings_status"] = "skipped"
            c["analyst_status"] = "skipped"
    for r in day_results:
        note = _enrichment_note_zh(r["candidates"])
        if note:
            r["summary_zh"] += note


def run_scan(home: Path, rules: Dict[str, Any], target_date: Optional[str] = None,
             fetch: Optional[Callable[..., Tuple[int, bytes]]] = None,
             sleep: Optional[Callable[[float], None]] = None,
             env: Optional[Dict[str, str]] = None,
             enrich_enabled: bool = True,
             yf_revenue: Optional[enrich.YfRevenueFn] = None) -> Dict[str, Any]:
    """执行全市场扫描。不传 target_date 时自动判断休市并补扫上次扫描之后跳过的交易日。"""
    try:
        members = data.load_universe(home)["members"]
    except data.UniverseError as exc:
        return {"ok": False, "reason": exc.reason, "summary_zh": str(exc)}
    member_bars = {m["ticker"]: data.load_prices(home, m["ticker"]) for m in members}
    if not any(member_bars.values()):
        return {"ok": False, "reason": "no_prices", "summary_zh": "没有可用的行情数据，先运行 update。"}

    bench_bars = data.load_prices(home, rules["benchmark"]["symbol"])
    vix_bars = data.load_prices(home, rules["vix"]["symbol"])
    sector_bars_map = {
        name: data.load_prices(home, cfg["etf"])
        for name, cfg in rules["sector_etfs"].items()
    }
    majority_latest, trading_dates = _resolve_market_dates(member_bars, len(members))
    if not majority_latest:
        return {
            "ok": False,
            "reason": "insufficient_coverage",
            "summary_zh": "本地有行情的成分股不足名单一半（名单 {} 只，有行情 {} 只），请先运行 update 补齐行情后再扫描。".format(
                len(members), sum(1 for b in member_bars.values() if b)),
        }

    ledger_rows = ledger.load_candidates(home)

    if target_date is not None:
        # 显式按日期扫描：检查该日是否有任意成分股行情
        has_day = any(
            (cut := _slice_up_to(bars, target_date)) and cut[-1]["date"] == target_date
            for bars in member_bars.values()
        )
        if not has_day:
            return _market_closed_response(
                target_date,
                "{} 不是美股交易日，或本地行情数据里还没有这一天（当前最新到 {}）。".format(
                    target_date, majority_latest),
            )
        day_dates = list(trading_dates)
        if target_date not in day_dates:
            day_dates.append(target_date)
            day_dates.sort()
        day_res = _scan_one_date(target_date, members, member_bars, bench_bars,
                                 sector_bars_map, vix_bars, day_dates, ledger_rows, rules)
        cov_err = _coverage_error(day_res, len(members), rules)
        if cov_err:
            return {"ok": False, "reason": "insufficient_coverage", "data_date": target_date, "summary_zh": cov_err}
        _attach_enrichment([day_res], rules, enrich_enabled, fetch, sleep, env, yf_revenue)
        run_path, added = _persist_day(home, day_res, rules, ledger_rows)
        day_res.update({
            "run_path": run_path,
            "ledger_added": added,
            "ledger_added_total": added,
            "scanned_dates": [target_date],
            "catchup_dates": [],
            "catchup_scans": [],
            "notes_zh": [],
        })
        return day_res

    state = load_scan_state(home)
    last_scanned = state.get("last_scanned_date")
    if last_scanned and last_scanned >= majority_latest:
        return _market_closed_response(
            majority_latest,
            "数据仍停在 {}（美股休市，或最新一天的数据还没更新），本次无需推送。".format(majority_latest),
        )

    notes: List[str] = []
    if not last_scanned:
        pending_dates = [majority_latest]
    else:
        pending_dates = [d for d in trading_dates if last_scanned < d <= majority_latest]
        if not pending_dates or pending_dates[-1] != majority_latest:
            pending_dates.append(majority_latest)
        cap = rules["scan"]["max_catchup_days"]
        if len(pending_dates) > cap:
            skipped_n = len(pending_dates) - cap
            notes.append("距离上次扫描（{}）已隔 {} 个交易日，按上限只补扫最近 {} 天（跳过更早的 {} 天）。".format(
                last_scanned, len(pending_dates), cap, skipped_n))
            pending_dates = pending_dates[-cap:]

    # 先在内存中逐日试算并校验覆盖率：若最新一天数据覆盖不足，整轮中止、绝不落盘也不推进 scan-state
    sim_ledger = list(ledger_rows)
    sim_keys = {(r.get("data_date"), r.get("ticker")) for r in sim_ledger}
    valid_results: List[Dict[str, Any]] = []
    for d in pending_dates:
        day_res = _scan_one_date(d, members, member_bars, bench_bars,
                                 sector_bars_map, vix_bars, trading_dates, sim_ledger, rules)
        cov_err = _coverage_error(day_res, len(members), rules)
        if cov_err:
            if d == majority_latest:
                return {"ok": False, "reason": "insufficient_coverage", "data_date": d, "summary_zh": cov_err}
            notes.append("补扫跳过 {}：{}".format(d, cov_err))
            continue
        valid_results.append(day_res)
        for c in day_res["candidates"]:
            rec = ledger.build_candidate_record(c, day_res["market"])
            key = (rec["data_date"], rec["ticker"])
            if key not in sim_keys:
                sim_ledger.append(rec)
                sim_keys.add(key)

    _attach_enrichment(valid_results, rules, enrich_enabled, fetch, sleep, env, yf_revenue)
    total_added = 0
    for day_res in valid_results:
        run_path, added = _persist_day(home, day_res, rules, ledger_rows)
        day_res["run_path"] = run_path
        day_res["ledger_added"] = added
        total_added += added

    save_scan_state(home, {"last_scanned_date": majority_latest})

    latest_res = dict(valid_results[-1])
    catchups = valid_results[:-1]
    latest_res["scanned_dates"] = [r["data_date"] for r in valid_results]
    latest_res["catchup_dates"] = [r["data_date"] for r in catchups]
    latest_res["catchup_scans"] = catchups
    latest_res["ledger_added_total"] = total_added
    latest_res["notes_zh"] = notes
    if catchups:
        catchup_cands = sum(len(r["candidates"]) for r in catchups)
        extra = " 另补扫了之前跳过的 {} 个交易日（{}，共发现 {} 只候选），已写入留底。".format(
            len(catchups), "、".join(latest_res["catchup_dates"]), catchup_cands)
        latest_res["summary_zh"] += extra
    return latest_res
