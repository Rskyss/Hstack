"""自由交易复盘账本核心领域逻辑：开/加/减/平/笔记/作废、精准摊销核算与纪律对照统计。

核心财务与风控铁律：
1. 开仓计划（initial_plan：买入逻辑、认错线、目标止盈、期权保本价与目标价）写死永不覆盖，防事后改口。
2. 仓位变动日期严格单调不减（杜绝乱序录单算错加权成本），开仓手续费按平仓比例精确摊入已实现盈亏。
3. 严守币种隔离（USD / HKD / CNY），绝不把不同币种金额混加。
4. 历史补录单（is_backfill=True）与实时记录严格隔离统计，绝不让事后记忆偏差污染真实纪律统计。
"""

import datetime
import math
import re
from typing import Any, Dict, List, Optional

VALID_ASSETS = ("stock", "option_call", "option_put")
VALID_DIRECTIONS = ("long", "short")
VALID_CURRENCIES = ("USD", "HKD", "CNY")
VALID_SCOPES = ("split", "live", "backfill", "all")
VALID_CLOSE_REASONS = {
    "target_hit": "按计划止盈",
    "stop_loss": "触发认错线止损",
    "thesis_changed": "基本面/逻辑变化主动撤出",
    "early_panic": "情绪提前跑了/拿不住",
    "held_past_stop": "破认错线仍扛单违纪",
    "expired_worthless": "期权到期归零",
}
_POSITION_EVENT_KINDS = ("open", "add", "trim", "close")
_TICKER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.\-]{0,10}[A-Za-z0-9])?$")


class TradeNotFoundError(LookupError):
    """未找到指定交易编号（退出码 3）。"""


def _check_finite_pos(name: str, val: float, allow_zero: bool = False) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        raise ValueError("{} 必须是有限实数".format(name))
    fval = float(val)
    if allow_zero:
        if fval < 0:
            raise ValueError("{} 不能为负数，收到: {}".format(name, val))
    else:
        if fval <= 0:
            raise ValueError("{} 必须大于 0，收到: {}".format(name, val))
    return fval


def _check_qty(name: str, val: float) -> float:
    q = _check_finite_pos(name, val, allow_zero=False)
    if round(q, 6) <= 0:
        raise ValueError("{} 过小（须 >= 0.000001），收到: {}".format(name, val))
    return round(q, 6)


def parse_iso_date(raw: Optional[str], default_today: bool = True) -> str:
    if raw is None or not str(raw).strip():
        if default_today:
            return datetime.date.today().isoformat()
        raise ValueError("缺少必填日期（YYYY-MM-DD）")
    s = str(raw).strip()
    try:
        d = datetime.date.fromisoformat(s)
    except ValueError as exc:
        raise ValueError("日期格式必须为 YYYY-MM-DD，收到: {!r}".format(raw)) from exc
    if d.isoformat() != s:
        raise ValueError("日期格式必须为 YYYY-MM-DD，收到: {!r}".format(raw))
    return s


def normalize_ticker(raw: str) -> str:
    s = (raw or "").strip().upper()
    if not s or not _TICKER_RE.match(s):
        raise ValueError("非法标的代码: {!r}".format(raw))
    return s


def normalize_asset(raw: str) -> str:
    t = (raw or "").strip().lower()
    mapping = {
        "stock": "stock",
        "equity": "stock",
        "call": "option_call",
        "option_call": "option_call",
        "put": "option_put",
        "option_put": "option_put",
    }
    if t not in mapping:
        raise ValueError("资产类型只支持 stock / option_call(call) / option_put(put)，收到: {!r}".format(raw))
    return mapping[t]


def normalize_currency(raw: str) -> str:
    c = (raw or "USD").strip().upper()
    if c not in VALID_CURRENCIES:
        raise ValueError("币种只支持 {}，收到: {!r}".format("/".join(VALID_CURRENCIES), raw))
    return c


