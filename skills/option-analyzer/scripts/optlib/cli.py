"""期权实数拉取与情景计算器命令行接口。

退出码约定：
- 0 (EXIT_OK): 成功
- 2 (EXIT_DATA_ERR): 远端数据源不可达或查无指定合约
- 3 (EXIT_INPUT_ERR): 参数错误、数值越界或无法反推有效 IV
"""

import argparse
import datetime
import json
import math
import sys
from typing import Any, Dict, List, Optional, Tuple

from . import bs, nasdaq, scenario

EXIT_OK = 0
EXIT_DATA_ERR = 2
EXIT_INPUT_ERR = 3


class _CliParseError(Exception):
    pass


class JsonFriendlyArgumentParser(argparse.ArgumentParser):
    """将 argparse 参数错误统一转为退出码 3（不与数据错误码 2 撞车）。"""

    def error(self, message: str) -> None:
        raise _CliParseError(message)


def _emit_error(use_json: bool, message: str, exit_code: int) -> int:
    if use_json:
        print(json.dumps({"ok": False, "exit_code": exit_code, "error": message}, ensure_ascii=False))
    else:
        print("错误: {}".format(message))
    return exit_code


def _fmt_num(val: Optional[float], places: int = 2) -> str:
    if val is None:
        return "--"
    return ("{:." + str(places) + "f}").format(val)


def parse_pct_or_float(raw: str) -> float:
    s = str(raw).strip()
    if s.endswith("%"):
        val = float(s[:-1].strip()) / 100.0
    else:
        val = float(s)
    if not math.isfinite(val):
        raise ValueError("百分比/数值必须为有限实数")
    return val


def parse_iv_arg(raw: str) -> float:
    s = str(raw).strip()
    if s.endswith("%"):
        val = float(s[:-1].strip()) / 100.0
    else:
        val = float(s)
        if val > 5.0:
            val = val / 100.0
    if not math.isfinite(val) or val <= 0 or val > 5.0:
        raise ValueError("IV 须在 (0, 500%] 范围内，收到: {!r}".format(raw))
    return val


def _validate_positive(name: str, val: Optional[float], required: bool = False) -> None:
    if val is None:
        if required:
            raise ValueError("缺少必填参数 {}".format(name))
        return
    if not math.isfinite(val) or val <= 0:
        raise ValueError("{} 必须大于 0，收到: {!r}".format(name, val))


