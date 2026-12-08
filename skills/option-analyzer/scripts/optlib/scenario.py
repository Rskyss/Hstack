"""期权情景精算、时间错配校正、风控体检与中文报告渲染。"""

import datetime
from typing import Any, Dict, List, Optional, Tuple

from . import bs

DEFAULT_RISK_FREE_RATE = 0.042
DEFAULT_TARGET_GAIN = 0.80


def _us_dst_bounds(year: int) -> Tuple[datetime.date, datetime.date]:
    """美国夏令时起止日：3月第二个周日开始，11月第一个周日结束（无 tzdata 容器兜底）。"""
    mar1 = datetime.date(year, 3, 1)
    first_sun_mar = mar1 + datetime.timedelta(days=(6 - mar1.weekday()) % 7)
    dst_start = first_sun_mar + datetime.timedelta(days=7)

    nov1 = datetime.date(year, 11, 1)
    dst_end = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
    return dst_start, dst_end


def today_et(now_utc: Optional[datetime.datetime] = None) -> datetime.date:
    """获取当前美东自然日（内置美国法定夏令时规则，不依赖系统 tzdata）。"""
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=datetime.timezone.utc)
    else:
        now_utc = now_utc.astimezone(datetime.timezone.utc)

    year = now_utc.year
    dst_start, dst_end = _us_dst_bounds(year)
    start_utc = datetime.datetime(dst_start.year, dst_start.month, dst_start.day, 7, 0, tzinfo=datetime.timezone.utc)
    end_utc = datetime.datetime(dst_end.year, dst_end.month, dst_end.day, 6, 0, tzinfo=datetime.timezone.utc)
    offset_hours = -4 if start_utc <= now_utc < end_utc else -5
    return (now_utc + datetime.timedelta(hours=offset_hours)).date()


def parse_expiry_and_dte(expiry_str: str, as_of_date: Optional[datetime.date] = None) -> Tuple[str, int]:
    """严格解析 YYYY-MM-DD 到期日并返回 (规范日期串, 剩余天数)，已过期则抛出 ValueError。"""
    s = (expiry_str or "").strip()
    try:
        exp = datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError("到期日格式必须为 YYYY-MM-DD，收到: {!r}".format(expiry_str)) from exc
    if exp.isoformat() != s:
        raise ValueError("到期日格式必须为 YYYY-MM-DD，收到: {!r}".format(expiry_str))
    ref = as_of_date or today_et()
    dte = (exp - ref).days
    if dte < 0:
        raise ValueError("到期日 {} 早于当前美东日期 {}（已过期 {} 天）".format(s, ref.isoformat(), -dte))
    return s, dte


def is_regular_market_open(market_status: Optional[str]) -> bool:
    s = (market_status or "").strip().lower()
    return s in ("open", "market open", "regular", "regular market")