def normalize_direction(raw: str) -> str:
    d = (raw or "long").strip().lower()
    if d not in VALID_DIRECTIONS:
        raise ValueError("方向只支持 long 或 short，收到: {!r}".format(raw))
    return d


def is_option_asset(asset: str) -> bool:
    return asset in ("option_call", "option_put")


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat()


def find_trade(ledger: Dict[str, Any], trade_id: str) -> Dict[str, Any]:
    tid = (trade_id or "").strip().upper()
    for t in ledger["trades"]:
        if t.get("id", "").upper() == tid:
            return t
    raise TradeNotFoundError("未找到交易编号: {}".format(trade_id))


def _last_position_event_date(trade: Dict[str, Any]) -> str:
    dates = [ev["date"] for ev in trade["events"] if ev.get("kind") in _POSITION_EVENT_KINDS and ev.get("date")]
    return max(dates) if dates else trade["opened_date"]


def _check_position_event_date(trade: Dict[str, Any], dt_str: str, action_label: str) -> None:
    last_dt = _last_position_event_date(trade)
    if dt_str < last_dt:
        raise ValueError(
            "{}日期 {} 不能早于最近一次仓位变动日期 {}（严禁乱序录单破坏加权成本；如需补录中间漏单请先 void 作废再按时间顺序重录）".format(
                action_label, dt_str, last_dt
            )
        )
    if is_option_asset(trade["asset"]):
        expiry = (trade.get("contract") or {}).get("expiry")
        if expiry and dt_str > expiry:
            raise ValueError("{}日期 {} 晚于期权到期日 {}".format(action_label, dt_str, expiry))


def _recalculate_position(trade: Dict[str, Any]) -> None:
    """基于不可变流水重算持仓量、加权均价、按比例摊销后的已实现盈亏与未摊销开仓费。"""
    mult = float(trade["multiplier"])
    direction = trade["direction"]

    rem_qty = 0.0
    avg_cost = 0.0
    unamortized_entry_fee = 0.0
    total_buy_qty = 0.0
    total_buy_notional = 0.0
    total_fees = 0.0
    realized_pnl = 0.0
    closed_qty = 0.0
    closed_cost_basis = 0.0

    for ev in trade["events"]:
        kind = ev["kind"]
        if kind in ("open", "add"):
            q = float(ev["qty"])
            px = float(ev["price"])
            fee = float(ev.get("fee") or 0.0)
            new_qty = rem_qty + q
            avg_cost = ((rem_qty * avg_cost) + (q * px)) / new_qty if new_qty > 0 else 0.0
            rem_qty = new_qty
            unamortized_entry_fee += fee
            total_buy_qty += q
            total_buy_notional += q * px * mult
            total_fees += fee
        elif kind in ("trim", "close"):
            q = float(ev["qty"])
            px = float(ev["price"])
            fee = float(ev.get("fee") or 0.0)
            if q > rem_qty + 1e-8:
                raise ValueError("流水异常：{} 数量 {} 大于当时剩余持仓 {}".format(kind, q, rem_qty))
            ratio = 1.0 if (kind == "close" or q >= rem_qty - 1e-8) else (q / rem_qty)
            allocated_entry_fee = unamortized_entry_fee * ratio
            unamortized_entry_fee = max(0.0, unamortized_entry_fee - allocated_entry_fee)

            gross = ((px - avg_cost) if direction == "long" else (avg_cost - px)) * q * mult
            realized_pnl += gross - fee - allocated_entry_fee
            total_fees += fee
            closed_qty += q
            closed_cost_basis += q * avg_cost * mult
            rem_qty = 0.0 if kind == "close" else round(rem_qty - q, 6)
            if rem_qty < 0:
                raise ValueError("流水异常：计算后剩余持仓为负")

    trade["position"] = {
        "total_entry_qty": round(total_buy_qty, 6),
        "remaining_qty": round(rem_qty, 6),
        "avg_entry_price": round(avg_cost, 6),
        "total_entry_notional": round(total_buy_notional, 2),
        "closed_cost_basis": round(closed_cost_basis, 2),
        "total_fees": round(total_fees, 2),
        "unamortized_entry_fee": round(unamortized_entry_fee, 2),
        "realized_pnl": round(realized_pnl, 2),
        "realized_return_pct": (
            round(realized_pnl / closed_cost_basis, 4) if closed_cost_basis > 0 else None
        ),
    }