def _find_contract(
    contracts: List[Dict[str, Any]], strike: float, option_type: str, expiry: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    opt = bs.normalize_option_type(option_type)
    candidates = [
        c
        for c in contracts
        if c["option_type"] == opt
        and abs(c["strike"] - strike) < 1e-4
        and (expiry is None or c.get("expiry") == expiry)
    ]
    if candidates:
        return candidates[0]
    # 兜底：若接口整批均未带具体 expiry 字段但已按 fromdate=todate=expiry 查询
    if expiry is not None and all(c.get("expiry") is None for c in contracts):
        fallback = [
            c for c in contracts if c["option_type"] == opt and abs(c["strike"] - strike) < 1e-4
        ]
        if fallback:
            return fallback[0]
    return None


def _pick_option_price(contract: Dict[str, Any]) -> Tuple[Optional[float], str]:
    if contract.get("quote_status") == "two_sided" and contract.get("mid") is not None and contract["mid"] > 0:
        return contract["mid"], "实查双边买卖中价(Bid/Ask Mid)"
    if contract.get("last") is not None and contract["last"] > 0:
        qs = contract.get("quote_status")
        if qs == "one_sided":
            return contract["last"], "实查末笔成交价(Last，盘口单边缺价)"
        if qs == "crossed":
            return contract["last"], "实查末笔成交价(Last，盘口倒挂)"
        return contract["last"], "实查末笔成交价(Last，无有效Bid/Ask)"
    return None, "缺失"


def _compute_weekend_gap(chain_as_of: Optional[str], ref_et: datetime.date) -> int:
    if not chain_as_of:
        return 0
    try:
        as_of_dt = datetime.date.fromisoformat(chain_as_of)
        return max(0, (ref_et - as_of_dt).days)
    except ValueError:
        return 0


def _fetch_full_quote_bundle(
    ticker: str,
    expiry: str,
    strike: float,
    option_type: str,
    rate: float,
    div_yield: float,
    asset_class: Optional[str] = None,
) -> Dict[str, Any]:
    opt = bs.normalize_option_type(option_type)
    ref_et = scenario.today_et()
    expiry_norm, dte = scenario.parse_expiry_and_dte(expiry, as_of_date=ref_et)

    stock = nasdaq.fetch_stock_info(ticker, asset_class=asset_class)
    ac = stock["asset_class"]
    chain = nasdaq.fetch_option_chain(ticker, expiry=expiry_norm, asset_class=ac, money="all")
    contract = _find_contract(chain["contracts"], strike, opt, expiry=expiry_norm)
    if contract is None:
        raise nasdaq.DataFetchError(
            "未在 {} 到期日 {} 的期权链中找到行权价 {:.2f} 的 {} 合约".format(
                ticker.upper(), expiry_norm, strike, opt
            )
        )
    greeks_nasdaq = nasdaq.fetch_option_greeks(ticker, expiry_norm, strike, opt, asset_class=ac)

    years = dte / 365.0
    live_spot = stock["primary"]["price"] if stock.get("primary") else None
    live_ts = stock["primary"]["timestamp"] if stock.get("primary") else None
    reg_close = stock.get("regular_close")
    reg_close_ts = stock.get("regular_close_timestamp")
    chain_spot = chain.get("chain_spot") or reg_close or live_spot

    opt_price, opt_price_source = _pick_option_price(contract)
    base_iv = None
    iv_err = None
    model_at_chain = None
    greeks_check = None
    if opt_price is not None and chain_spot is not None and dte > 0:
        base_iv, iv_err = bs.implied_volatility(opt, opt_price, chain_spot, strike, years, rate, div_yield)
        if base_iv is not None:
            model_at_chain = bs.bsm_greeks(opt, chain_spot, strike, years, rate, base_iv, div_yield)
            greeks_check = scenario.compare_greeks(model_at_chain, greeks_nasdaq)

    # 只要实时正股与期权锚定正股偏离 >= 0.2%，无论盘前盘后还是盘中延迟均做同口径重定价
    mismatch_mode = None
    repricing = None
    if live_spot is not None and chain_spot is not None and chain_spot > 0:
        if abs(live_spot - chain_spot) / chain_spot >= 0.002:
            mismatch_mode = (
                "intraday_delay"
                if scenario.is_regular_market_open(stock.get("market_status"))
                else "pre_post"
            )
            if base_iv is not None:
                re_px = round(bs.bsm_price(opt, live_spot, strike, years, rate, base_iv, div_yield), 2)
                repricing = {
                    "price": re_px,
                    "spot": round(live_spot, 4),
                    "iv": round(base_iv, 5),
                    "iv_label": "同口径反推基线",
                }

    weekend_gap = _compute_weekend_gap(chain.get("chain_as_of"), ref_et)
    entry_below_intr = bool(
        opt_price is not None
        and chain_spot is not None
        and opt_price < bs.intrinsic_value(opt, chain_spot, strike) - 1e-6
    )
    risk_flags = scenario.evaluate_risk_flags(
        dte=dte,
        bid=contract.get("bid"),
        ask=contract.get("ask"),
        mid=contract.get("mid"),
        quote_status=contract.get("quote_status"),
        volume=contract.get("volume"),
        open_interest=contract.get("open_interest"),
        mismatch_mode=mismatch_mode,
        iv_source="implied" if base_iv is not None else "unavailable",
        option_type=opt,
        model_delta=model_at_chain["delta"] if model_at_chain else None,
        rate=rate,
        entry_below_intrinsic=entry_below_intr,
        weekend_gap_days=weekend_gap,
    )

    return {
        "ticker": ticker.upper(),
        "asset_class": ac,
        "expiry": expiry_norm,
        "dte": dte,
        "strike": strike,
        "option_type": opt,
        "stock": stock,
        "chain_spot": chain_spot,
        "chain_as_of": chain.get("chain_as_of"),
        "weekend_gap_days": weekend_gap,
        "contract": contract,
        "option_price_used": opt_price,
        "option_price_source": opt_price_source,
        "nasdaq_greeks": greeks_nasdaq,
        "implied_iv": round(base_iv, 5) if base_iv is not None else None,
        "implied_iv_error": iv_err,
        "model_greeks_at_chain_spot": {k: round(v, 5) for k, v in model_at_chain.items()}
        if model_at_chain
        else None,
        "greeks_check": greeks_check,
        "mismatch_mode": mismatch_mode,
        "live_spot": live_spot,
        "live_timestamp": live_ts,
        "regular_close": reg_close,
        "regular_close_timestamp": reg_close_ts,
        "repricing": repricing,
        "risk_flags": risk_flags,
        "disclaimer": "仅为期权实查数据与 Black-Scholes 理论测算，不构成买卖建议。",
    }


def cmd_chain(args: argparse.Namespace) -> int:
    try:
        if args.expiry:
            args.expiry, _ = scenario.parse_expiry_and_dte(args.expiry)
        if args.window < 0:
            raise ValueError("--window 不能为负数")
    except ValueError as exc:
        return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)

    try:
        stock = nasdaq.fetch_stock_info(args.ticker, asset_class=args.asset_class)
        chain = nasdaq.fetch_option_chain(
            args.ticker,
            expiry=args.expiry,
            asset_class=stock["asset_class"],
            money="all" if args.expiry else "at",
        )
    except nasdaq.DataFetchError as exc:
        return _emit_error(args.json, str(exc), EXIT_DATA_ERR)

    ref_spot = (
        (stock["primary"]["price"] if stock.get("primary") else None)
        or chain.get("chain_spot")
        or stock.get("regular_close")
    )
    rows = chain["contracts"]
    if args.type in ("call", "put"):
        rows = [r for r in rows if r["option_type"] == args.type]

    if ref_spot is not None and args.window > 0 and rows:
        unique_strikes = sorted({r["strike"] for r in rows})
        nearest_idx = min(range(len(unique_strikes)), key=lambda i: abs(unique_strikes[i] - ref_spot))
        lo = max(0, nearest_idx - args.window)
        hi = min(len(unique_strikes), nearest_idx + args.window + 1)
        keep = set(unique_strikes[lo:hi])
        rows = [r for r in rows if r["strike"] in keep]

    out = {
        "ok": True,
        "ticker": stock["ticker"],
        "market_status": stock["market_status"],
        "primary": stock["primary"],
        "secondary": stock["secondary"],
        "chain_spot": chain["chain_spot"],
        "expiry_ranges": chain["expiry_ranges"],
        "contracts": rows,
        "disclaimer": "仅为期权公开盘口数据汇总，不构成买卖建议。",
    }
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return EXIT_OK

    print("=== {} 期权链概览（市场状态: {}） ===".format(stock["ticker"], stock["market_status"]))
    if stock.get("secondary"):
        print("正股正规收盘: ${:.2f}（{}）".format(stock["secondary"]["price"], stock["secondary"].get("timestamp") or ""))
    if stock.get("primary"):
        print("正股最新价:   ${:.2f}（{}）".format(stock["primary"]["price"], stock["primary"].get("timestamp") or ""))
    if (not args.expiry or not rows) and chain["expiry_ranges"]:
        print("可用到期月区间: " + "，".join("{} ({})".format(e["label"], e["range"]) for e in chain["expiry_ranges"][:10]))
    if not rows:
        print("\n提示: 指定到期日 {} 下未查到合约，请参考上方可用到期区间。".format(args.expiry or "默认"))
        return EXIT_OK

    print("")
    print("到期日     | 方向 |   行权价 |    Bid |    Ask |   中价 |   末笔 |  价差比 | 成交量 | 持仓量")
    for r in rows:
        fmt = lambda v: "{:>6.2f}".format(v) if v is not None else "    --"
        sp = "{:>6.1%}".format(r["spread_pct"]) if r.get("spread_pct") is not None else "     --"
        vol = "{:>6d}".format(r["volume"]) if r.get("volume") is not None else "    --"
        oi = "{:>6d}".format(r["open_interest"]) if r.get("open_interest") is not None else "    --"
        print(
            "{:10s} | {:4s} | {:>8.2f} | {} | {} | {} | {} | {} | {} | {}".format(
                r.get("expiry") or (r.get("expiry_label") or "--"),
                r["option_type"],
                r["strike"],
                fmt(r["bid"]),
                fmt(r["ask"]),
                fmt(r["mid"]),
                fmt(r["last"]),
                sp,
                vol,
                oi,
            )
        )
    return EXIT_OK