def evaluate_risk_flags(
    dte: int,
    bid: Optional[float] = None,
    ask: Optional[float] = None,
    mid: Optional[float] = None,
    quote_status: Optional[str] = None,
    volume: Optional[int] = None,
    open_interest: Optional[int] = None,
    mismatch_mode: Optional[str] = None,
    iv_source: str = "implied",
    option_type: str = "call",
    model_delta: Optional[float] = None,
    rate: float = DEFAULT_RISK_FREE_RATE,
    entry_below_intrinsic: bool = False,
    weekend_gap_days: int = 0,
) -> List[Dict[str, str]]:
    """生成标准化风险体检标签（供 AI 助手与投资者一眼扫雷）。"""
    flags = []
    if dte == 0:
        flags.append({"level": "high", "code": "ZERO_DTE", "message": "今日到期（0DTE），无时间价值缓冲，临尾盘波动极剧烈"})
    elif dte <= 14:
        flags.append({"level": "high", "code": "VERY_SHORT_DTE", "message": "距到期仅 {} 天，时间价值极速衰减，容错极低".format(dte)})
    elif dte <= 30:
        flags.append({"level": "warn", "code": "SHORT_DTE", "message": "距到期 {} 天（不足 30 天），Theta 时间损耗进入加速区".format(dte)})

    if quote_status == "crossed":
        flags.append(
            {
                "level": "high",
                "code": "CROSSED_QUOTE",
                "message": "盘口买卖倒挂（Bid {} > Ask {}），中价不可信，已跳过中价改用成交价或需人工核对".format(bid, ask),
            }
        )
    elif quote_status == "one_sided":
        flags.append(
            {
                "level": "warn",
                "code": "ONE_SIDED_QUOTE",
                "message": "盘口单边缺价（Bid {} / Ask {}），流动性薄，绝不可用单边挂单算中价，务必慎用限价单".format(bid, ask),
            }
        )
    elif quote_status == "two_sided" and bid is not None and ask is not None and mid and mid > 0:
        spread_pct = (ask - bid) / mid
        if spread_pct >= 0.08:
            flags.append(
                {
                    "level": "warn",
                    "code": "WIDE_SPREAD",
                    "message": "买卖价差高达 {:.1%}（Bid {:.2f} / Ask {:.2f}），市价单磨损大，务必用限价单".format(
                        spread_pct, bid, ask
                    ),
                }
            )
    elif quote_status is not None:
        flags.append({"level": "warn", "code": "NO_BID_ASK", "message": "缺少双边实时买卖报价（Bid/Ask），当前参考价基于成交价或手动输入"})

    if volume is not None and volume < 50:
        flags.append({"level": "info", "code": "LOW_VOLUME", "message": "当日成交量偏低（{} 张），注意成交滑点".format(volume)})
    if open_interest is not None and open_interest < 200:
        flags.append({"level": "info", "code": "LOW_OI", "message": "持仓量偏低（{} 张），流动性一般".format(open_interest)})

    if mismatch_mode == "pre_post":
        flags.append(
            {
                "level": "info",
                "code": "PRE_POST_REPRICED",
                "message": "当前处于盘前/盘后/夜盘，期权盘口为最近收盘价，已用收盘锚定价反推基线 IV 后按实时正股价重定价估算开盘权利金",
            }
        )
    elif mismatch_mode == "intraday_delay":
        flags.append(
            {
                "level": "info",
                "code": "INTRADAY_DELAY_REPRICED",
                "message": "盘中免费期权链相对实时正股存在延迟偏离，已用期权链同口径锚定价反推基线 IV 后按最新正股价重定价校正",
            }
        )

    if iv_source == "manual":
        flags.append({"level": "info", "code": "MANUAL_IV", "message": "当前 IV 为手动假设值，非市场报价反推"})

    if entry_below_intrinsic:
        flags.append({"level": "warn", "code": "BELOW_INTRINSIC", "message": "基准权利金低于静态内在价值（贴水），请核对输入价或盘口是否过期"})

    if option_type == "put" and model_delta is not None and model_delta < -0.80 and rate > 0.02 and dte > 0:
        flags.append(
            {
                "level": "info",
                "code": "AMERICAN_EARLY_EXERCISE_BIAS",
                "message": "深度实值美式 Put 存在提前行权溢价，欧式 BSM 模型反推的 IV 可能略高于真实波动率",
            }
        )

    if weekend_gap_days >= 1 and dte > 0:
        flags.append(
            {
                "level": "info",
                "code": "NON_TRADING_DAY_DTE",
                "message": "当前日期晚于期权链报价基准日 {} 天（如周末/节假日查看收盘盘口），对超短期合约反推 IV 可能轻微偏高".format(
                    weekend_gap_days
                ),
            }
        )
    return flags


def compare_greeks(
    model_greeks: Dict[str, float], nasdaq_greeks: Optional[Dict[str, Optional[float]]]
) -> Optional[Dict[str, Any]]:
    if not nasdaq_greeks:
        return None
    diffs = {}
    for key in ("delta", "gamma", "theta_per_day", "vega_per_1pct"):
        n_val = nasdaq_greeks.get(key)
        m_val = model_greeks.get(key)
        if n_val is not None and m_val is not None:
            diffs[key] = {
                "nasdaq_reported": round(n_val, 5),
                "bsm_model": round(m_val, 5),
                "diff": round(m_val - n_val, 5),
            }
    if not diffs:
        return None
    delta_gap = abs(diffs["delta"]["diff"]) if "delta" in diffs else 0.0
    return {
        "fields": diffs,
        "delta_within_tolerance": delta_gap <= 0.05,
        "note": (
            "模型希腊字母与 Nasdaq 官方口径高度一致（Delta 偏差 {:.3f}）".format(delta_gap)
            if delta_gap <= 0.05
            else "模型 Delta 与 Nasdaq 官方偏差 {:.3f}（可能因美式提前行权、分红预期或取价时点微小差异）".format(delta_gap)
        ),
    }