def _allocate_trade_id(ledger: Dict[str, Any], dt_str: str) -> str:
    existing = {str(t.get("id") or "").upper() for t in ledger["trades"]}
    seq = int(ledger.get("next_seq", 1))
    while True:
        cand = "TJ-{}-{:04d}".format(dt_str.replace("-", ""), seq)
        seq += 1
        if cand.upper() not in existing:
            ledger["next_seq"] = seq
            return cand


def open_trade(
    ledger: Dict[str, Any],
    ticker: str,
    asset: str,
    qty: float,
    price: float,
    thesis: str,
    invalidation: str,
    currency: str = "USD",
    direction: str = "long",
    trade_date: Optional[str] = None,
    fee: float = 0.0,
    multiplier: Optional[float] = None,
    expiry: Optional[str] = None,
    strike: Optional[float] = None,
    breakeven_spot: Optional[float] = None,
    target_rule: Optional[str] = None,
    target_premium: Optional[float] = None,
    target_gain_pct: Optional[float] = None,
    tags: Optional[List[str]] = None,
    is_backfill: bool = False,
    backfill_source: Optional[str] = None,
) -> Dict[str, Any]:
    """新建开仓记录并锁死初始计划（防事后改口）。"""
    sym = normalize_ticker(ticker)
    asset_norm = normalize_asset(asset)
    cur_norm = normalize_currency(currency)
    dir_norm = normalize_direction(direction)
    dt_str = parse_iso_date(trade_date, default_today=True)
    q = _check_qty("数量 qty", qty)
    px = _check_finite_pos("开仓价 price", price)
    f = _check_finite_pos("手续费 fee", fee, allow_zero=True)

    thesis_clean = (thesis or "").strip()
    inv_clean = (invalidation or "").strip()
    if not thesis_clean:
        raise ValueError("必须填写买入核心逻辑（--thesis），严禁无逻辑盲买")
    if not inv_clean:
        raise ValueError("必须填写逻辑证伪认错线（--invalidation），明确什么价位或事件发生就认错")

    if target_premium is not None and target_gain_pct is not None:
        raise ValueError("--target-premium 与 --target-gain 不能同时提供，请二选一")

    is_opt = is_option_asset(asset_norm)
    mult = _check_finite_pos("乘数 multiplier", multiplier) if multiplier is not None else (100.0 if is_opt else 1.0)

    exp_norm = None
    strike_val = None
    be_spot = None
    be_direction_hint = None
    tgt_price = None

    if is_opt:
        exp_norm = parse_iso_date(expiry, default_today=False)
        if exp_norm < dt_str:
            raise ValueError("期权到期日 {} 早于开仓日 {}（不可开仓已过期合约）".format(exp_norm, dt_str))
        if strike is None:
            raise ValueError("期权开仓必须提供行权价 --strike")
        strike_val = _check_finite_pos("行权价 strike", strike)

        if breakeven_spot is not None:
            be_spot = round(_check_finite_pos("保本正股价 breakeven_spot", breakeven_spot), 4)
        else:
            raw_be = (strike_val + px) if asset_norm == "option_call" else (strike_val - px)
            be_spot = round(raw_be, 4) if raw_be > 0 else None

        # 到期盈利方向提示：Long Call / Short Put 需要正股 >= 保本价；Short Call / Long Put 需要正股 <= 保本价
        if (asset_norm == "option_call" and dir_norm == "long") or (asset_norm == "option_put" and dir_norm == "short"):
            be_direction_hint = ">="
        else:
            be_direction_hint = "<="
    else:
        if breakeven_spot is not None:
            be_spot = round(_check_finite_pos("保本价 breakeven_spot", breakeven_spot), 4)

    # 统一按方向计算目标止盈价：long = px*(1+tg)，short = px*(1-tg)
    if target_premium is not None:
        tgt_price = round(_check_finite_pos("目标止盈价 target_premium", target_premium), 4)
    elif target_gain_pct is not None:
        tg = _check_finite_pos("目标止盈收益率 target_gain_pct", target_gain_pct)
        if dir_norm == "long":
            tgt_price = round(px * (1.0 + tg), 4)
        else:
            if tg >= 1.0:
                raise ValueError("做空（short）的目标止盈收益率须小于 100%（例如 0.50 表示跌 50% 买回止盈），收到: {}".format(tg))
            tgt_price = round(px * (1.0 - tg), 4)

    trade_id = _allocate_trade_id(ledger, dt_str)

    clean_tags = []
    for tg_item in tags or []:
        s = str(tg_item).strip()
        if s and s not in clean_tags:
            clean_tags.append(s)

    trade: Dict[str, Any] = {
        "id": trade_id,
        "status": "open",
        "is_backfill": bool(is_backfill),
        "backfill_source": (backfill_source or "").strip() or None,
        "ticker": sym,
        "asset": asset_norm,
        "direction": dir_norm,
        "currency": cur_norm,
        "multiplier": mult,
        "contract": ({"expiry": exp_norm, "strike": strike_val} if is_opt else None),
        "opened_date": dt_str,
        "closed_date": None,
        "created_at": _now_iso(),
        "initial_plan": {
            "thesis": thesis_clean,
            "invalidation": inv_clean,
            "target_rule": (target_rule or "").strip() or None,
            "breakeven_spot": be_spot,
            "breakeven_profit_side": be_direction_hint,
            "target_price": tgt_price,
            "tags": clean_tags,
        },
        "events": [
            {
                "kind": "open",
                "date": dt_str,
                "qty": q,
                "price": px,
                "fee": f,
                "note": "初始开仓" + ("（历史补录）" if is_backfill else ""),
                "recorded_at": _now_iso(),
            }
        ],
        "review": None,
        "void_reason": None,
    }
    _recalculate_position(trade)
    ledger["trades"].append(trade)
    return trade