def cmd_quote(args: argparse.Namespace) -> int:
    try:
        opt = bs.normalize_option_type(args.type)
        _validate_positive("--strike", args.strike, required=True)
        if not math.isfinite(args.rate):
            raise ValueError("--rate 必须为有限实数")
        if not math.isfinite(args.div_yield) or args.div_yield < 0:
            raise ValueError("--div-yield 不能为负数")
        bundle = _fetch_full_quote_bundle(
            args.ticker,
            args.expiry,
            args.strike,
            opt,
            rate=args.rate,
            div_yield=args.div_yield,
            asset_class=args.asset_class,
        )
    except ValueError as exc:
        return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)
    except nasdaq.DataFetchError as exc:
        return _emit_error(args.json, str(exc), EXIT_DATA_ERR)

    bundle["ok"] = True
    if args.json:
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
        return EXIT_OK

    c = bundle["contract"]
    print(
        "=== {} {} {:.2f} {} 实数核对（剩余 {} 天） ===".format(
            bundle["ticker"], bundle["expiry"], bundle["strike"], opt.upper(), bundle["dte"]
        )
    )
    if bundle.get("regular_close") is not None:
        print("[实查·正股收盘] ${:.2f}（{}）".format(bundle["regular_close"], bundle.get("regular_close_timestamp") or ""))
    if bundle.get("live_spot") is not None:
        print(
            "[实查·正股实时] ${:.2f}（{}，状态: {}）".format(
                bundle["live_spot"], bundle.get("live_timestamp") or "", bundle["stock"]["market_status"]
            )
        )
    print(
        "[实查·期权盘口] Bid {} / Ask {} / 中价 {} / 末笔 {} ｜ 成交量 {} / 持仓量 {}（锚定正股 ${}）".format(
            _fmt_num(c.get("bid")),
            _fmt_num(c.get("ask")),
            _fmt_num(c.get("mid")),
            _fmt_num(c.get("last")),
            c.get("volume") if c.get("volume") is not None else "--",
            c.get("open_interest") if c.get("open_interest") is not None else "--",
            _fmt_num(bundle.get("chain_spot")),
        )
    )
    if bundle["implied_iv"] is not None:
        print(
            "[模型反推·精确IV] {:.2%}（基于锚定正股 ${:.2f} 与 {} ${:.2f}）".format(
                bundle["implied_iv"], bundle["chain_spot"], bundle["option_price_source"], bundle["option_price_used"]
            )
        )
    else:
        print("[模型反推·精确IV] 失败: {}".format(bundle.get("implied_iv_error")))
    rep = bundle.get("repricing")
    if isinstance(rep, dict) and rep.get("price") is not None:
        print(
            "[模型估算·按最新正股重定价] ${:.2f}（将 IV {:.2%} 代入实时正股 ${:.2f}）".format(
                rep["price"], rep["iv"], rep["spot"]
            )
        )
    if bundle.get("nasdaq_greeks"):
        ng = bundle["nasdaq_greeks"]
        print(
            "[实查·Nasdaq Greeks] Delta {} ｜ Gamma {} ｜ Theta {}/天 ｜ Vega {}/1%IV".format(
                _fmt_num(ng.get("delta"), 4),
                _fmt_num(ng.get("gamma"), 5),
                _fmt_num(ng.get("theta_per_day"), 4),
                _fmt_num(ng.get("vega_per_1pct"), 4),
            )
        )
    if bundle.get("greeks_check"):
        print("[校验] {}".format(bundle["greeks_check"]["note"]))
    for f in bundle["risk_flags"]:
        print("- [{}] {}".format(f["level"].upper(), f["message"]))
    print(bundle["disclaimer"])
    return EXIT_OK