def _clamped_iv_for_shift(base_iv: float, shift: float, floor: float = 0.03) -> Tuple[float, bool]:
    """计算绝对百分点移位后的目标 IV：shift==0 严格不变，负向移位不反向抬高 IV。"""
    if shift == 0.0:
        return base_iv, False
    raw = base_iv + shift
    eff_floor = min(base_iv, floor)
    if raw < eff_floor:
        return eff_floor, True
    return raw, False


def build_scenario_report(
    ticker: str,
    option_type: str,
    strike: float,
    dte: int,
    eval_spot: float,
    entry_premium: float,
    iv: float,
    rate: float = DEFAULT_RISK_FREE_RATE,
    div_yield: float = 0.0,
    target_gain: float = DEFAULT_TARGET_GAIN,
    budget_usd: Optional[float] = None,
    expiry: Optional[str] = None,
    event_days: Optional[int] = None,
    spot_pct_moves: Optional[List[float]] = None,
    iv_shifts: Optional[List[float]] = None,
    market_meta: Optional[Dict[str, Any]] = None,
    risk_flags: Optional[List[Dict[str, str]]] = None,
) -> Dict[str, Any]:
    """构建完整的期权情景精算结果（机器可读字典）。"""
    opt = bs.normalize_option_type(option_type)
    years_now = dte / 365.0
    model_now = bs.bsm_greeks(opt, eval_spot, strike, years_now, rate, iv, div_yield)

    if opt == "call":
        breakeven = strike + entry_premium
        breakeven_pct = (breakeven - eval_spot) / eval_spot
    else:
        raw_be = strike - entry_premium
        if raw_be > 0:
            breakeven = raw_be
            breakeven_pct = (breakeven - eval_spot) / eval_spot
        else:
            breakeven = None
            breakeven_pct = None

    target_premium = round(entry_premium * (1.0 + target_gain), 4)

    # 止盈表压降 IV 严格 <= base_iv
    crush_iv, crush_clamped = _clamped_iv_for_shift(iv, -0.10, floor=0.05)

    horizon_candidates = [0, 15, 30, 45]
    horizons = [h for h in horizon_candidates if h < dte]
    if dte not in horizons:
        horizons.append(dte)

    target_table = []
    for days_passed in horizons:
        rem_days = max(0, dte - days_passed)
        rem_years = rem_days / 365.0
        spot_same_iv = bs.solve_spot_for_price(
            opt, target_premium, strike, rem_years, rate, iv, div_yield, ref_spot=eval_spot
        )
        spot_iv_down = bs.solve_spot_for_price(
            opt, target_premium, strike, rem_years, rate, crush_iv, div_yield, ref_spot=eval_spot
        )
        target_table.append(
            {
                "days_passed": days_passed,
                "remaining_dte": rem_days,
                "label": "到期日" if rem_days == 0 else ("今日" if days_passed == 0 else "{}天后".format(days_passed)),
                "spot_same_iv": round(spot_same_iv, 2) if spot_same_iv is not None else None,
                "move_same_iv_pct": round((spot_same_iv - eval_spot) / eval_spot, 4) if spot_same_iv is not None else None,
                "spot_iv_crushed": round(spot_iv_down, 2) if spot_iv_down is not None else None,
                "move_iv_crushed_pct": round((spot_iv_down - eval_spot) / eval_spot, 4)
                if spot_iv_down is not None
                else None,
            }
        )

    # 情景档位按 Call / Put 镜像对称
    if spot_pct_moves is not None:
        moves = spot_pct_moves
    elif opt == "call":
        moves = [-0.10, -0.05, 0.0, 0.05, 0.10, 0.15, 0.20]
    else:
        moves = [-0.20, -0.15, -0.10, -0.05, 0.0, 0.05, 0.10]

    time_matrix = []
    for mv in moves:
        s = round(eval_spot * (1.0 + mv), 2)
        cells = []
        for days_passed in horizons:
            rem_days = max(0, dte - days_passed)
            p = bs.bsm_price(opt, s, strike, rem_days / 365.0, rate, iv, div_yield)
            ret = (p - entry_premium) / entry_premium if entry_premium > 0 else 0.0
            cells.append(
                {
                    "days_passed": days_passed,
                    "remaining_dte": rem_days,
                    "price": round(p, 2),
                    "return_pct": round(ret, 4),
                }
            )
        time_matrix.append({"spot_move_pct": mv, "spot": s, "cells": cells})

    ev_days = event_days if event_days is not None else (0 if dte == 0 else min(3, max(0, dte - 1)))
    rem_after_event = max(0, dte - ev_days)
    shifts = iv_shifts if iv_shifts is not None else [-0.15, -0.10, -0.05, 0.0, 0.05]

    iv_columns = []
    for sh in shifts:
        new_iv, clamped = _clamped_iv_for_shift(iv, sh, floor=0.03)
        if sh == 0.0:
            col_label = "{:.0%}(不变)".format(new_iv)
        elif clamped:
            col_label = "{:.0%}(下限)".format(new_iv)
        else:
            col_label = "{:.0%}({:+.0f}pt)".format(new_iv, sh * 100.0)
        iv_columns.append(
            {
                "iv_shift": sh,
                "iv": round(new_iv, 4),
                "clamped": clamped,
                "label": col_label,
            }
        )

    iv_matrix = []
    for mv in moves:
        s = round(eval_spot * (1.0 + mv), 2)
        cells = []
        for col in iv_columns:
            p = bs.bsm_price(opt, s, strike, rem_after_event / 365.0, rate, col["iv"], div_yield)
            ret = (p - entry_premium) / entry_premium if entry_premium > 0 else 0.0
            cells.append(
                {
                    "iv_shift": col["iv_shift"],
                    "iv": col["iv"],
                    "clamped": col["clamped"],
                    "price": round(p, 2),
                    "return_pct": round(ret, 4),
                }
            )
        iv_matrix.append({"spot_move_pct": mv, "spot": s, "cells": cells})

    sizing = None
    if budget_usd is not None and budget_usd > 0 and entry_premium > 0:
        contract_cost = entry_premium * 100.0
        contracts = int(budget_usd // contract_cost)
        actual_cost = round(contracts * contract_cost, 2)
        sizing = {
            "budget_usd": round(budget_usd, 2),
            "cost_per_contract_usd": round(contract_cost, 2),
            "max_contracts": contracts,
            "actual_cost_usd": actual_cost,
            "max_loss_if_zero_usd": actual_cost,
            "target_profit_usd": round(actual_cost * target_gain, 2),
        }

    intr_now = bs.intrinsic_value(opt, eval_spot, strike)
    time_val_now = entry_premium - intr_now

    return {
        "contract": {
            "ticker": ticker.upper(),
            "option_type": opt,
            "strike": strike,
            "expiry": expiry,
            "dte": dte,
        },
        "inputs": {
            "eval_spot": round(eval_spot, 4),
            "entry_premium": round(entry_premium, 4),
            "iv": round(iv, 4),
            "crush_test_iv": round(crush_iv, 4),
            "crush_test_clamped": crush_clamped,
            "rate": rate,
            "div_yield": div_yield,
            "target_gain_pct": target_gain,
            "event_test_days_passed": ev_days,
            "event_test_remaining_dte": rem_after_event,
        },
        "anchors": {
            "breakeven_spot": round(breakeven, 2) if breakeven is not None else None,
            "breakeven_move_pct": round(breakeven_pct, 4) if breakeven_pct is not None else None,
            "target_premium": round(target_premium, 2),
            "intrinsic_now": round(intr_now, 2),
            "time_value_now": round(time_val_now, 2),
        },
        "model_greeks_at_eval_spot": {k: round(v, 5) for k, v in model_now.items()},
        "target_spot_table": target_table,
        "time_matrix_horizons": [
            {"days_passed": h, "label": "到期日" if h == dte else ("今日" if h == 0 else "{}天后".format(h))}
            for h in horizons
        ],
        "time_matrix": time_matrix,
        "iv_matrix_columns": iv_columns,
        "iv_matrix": iv_matrix,
        "sizing": sizing,
        "market_meta": market_meta or {},
        "risk_flags": risk_flags or [],
        "disclaimer": "仅为期权数据核对与 Black-Scholes 理论情景测算，不构成买卖建议。",
    }


def format_scenario_zh(report: Dict[str, Any]) -> str:
    """将情景精算结果渲染为清晰、分清实查与估算的中文摘要。"""
    c = report["contract"]
    inp = report["inputs"]
    anc = report["anchors"]
    mg = report["model_greeks_at_eval_spot"]
    meta = report.get("market_meta") or {}

    lines = []
    side_zh = "看涨 Call" if c["option_type"] == "call" else "看跌 Put"
    lines.append(
        "=== {} {} {:.2f} {}（剩余 {} 天）情景精算 ===".format(
            c["ticker"], c.get("expiry") or "自定义到期", c["strike"], side_zh, c["dte"]
        )
    )
    lines.append("")

    lines.append("【一、数据口径（严格区分实查与模型推算）】")
    if meta:
        if meta.get("regular_close") is not None:
            lines.append(
                "- [实查·正股收盘] ${:.2f}（{}）".format(
                    meta["regular_close"], meta.get("regular_close_timestamp") or "最近收盘"
                )
            )
        if meta.get("live_spot") is not None and meta.get("live_spot") != meta.get("regular_close"):
            lines.append(
                "- [实查·正股实时/盘前夜盘] ${:.2f}（{}，市场状态: {}）".format(
                    meta["live_spot"],
                    meta.get("live_timestamp") or "未知时间",
                    meta.get("market_status") or "未知",
                )
            )
        if meta.get("option_mid") is not None or meta.get("option_last") is not None or meta.get("option_bid") is not None:
            bid_s = "{:.2f}".format(meta["option_bid"]) if meta.get("option_bid") is not None else "--"
            ask_s = "{:.2f}".format(meta["option_ask"]) if meta.get("option_ask") is not None else "--"
            mid_s = "{:.2f}".format(meta["option_mid"]) if meta.get("option_mid") is not None else "--"
            last_s = "{:.2f}".format(meta["option_last"]) if meta.get("option_last") is not None else "--"
            lines.append(
                "- [实查·期权盘口] Bid {} / Ask {} / 中价 {} / 末笔 {}（成交量 {} / 持仓量 {}，锚定正股 ${}）".format(
                    bid_s,
                    ask_s,
                    mid_s,
                    last_s,
                    meta.get("volume") if meta.get("volume") is not None else "--",
                    meta.get("open_interest") if meta.get("open_interest") is not None else "--",
                    "{:.2f}".format(meta["chain_spot"]) if meta.get("chain_spot") is not None else "--",
                )
            )
        rep_info = meta.get("repricing")
        if isinstance(rep_info, dict) and rep_info.get("price") is not None:
            lines.append(
                "- [模型估算·同口径重定价权利金] ${:.2f}（基于 {} IV {:.1%} 代入正股 ${:.2f}）".format(
                    rep_info["price"], rep_info.get("iv_label") or "基线", rep_info["iv"], rep_info["spot"]
                )
            )
        if meta.get("greeks_check") and meta["greeks_check"].get("note"):
            lines.append("- [校验·希腊字母核对] {}".format(meta["greeks_check"]["note"]))

    lines.append(
        "- [本次测算基准] 正股 ${:.2f} ｜ 买入权利金 ${:.2f}（{}）｜ IV {:.1%}（{}）｜ 利率 {:.2%}".format(
            inp["eval_spot"],
            inp["entry_premium"],
            meta.get("entry_label") or "测算基准",
            inp["iv"],
            meta.get("iv_label") or "模型反推",
            inp["rate"],
        )
    )
    lines.append(
        "- [模型希腊字母] Delta {:.3f} ｜ Gamma {:.4f} ｜ Theta {:.3f}/天 ｜ Vega {:.3f}/1%IV".format(
            mg["delta"], mg["gamma"], mg["theta_per_day"], mg["vega_per_1pct"]
        )
    )
    lines.append("")

    gain_label = "{:+.0%}".format(inp["target_gain_pct"])
    lines.append("【二、保本线与 {} 止盈所需正股价（模型测算）】".format(gain_label))
    if anc["breakeven_spot"] is not None:
        be_str = "${:.2f}（相对当前正股 {:+.1%}）".format(anc["breakeven_spot"], anc["breakeven_move_pct"])
    else:
        be_str = "到期不可回本（权利金已超过行权价）"
    lines.append(
        "- 到期保本正股价: {}；当前内在价值 ${:.2f}，时间价值 ${:.2f}".format(
            be_str, anc["intrinsic_now"], anc["time_value_now"]
        )
    )
    lines.append("- {} 止盈目标权利金: ${:.2f}".format(gain_label, anc["target_premium"]))
    crush_hdr = "若IV降至{:.1%}{}".format(
        inp["crush_test_iv"], "(下限)" if inp.get("crush_test_clamped") else ""
    )
    lines.append("  持有时点 | 剩余天数 | IV不变({:.1%})需正股价 | {:s}需正股价".format(inp["iv"], crush_hdr))
    for row in report["target_spot_table"]:
        s1 = (
            "${:.2f} ({:+.1%})".format(row["spot_same_iv"], row["move_same_iv_pct"])
            if row["spot_same_iv"] is not None
            else "不可达"
        )
        s2 = (
            "${:.2f} ({:+.1%})".format(row["spot_iv_crushed"], row["move_iv_crushed_pct"])
            if row["spot_iv_crushed"] is not None
            else "不可达"
        )
        lines.append("  {:6s} | {:>4d}天 | {:>22s} | {:>22s}".format(row["label"], row["remaining_dte"], s1, s2))
    lines.append("")

    hdr_h = " | ".join("{:>15s}".format(h["label"]) for h in report["time_matrix_horizons"])
    lines.append("【三、情景矩阵 A：正股变动 × 持有时间（假设 IV 不变 = {:.1%}，理论价/收益率）】".format(inp["iv"]))
    lines.append("  正股价(变动)       | " + hdr_h)
    for row in report["time_matrix"]:
        cells_s = " | ".join(
            "{:>6.2f}({:>+6.0%})".format(cell["price"], cell["return_pct"]) for cell in row["cells"]
        )
        lines.append("  ${:>8.2f}({:>+5.0%}) | {}".format(row["spot"], row["spot_move_pct"], cells_s))
    lines.append("")

    hdr_iv = " | ".join("{:>15s}".format(col["label"]) for col in report["iv_matrix_columns"])
    ev_note = "（到期日无时间价值，IV 变动不影响理论价）" if inp["event_test_remaining_dte"] == 0 else ""
    lines.append(
        "【四、情景矩阵 B：事件落地 IV 压降压力测试（{}天后，剩余 {} 天）{}】".format(
            inp["event_test_days_passed"], inp["event_test_remaining_dte"], ev_note
        )
    )
    lines.append("  正股价(变动)       | " + hdr_iv)
    for row in report["iv_matrix"]:
        cells_s = " | ".join(
            "{:>6.2f}({:>+6.0%})".format(cell["price"], cell["return_pct"]) for cell in row["cells"]
        )
        lines.append("  ${:>8.2f}({:>+5.0%}) | {}".format(row["spot"], row["spot_move_pct"], cells_s))

    if report.get("sizing"):
        sz = report["sizing"]
        lines.append("")
        lines.append(
            "【五、仓位与最大亏损测算（预算 ${:,.0f}）】单张成本 ${:,.0f} → 可买 {} 张，实投/归零最大亏损 ${:,.0f}，达标预期浮盈 +${:,.0f}".format(
                sz["budget_usd"],
                sz["cost_per_contract_usd"],
                sz["max_contracts"],
                sz["max_loss_if_zero_usd"],
                sz["target_profit_usd"],
            )
        )

    if report.get("risk_flags"):
        lines.append("")
        lines.append("【风险体检提示】")
        for f in report["risk_flags"]:
            lines.append("- [{}] {}".format(f["level"].upper(), f["message"]))

    lines.append("")
    lines.append(report["disclaimer"])
    return "\n".join(lines)