def add_position(
    ledger: Dict[str, Any],
    trade_id: str,
    qty: float,
    price: float,
    trade_date: Optional[str] = None,
    fee: float = 0.0,
    note: str = "",
) -> Dict[str, Any]:
    trade = find_trade(ledger, trade_id)
    if trade["status"] != "open":
        raise ValueError("交易 {} 当前状态为 {}，无法加仓".format(trade["id"], trade["status"]))
    dt_str = parse_iso_date(trade_date, default_today=True)
    _check_position_event_date(trade, dt_str, "加仓")
    q = _check_qty("加仓数量 qty", qty)
    px = _check_finite_pos("加仓价格 price", price)
    f = _check_finite_pos("手续费 fee", fee, allow_zero=True)

    trade["events"].append(
        {
            "kind": "add",
            "date": dt_str,
            "qty": q,
            "price": px,
            "fee": f,
            "note": (note or "").strip() or "分批加仓",
            "recorded_at": _now_iso(),
        }
    )
    _recalculate_position(trade)
    return trade


def trim_position(
    ledger: Dict[str, Any],
    trade_id: str,
    qty: float,
    price: float,
    trade_date: Optional[str] = None,
    fee: float = 0.0,
    note: str = "",
) -> Dict[str, Any]:
    """部分减仓/分批止盈（卖出价须 > 0，清仓必须走 close 强制复盘）。"""
    trade = find_trade(ledger, trade_id)
    if trade["status"] != "open":
        raise ValueError("交易 {} 当前状态为 {}，无法减仓".format(trade["id"], trade["status"]))
    dt_str = parse_iso_date(trade_date, default_today=True)
    _check_position_event_date(trade, dt_str, "减仓")
    q = _check_qty("减仓数量 qty", qty)
    px = _check_finite_pos("卖出价格 price", price, allow_zero=False)
    f = _check_finite_pos("手续费 fee", fee, allow_zero=True)

    rem = float(trade["position"]["remaining_qty"])
    if q >= rem - 1e-8:
        raise ValueError(
            "减仓数量 {} 已等于或超过剩余持仓 {}；清仓结案请使用 close 命令并填写平仓复盘与纪律核对".format(q, rem)
        )

    trade["events"].append(
        {
            "kind": "trim",
            "date": dt_str,
            "qty": q,
            "price": px,
            "fee": f,
            "note": (note or "").strip() or "部分减仓/分批止盈",
            "recorded_at": _now_iso(),
        }
    )
    _recalculate_position(trade)
    return trade