def cmd_scenario(args: argparse.Namespace) -> int:
    try:
        opt = bs.normalize_option_type(args.type)
        _validate_positive("--strike", args.strike, required=True)
        _validate_positive("--spot", args.spot)
        _validate_positive("--entry", args.entry)
        _validate_positive("--budget", args.budget)
        if not math.isfinite(args.rate):
            raise ValueError("--rate 必须为有限实数")
        if not math.isfinite(args.div_yield) or args.div_yield < 0:
            raise ValueError("--div-yield 不能为负数")
        target_gain = parse_pct_or_float(args.target_gain)
        if target_gain <= 0:
            raise ValueError("--target-gain 止盈目标收益率必须大于 0（例如 0.80 或 80%），收到: {!r}".format(args.target_gain))
        manual_iv = parse_iv_arg(args.iv) if args.iv is not None else None
    except ValueError as exc:
        return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)

    if args.offline:
        try:
            if args.spot is None:
                raise ValueError("--offline 模式必须提供 --spot")
            expiry_norm = None
            if args.dte is not None:
                if args.dte < 0:
                    raise ValueError("--dte 不能为负数，收到: {}".format(args.dte))
                dte = args.dte
                if args.expiry:
                    expiry_norm, _ = scenario.parse_expiry_and_dte(args.expiry)
            elif args.expiry:
                expiry_norm, dte = scenario.parse_expiry_and_dte(args.expiry)
            else:
                raise ValueError("--offline 模式必须提供 --dte 或 --expiry")
            if args.event_days is not None and (args.event_days < 0 or args.event_days > dte):
                raise ValueError("--event-days 须在 [0, {}] 范围内，收到: {}".format(dte, args.event_days))
        except ValueError as exc:
            return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)

        eval_spot = args.spot
        entry = args.entry
        iv = manual_iv
        if entry is None and iv is None:
            return _emit_error(args.json, "--offline 模式至少需要提供 --entry 或 --iv 之一", EXIT_INPUT_ERR)
        if iv is None and entry is not None:
            iv, iv_err = bs.implied_volatility(opt, entry, eval_spot, args.strike, dte / 365.0, args.rate, args.div_yield)
            if iv is None:
                return _emit_error(args.json, "无法由 --entry 反推 IV: {}".format(iv_err), EXIT_INPUT_ERR)
            iv_label = "离线由买入价反推"
        else:
            iv_label = "手动假设"
        if entry is None and iv is not None:
            entry = bs.bsm_price(opt, eval_spot, args.strike, dte / 365.0, args.rate, iv, args.div_yield)
            if entry <= 0:
                return _emit_error(args.json, "当前参数下理论权利金为 0，请提供正数 --entry 或调整参数", EXIT_INPUT_ERR)
            entry_label = "离线BSM理论价"
        else:
            entry_label = "手动指定"

        model_now = bs.bsm_greeks(opt, eval_spot, args.strike, dte / 365.0, args.rate, iv, args.div_yield)
        entry_below_intr = entry < bs.intrinsic_value(opt, eval_spot, args.strike) - 1e-6
        flags = scenario.evaluate_risk_flags(
            dte=dte,
            iv_source="manual" if manual_iv is not None else "implied",
            option_type=opt,
            model_delta=model_now["delta"],
            rate=args.rate,
            entry_below_intrinsic=entry_below_intr,
        )
        report = scenario.build_scenario_report(
            ticker=args.ticker,
            option_type=opt,
            strike=args.strike,
            dte=dte,
            eval_spot=eval_spot,
            entry_premium=entry,
            iv=iv,
            rate=args.rate,
            div_yield=args.div_yield,
            target_gain=target_gain,
            budget_usd=args.budget,
            expiry=expiry_norm,
            event_days=args.event_days,
            market_meta={"entry_label": entry_label, "iv_label": iv_label},
            risk_flags=flags,
        )
    else:
        if not args.expiry:
            return _emit_error(args.json, "在线模式必须提供 --expiry YYYY-MM-DD", EXIT_INPUT_ERR)
        if args.event_days is not None and args.event_days < 0:
            return _emit_error(args.json, "--event-days 不能为负数，收到: {}".format(args.event_days), EXIT_INPUT_ERR)
        try:
            bundle = _fetch_full_quote_bundle(
                args.ticker,
                args.expiry,
                args.strike,
                opt,
                rate=args.rate,
                div_yield=args.div_yield,
                asset_class=args.asset_class,
            )
            dte = bundle["dte"]
            if args.event_days is not None and (args.event_days < 0 or args.event_days > dte):
                raise ValueError("--event-days 须在 [0, {}] 范围内，收到: {}".format(dte, args.event_days))
        except ValueError as exc:
            return _emit_error(args.json, str(exc), EXIT_INPUT_ERR)
        except nasdaq.DataFetchError as exc:
            return _emit_error(args.json, str(exc), EXIT_DATA_ERR)

        iv = manual_iv if manual_iv is not None else bundle["implied_iv"]
        if iv is None:
            msg = "无法获取有效 IV（{}），请用 --iv 手动指定测试值".format(bundle.get("implied_iv_error") or "未知原因")
            return _emit_error(args.json, msg, EXIT_INPUT_ERR)
        iv_label = "手动假设" if manual_iv is not None else "同口径反推"

        if args.spot is not None:
            eval_spot = args.spot
        elif bundle.get("live_spot") is not None:
            eval_spot = bundle["live_spot"]
        else:
            eval_spot = bundle["chain_spot"]

        # 成套生成重定价信息，杜绝文案张冠李戴
        repricing_display = None
        if args.entry is not None:
            entry = args.entry
            entry_label = "手动指定买入/限价"
            # 若未覆写 spot 和 iv，可保留行情本身的参考重定价
            if args.spot is None and manual_iv is None:
                repricing_display = bundle.get("repricing")
        elif (
            bundle["chain_spot"] is not None
            and abs(eval_spot - bundle["chain_spot"]) / bundle["chain_spot"] >= 0.002
            and (args.spot is not None or bundle["mismatch_mode"] is not None)
        ):
            entry = bs.bsm_price(opt, eval_spot, args.strike, dte / 365.0, args.rate, iv, args.div_yield)
            if entry <= 0:
                return _emit_error(args.json, "重定价理论权利金为 0，请用 --entry 手动指定", EXIT_INPUT_ERR)
            repricing_display = {
                "price": round(entry, 2),
                "spot": round(eval_spot, 4),
                "iv": round(iv, 5),
                "iv_label": iv_label,
            }
            entry_label = "按测算正股价同口径模型重定价估算"
        elif bundle["option_price_used"] is not None:
            entry = bundle["option_price_used"]
            entry_label = bundle["option_price_source"]
            repricing_display = bundle.get("repricing") if (args.spot is None and manual_iv is None) else None
        else:
            return _emit_error(args.json, "未获取到有效权利金，请使用 --entry 手动指定", EXIT_INPUT_ERR)

        c = bundle["contract"]
        model_final = bs.bsm_greeks(opt, eval_spot, args.strike, dte / 365.0, args.rate, iv, args.div_yield)
        entry_below_intr = entry < bs.intrinsic_value(opt, eval_spot, args.strike) - 1e-6
        final_flags = scenario.evaluate_risk_flags(
            dte=dte,
            bid=c.get("bid"),
            ask=c.get("ask"),
            mid=c.get("mid"),
            quote_status=c.get("quote_status"),
            volume=c.get("volume"),
            open_interest=c.get("open_interest"),
            mismatch_mode=bundle["mismatch_mode"] if args.spot is None else None,
            iv_source="manual" if manual_iv is not None else "implied",
            option_type=opt,
            model_delta=model_final["delta"],
            rate=args.rate,
            entry_below_intrinsic=entry_below_intr,
            weekend_gap_days=bundle.get("weekend_gap_days", 0),
        )

        meta = {
            "regular_close": bundle.get("regular_close"),
            "regular_close_timestamp": bundle.get("regular_close_timestamp"),
            "live_spot": bundle.get("live_spot"),
            "live_timestamp": bundle.get("live_timestamp"),
            "market_status": bundle["stock"].get("market_status"),
            "chain_spot": bundle.get("chain_spot"),
            "option_bid": c.get("bid"),
            "option_ask": c.get("ask"),
            "option_mid": c.get("mid"),
            "option_last": c.get("last"),
            "quote_status": c.get("quote_status"),
            "volume": c.get("volume"),
            "open_interest": c.get("open_interest"),
            "repricing": repricing_display,
            "greeks_check": bundle.get("greeks_check"),
            "entry_label": entry_label,
            "iv_label": iv_label,
        }
        report = scenario.build_scenario_report(
            ticker=args.ticker,
            option_type=opt,
            strike=args.strike,
            dte=dte,
            eval_spot=eval_spot,
            entry_premium=entry,
            iv=iv,
            rate=args.rate,
            div_yield=args.div_yield,
            target_gain=target_gain,
            budget_usd=args.budget,
            expiry=bundle["expiry"],
            event_days=args.event_days,
            market_meta=meta,
            risk_flags=final_flags,
        )

    report["ok"] = True
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(scenario.format_scenario_zh(report))
    return EXIT_OK


def cmd_selfcheck(args: argparse.Namespace) -> int:
    checks = []
    ok = True

    s, k, t, r, q, sig = 340.75, 370.0, 73.0 / 365.0, 0.042, 0.01, 0.45
    c_p = bs.bsm_price("call", s, k, t, r, sig, q)
    p_p = bs.bsm_price("put", s, k, t, r, sig, q)
    lhs = c_p - p_p
    rhs = s * math.exp(-q * t) - k * math.exp(-r * t)
    parity_err = abs(lhs - rhs)
    checks.append({"name": "call_put_parity", "ok": parity_err < 1e-9, "error": parity_err})
    if parity_err >= 1e-9:
        ok = False

    iv_back, err = bs.implied_volatility("call", c_p, s, k, t, r, q)
    iv_ok = err is None and iv_back is not None and abs(iv_back - sig) < 1e-6
    checks.append({"name": "iv_roundtrip", "ok": iv_ok, "diff": abs((iv_back or 0.0) - sig)})
    if not iv_ok:
        ok = False

    target_px = c_p * 1.8
    s_solved = bs.solve_spot_for_price("call", target_px, k, t, r, sig, q, ref_spot=s)
    re_px = bs.bsm_price("call", s_solved, k, t, r, sig, q) if s_solved else 0.0
    solve_ok = s_solved is not None and abs(re_px - target_px) < 1e-3
    checks.append({"name": "spot_solve_roundtrip", "ok": solve_ok, "diff": abs(re_px - target_px)})
    if not solve_ok:
        ok = False

    if args.online:
        try:
            info = nasdaq.fetch_stock_info("SPY", asset_class="etf")
            ch = nasdaq.fetch_option_chain("SPY", asset_class="etf", money="at", limit=5, max_pages=1)
            online_ok = bool(info.get("primary") or info.get("secondary")) and bool(ch.get("contracts"))
            checks.append({"name": "nasdaq_online", "ok": online_ok, "ticker": "SPY"})
            if not online_ok:
                ok = False
        except Exception as exc:
            checks.append({"name": "nasdaq_online", "ok": False, "error": str(exc)})
            ok = False

    result = {"ok": ok, "summary_zh": "自检全部通过，可以使用" if ok else "自检存在异常项", "checks": checks}
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("自检结果: {}".format(result["summary_zh"]))
        for item in checks:
            print("- {}: {}".format(item["name"], "OK" if item["ok"] else "FAIL"))
    return EXIT_OK if ok else EXIT_DATA_ERR