def close_trade(
    ledger: Dict[str, Any],
    trade_id: str,
    price: float,
    close_reason: str,
    followed_plan: bool,
    lesson: str,
    trade_date: Optional[str] = None,
    fee: float = 0.0,
) -> Dict[str, Any]:
    """平掉全部剩余仓位并强制完成纪律复盘结案。"""
    trade = find_trade(ledger, trade_id)
    if trade["status"] != "open":
        raise ValueError("交易 {} 当前状态为 {}，无法重复平仓".format(trade["id"], trade["status"]))
    dt_str = parse_iso_date(trade_date, default_today=True)
    _check_position_event_date(trade, dt_str, "平仓")
    reason_key = (close_reason or "").strip().lower()
    if reason_key not in VALID_CLOSE_REASONS:
        raise ValueError(
            "平仓原因须为 {} 之一，收到: {!r}".format("/".join(VALID_CLOSE_REASONS.keys()), close_reason)
        )
    if reason_key == "expired_worthless" and not is_option_asset(trade["asset"]):
        raise ValueError("expired_worthless（期权到期归零）仅适用于期权交易，正股不可选此原因")
    if reason_key == "held_past_stop" and followed_plan:
        raise ValueError("平仓原因为 held_past_stop（破认错线仍扛单违纪）时，--followed-plan 不能选 yes")

    px = _check_finite_pos("平仓价格 price", price, allow_zero=True)
    if px == 0.0 and reason_key != "expired_worthless":
        raise ValueError("平仓价为 0 仅允许用于期权 expired_worthless（到期归零）")
    f = _check_finite_pos("手续费 fee", fee, allow_zero=True)
    lesson_clean = (lesson or "").strip()
    if not lesson_clean:
        raise ValueError("平仓结案必须填写一句话复盘教训（--lesson），拒绝无复盘平仓")

    rem = float(trade["position"]["remaining_qty"])
    if rem <= 0:
        raise ValueError("交易 {} 剩余仓位已为 0".format(trade["id"]))

    trade["events"].append(
        {
            "kind": "close",
            "date": dt_str,
            "qty": rem,
            "price": px,
            "fee": f,
            "note": VALID_CLOSE_REASONS[reason_key],
            "recorded_at": _now_iso(),
        }
    )
    trade["status"] = "closed"
    trade["closed_date"] = dt_str
    trade["review"] = {
        "close_reason": reason_key,
        "close_reason_zh": VALID_CLOSE_REASONS[reason_key],
        "followed_plan": bool(followed_plan),
        "lesson": lesson_clean,
        "reviewed_at": _now_iso(),
    }
    _recalculate_position(trade)
    return trade


def append_note(
    ledger: Dict[str, Any],
    trade_id: str,
    note: str,
    note_date: Optional[str] = None,
) -> Dict[str, Any]:
    trade = find_trade(ledger, trade_id)
    if trade["status"] == "void":
        raise ValueError("已作废的交易 {} 不可追加笔记".format(trade["id"]))
    txt = (note or "").strip()
    if not txt:
        raise ValueError("笔记内容不能为空")
    dt_str = parse_iso_date(note_date, default_today=True)
    trade["events"].append(
        {
            "kind": "note",
            "date": dt_str,
            "note": txt,
            "recorded_at": _now_iso(),
        }
    )
    return trade


def void_trade(ledger: Dict[str, Any], trade_id: str, reason: str) -> Dict[str, Any]:
    """软作废误录交易（留痕审计，不计入统计）。"""
    trade = find_trade(ledger, trade_id)
    if trade["status"] == "void":
        raise ValueError("交易 {} 已经是作废状态".format(trade["id"]))
    r = (reason or "").strip()
    if not r:
        raise ValueError("作废误录单必须注明原因（--reason）")
    trade["status"] = "void"
    trade["void_reason"] = r
    trade["events"].append(
        {
            "kind": "void",
            "date": datetime.date.today().isoformat(),
            "note": "作废: " + r,
            "recorded_at": _now_iso(),
        }
    )
    return trade