def build_parser() -> JsonFriendlyArgumentParser:
    p = JsonFriendlyArgumentParser(
        prog="option_analyzer.py",
        description="美股期权实数拉取与 Black-Scholes 三维情景计算器（纯标准库，免费 Nasdaq 数据源）",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_ch = sub.add_parser("chain", help="查询标的可选到期日与平值附近期权链实盘报价")
    p_ch.add_argument("ticker", help="美股代码，如 TSM / SPY / NVDA")
    p_ch.add_argument("--expiry", help="指定到期日 YYYY-MM-DD")
    p_ch.add_argument("--type", default="both", choices=["call", "put", "both"], help="筛选方向")
    p_ch.add_argument("--window", type=int, default=6, help="展示距离现价上下各多少档行权价（0为全部）")
    p_ch.add_argument("--asset-class", choices=["stocks", "etf"], help="手动指定股票或 ETF，默认自动探测")
    p_ch.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_ch.set_defaults(func=cmd_chain)

    p_q = sub.add_parser("quote", help="查询单张期权实数、精确反推 IV 并核对希腊字母")
    p_q.add_argument("ticker", help="美股代码")
    p_q.add_argument("--expiry", required=True, help="到期日 YYYY-MM-DD")
    p_q.add_argument("--strike", required=True, type=float, help="行权价")
    p_q.add_argument("--type", required=True, help="call 或 put")
    p_q.add_argument("--rate", type=float, default=scenario.DEFAULT_RISK_FREE_RATE, help="无风险利率（默认 0.042）")
    p_q.add_argument("--div-yield", type=float, default=0.0, help="年化连续股息率（默认 0.0）")
    p_q.add_argument("--asset-class", choices=["stocks", "etf"], help="手动指定股票或 ETF")
    p_q.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_q.set_defaults(func=cmd_quote)

    p_sc = sub.add_parser("scenario", help="生成保本线、止盈反解、时间衰减与 IV 压降三维情景矩阵")
    p_sc.add_argument("ticker", help="美股代码")
    p_sc.add_argument("--expiry", help="到期日 YYYY-MM-DD（在线模式必填）")
    p_sc.add_argument("--strike", required=True, type=float, help="行权价")
    p_sc.add_argument("--type", required=True, help="call 或 put")
    p_sc.add_argument("--spot", type=float, help="覆写测算正股价（如指定盘前价或目标入场价）")
    p_sc.add_argument("--entry", type=float, help="覆写买入权利金（如计划限价或实际持仓成本）")
    p_sc.add_argument("--iv", help="覆写隐含波动率（如 0.45 或 45%）")
    p_sc.add_argument("--dte", type=int, help="离线模式指定剩余天数（非负整数）")
    p_sc.add_argument("--target-gain", default="0.80", help="止盈目标收益率（正数，默认 0.80 即 +80%，支持 80%）")
    p_sc.add_argument("--budget", type=float, help="投入预算（美元），测算可买张数与归零最大亏损")
    p_sc.add_argument("--event-days", type=int, help="IV 压降压力测试经过天数（默认 3 天）")
    p_sc.add_argument("--rate", type=float, default=scenario.DEFAULT_RISK_FREE_RATE, help="无风险利率")
    p_sc.add_argument("--div-yield", type=float, default=0.0, help="年化股息率")
    p_sc.add_argument("--asset-class", choices=["stocks", "etf"], help="手动指定股票或 ETF")
    p_sc.add_argument("--offline", action="store_true", help="离线纯模型模拟，不访问网络")
    p_sc.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_sc.set_defaults(func=cmd_scenario)

    p_ck = sub.add_parser("selfcheck", help="运行数学内核校验（加 --online 顺带检查 Nasdaq 接口连通性）")
    p_ck.add_argument("--online", action="store_true", help="联网探测 Nasdaq 接口")
    p_ck.add_argument("--json", action="store_true", help="输出结构化 JSON")
    p_ck.set_defaults(func=cmd_selfcheck)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    want_json = "--json" in raw_argv
    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except _CliParseError as exc:
        return _emit_error(want_json, "命令行参数错误: {}".format(exc), EXIT_INPUT_ERR)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