def _summarize_closed_group(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    n = len(trades)
    if n == 0:
        return {
            "count": 0,
            "wins": 0,
            "losses": 0,
            "breakevens": 0,
            "win_rate": None,
            "total_pnl": 0.0,
            "avg_pnl": None,
            "profit_loss_ratio": None,
            "max_win": None,
            "max_loss": None,
            "total_fees": 0.0,
        }
    pnls = [float(t["position"]["realized_pnl"]) for t in trades]
    fees = sum(float(t["position"]["total_fees"]) for t in trades)
    win_pnls = [p for p in pnls if p > 0]
    loss_pnls = [p for p in pnls if p < 0]
    be_cnt = sum(1 for p in pnls if p == 0)
    total_pnl = round(sum(pnls), 2)
    avg_win = (sum(win_pnls) / len(win_pnls)) if win_pnls else None
    avg_loss_abs = (abs(sum(loss_pnls)) / len(loss_pnls)) if loss_pnls else None
    pl_ratio = round(avg_win / avg_loss_abs, 2) if (avg_win is not None and avg_loss_abs and avg_loss_abs > 0) else None
    return {
        "count": n,
        "wins": len(win_pnls),
        "losses": len(loss_pnls),
        "breakevens": be_cnt,
        "win_rate": round(len(win_pnls) / float(n), 4),
        "total_pnl": total_pnl,
        "avg_pnl": round(total_pnl / float(n), 2),
        "profit_loss_ratio": pl_ratio,
        "max_win": round(max(win_pnls), 2) if win_pnls else None,
        "max_loss": round(min(loss_pnls), 2) if loss_pnls else None,
        "total_fees": round(fees, 2),
    }


def _stats_bucket(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """按币种严密分桶统计（绝不混币相加），内部分正股/期权与「守纪律 vs 破戒」对比。"""
    open_trades = [t for t in trades if t["status"] == "open"]
    closed_trades = [t for t in trades if t["status"] == "closed"]

    currencies = sorted({t["currency"] for t in trades})
    by_currency: Dict[str, Any] = {}
    for cur in currencies:
        c_open = [t for t in open_trades if t["currency"] == cur]
        c_closed = [t for t in closed_trades if t["currency"] == cur]
        c_stock = [t for t in c_closed if t["asset"] == "stock"]
        c_opt = [t for t in c_closed if is_option_asset(t["asset"])]
        c_followed = [t for t in c_closed if (t.get("review") or {}).get("followed_plan") is True]
        c_violated = [t for t in c_closed if (t.get("review") or {}).get("followed_plan") is False]

        by_reason: Dict[str, Any] = {}
        for rk, rlabel in VALID_CLOSE_REASONS.items():
            grp = [t for t in c_closed if (t.get("review") or {}).get("close_reason") == rk]
            if grp:
                by_reason[rk] = {
                    "label_zh": rlabel,
                    "count": len(grp),
                    "total_pnl": round(sum(float(t["position"]["realized_pnl"]) for t in grp), 2),
                }

        by_currency[cur] = {
            "open_count": len(c_open),
            "open_long_cost": round(
                sum(
                    float(t["position"]["remaining_qty"]) * float(t["position"]["avg_entry_price"]) * float(t["multiplier"])
                    for t in c_open
                    if t["direction"] == "long"
                ),
                2,
            ),
            "open_short_notional": round(
                sum(
                    float(t["position"]["remaining_qty"]) * float(t["position"]["avg_entry_price"]) * float(t["multiplier"])
                    for t in c_open
                    if t["direction"] == "short"
                ),
                2,
            ),
            "overall": _summarize_closed_group(c_closed),
            "by_asset": {
                "stock": _summarize_closed_group(c_stock),
                "option": _summarize_closed_group(c_opt),
            },
            "discipline_comparison": {
                "followed_plan": _summarize_closed_group(c_followed),
                "violated_plan": _summarize_closed_group(c_violated),
                "discipline_rate": (
                    round(len(c_followed) / float(len(c_closed)), 4) if c_closed else None
                ),
            },
            "by_close_reason": by_reason,
        }

    return {
        "total_open": len(open_trades),
        "total_closed": len(closed_trades),
        "by_currency": by_currency,
    }


def compute_stats(
    ledger: Dict[str, Any],
    from_date: Optional[str] = None,
    to_date: Optional[str] = None,
    scope: str = "split",
) -> Dict[str, Any]:
    """生成复盘统计报告（默认 live 与 backfill 严格分开，杜绝历史补录污染实时纪律统计）。"""
    if scope not in VALID_SCOPES:
        raise ValueError("scope 须为 {} 之一，收到: {!r}".format("/".join(VALID_SCOPES), scope))
    fd = parse_iso_date(from_date, default_today=False) if from_date else None
    td = parse_iso_date(to_date, default_today=False) if to_date else None
    if fd and td and td < fd:
        raise ValueError("结束日期 {} 不能早于开始日期 {}".format(td, fd))

    active = [t for t in ledger["trades"] if t["status"] in ("open", "closed")]
    if fd or td:
        filtered = []
        for t in active:
            ref_d = t["closed_date"] if t["status"] == "closed" else t["opened_date"]
            if fd and ref_d < fd:
                continue
            if td and ref_d > td:
                continue
            filtered.append(t)
        active = filtered

    live_trades = [t for t in active if not t.get("is_backfill")]
    backfill_trades = [t for t in active if t.get("is_backfill")]

    out: Dict[str, Any] = {
        "scope": scope,
        "date_filter": {"from": fd, "to": td},
        "void_count": sum(1 for t in ledger["trades"] if t["status"] == "void"),
        "note": (
            "所有盈亏按币种严格分开统计（绝不混币相加）；实时记录与历史补录分开统计防记忆偏差污染纪律率；"
            "日期筛选时已结案按平仓日、持仓中按开仓日过滤，开仓手续费按平仓比例摊销，做空收益率按名义本金/权利金口径计算。"
        ),
    }
    if scope == "live":
        out["live"] = _stats_bucket(live_trades)
    elif scope == "backfill":
        out["backfill"] = _stats_bucket(backfill_trades)
    elif scope == "all":
        out["combined_all"] = _stats_bucket(active)
        out["live"] = _stats_bucket(live_trades)
        out["backfill"] = _stats_bucket(backfill_trades)
    else:
        out["live"] = _stats_bucket(live_trades)
        out["backfill"] = _stats_bucket(backfill_trades)
    return out
