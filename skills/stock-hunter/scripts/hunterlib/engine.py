"""计算引擎：指标、形态、标注。只做计算，不联网、不读写文件。

所有阈值都从 rules（rules.json 的内容）读取，这里不写死任何规则数字。
日线 bars 的格式：按日期升序的列表，每项 {date, open, high, low, close, volume}。
"""

from typing import Any, Dict, List, Optional, Tuple

Bars = List[Dict[str, Any]]

# 形态的天数是形态定义本身的一部分，体现在规则字段名里（drop_1d_pct、drop_3d_pct、drop_10d_pct），
# 输出字段也按这些天数命名。改天数属于改形态定义，需要同时改这里和规则字段名。
V2_WINDOW_DAYS = 10
# 判断"突然跌 / 长期走弱"时往前看几天：就是形态里最长的那个时间段（急跌型 3 天，v2 型 10 天）
PATTERN_LOOKBACK = {"sharp_drop": 3, "v2": V2_WINDOW_DAYS}


# ---------- 基础指标 ----------

def pct_change(closes: List[float], days: int) -> Optional[float]:
    """最近 days 个交易日的累计涨跌幅（百分比）。"""
    if days <= 0 or len(closes) <= days:
        return None
    prev = closes[-(days + 1)]
    if prev <= 0:
        return None
    return (closes[-1] / prev - 1.0) * 100.0


def sma(values: List[float], period: int) -> Optional[float]:
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / float(period)


def rsi_wilder(closes: List[float], period: int) -> Optional[float]:
    """Wilder 平滑 RSI（与旧扫描程序口径一致）。"""
    if period <= 0 or len(closes) <= period:
        return None
    gains = losses = 0.0
    for i in range(1, period + 1):
        delta = closes[i] - closes[i - 1]
        if delta > 0:
            gains += delta
        elif delta < 0:
            losses -= delta
    avg_gain, avg_loss = gains / period, losses / period
    for i in range(period + 1, len(closes)):
        delta = closes[i] - closes[i - 1]
        avg_gain = (avg_gain * (period - 1) + max(delta, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-delta, 0.0)) / period
    if avg_loss == 0.0:
        return 50.0 if avg_gain == 0.0 else 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def volume_ratio(volumes: List[float], avg_days: int) -> Optional[float]:
    """当天成交量 ÷ 之前 avg_days 天平均（不含当天）。"""
    if len(volumes) < avg_days + 1:
        return None
    base = sum(volumes[-(avg_days + 1):-1]) / float(avg_days)
    return volumes[-1] / base if base > 0 else 0.0


def avg_dollar_volume(bars: Bars, days: int) -> Optional[float]:
    if len(bars) < days:
        return None
    return sum(b["close"] * b["volume"] for b in bars[-days:]) / float(days)


# ---------- 单只股票的全部数值（体检和扫描共用） ----------

def measure(ticker: str, bars: Bars, rules: Dict[str, Any]) -> Dict[str, Any]:
    """算出一只股票当前的全部数值，不论是否命中形态。"""
    out: Dict[str, Any] = {"ticker": ticker, "bars": len(bars)}
    if not bars:
        out["status"] = "no_data"
        return out
    out["data_date"] = bars[-1]["date"]
    if len(bars) < rules["min_history_days"]:
        out["status"] = "insufficient_history"
        return out

    q, sd, v2 = rules["quality"], rules["patterns"]["sharp_drop"], rules["patterns"]["v2"]
    closes = [b["close"] for b in bars]
    volumes = [b["volume"] for b in bars]
    window = bars[-rules["trend"]["high_window_days"]:]
    low_52w = min(b["low"] for b in window)
    high_52w = max(b["high"] for b in window)
    ma = sma(closes, rules["trend"]["ma_days"])
    adv = avg_dollar_volume(bars, q["avg_dollar_volume_days"])

    out.update({
        "status": "ok",
        "close": closes[-1],
        "change_1d_pct": pct_change(closes, 1),
        "change_3d_pct": pct_change(closes, 3),
        "change_10d_pct": pct_change(closes, V2_WINDOW_DAYS),
        "rsi14": rsi_wilder(closes, v2["rsi_period"]),
        "volume_ratio": volume_ratio(volumes, sd["volume_avg_days"]),
        "avg_dollar_volume": adv,
        "pct_above_52w_low": (closes[-1] - low_52w) / low_52w * 100.0 if low_52w > 0 else None,
        "pct_below_52w_high": (high_52w - closes[-1]) / high_52w * 100.0 if high_52w > 0 else None,
        "above_200ma": bool(ma is not None and closes[-1] > ma),
    })
    fails = []
    if closes[-1] < q["min_close"]:
        fails.append("price")
    if adv is None or adv < q["min_avg_dollar_volume"]:
        fails.append("dollar_volume")
    out["quality_ok"] = not fails
    out["quality_fails"] = fails
    return out


# ---------- 形态 ----------

def sharp_drop_window(m: Dict[str, Any], rules: Dict[str, Any]) -> Optional[int]:
    """急跌型命中时返回触发的时间段（1 或 3 天），否则 None。"""
    sd = rules["patterns"]["sharp_drop"]
    if m.get("volume_ratio") is None or m["volume_ratio"] < sd["min_volume_ratio"]:
        return None
    if m.get("change_1d_pct") is not None and m["change_1d_pct"] <= sd["drop_1d_pct"]:
        return 1
    if m.get("change_3d_pct") is not None and m["change_3d_pct"] <= sd["drop_3d_pct"]:
        return 3
    return None


def is_sharp_drop(m: Dict[str, Any], rules: Dict[str, Any]) -> bool:
    return sharp_drop_window(m, rules) is not None


def is_v2(m: Dict[str, Any], rules: Dict[str, Any]) -> bool:
    v2 = rules["patterns"]["v2"]
    d10, rsi = m.get("change_10d_pct"), m.get("rsi14")
    if d10 is None or rsi is None:
        return False
    return d10 < v2["drop_10d_pct"] and v2["rsi_min"] <= rsi <= v2["rsi_max"]


# ---------- 标注 ----------

def classify_trend(bars: Bars, lookback: int, rules: Dict[str, Any]) -> Dict[str, Any]:
    """看下跌开始前那天：在长期平均价之上算突然跌，否则算长期走弱。"""
    tr = rules["trend"]
    idx = len(bars) - 1 - lookback
    result: Dict[str, Any] = {"lookback_days": lookback}
    if idx + 1 < tr["ma_days"]:
        result.update({"label": "unknown", "above_ma_before_drop": None,
                       "pct_below_high_before_drop": None})
    else:
        closes = [b["close"] for b in bars[: idx + 1]]
        ma = sum(closes[-tr["ma_days"]:]) / float(tr["ma_days"])
        high = max(b["high"] for b in bars[max(0, idx - tr["high_window_days"] + 1): idx + 1])
        above = closes[-1] > ma
        result.update({
            "label": "sudden" if above else "long_term",
            "above_ma_before_drop": above,
            "pct_below_high_before_drop": (high - closes[-1]) / high * 100.0 if high > 0 else None,
        })
    result["label_zh"] = tr["labels_zh"][result["label"]]
    return result


def classify_relative(stock_chg: Optional[float], sector_chg: Optional[float],
                      bench_chg: Optional[float], rules: Dict[str, Any]) -> Dict[str, Any]:
    """拿行业（缺行业时用大盘）的跌幅和个股跌幅比，判断被拖累、混合还是自己跌。"""
    rel = rules["relative"]
    out: Dict[str, Any] = {
        "stock_change_pct": stock_chg,
        "sector_change_pct": sector_chg,
        "benchmark_change_pct": bench_chg,
        "vs_sector_pct": None if stock_chg is None or sector_chg is None else stock_chg - sector_chg,
        "vs_benchmark_pct": None if stock_chg is None or bench_chg is None else stock_chg - bench_chg,
        "basis": None,
        "share": None,
    }
    ref, basis = (sector_chg, "sector") if sector_chg is not None else (bench_chg, "benchmark")
    if stock_chg is None or stock_chg >= 0 or ref is None:
        label = "unknown"
    else:
        share = ref / stock_chg
        out["basis"], out["share"] = basis, share
        if share >= rel["dragged_min_share"]:
            label = "dragged"
        elif share < rel["own_max_share"]:
            label = "own"
        else:
            label = "mixed"
    out["label"] = label
    out["label_zh"] = rel["labels_zh"][label]
    return out


def window_change_on_date(bars: Optional[Bars], date: str, days: int) -> Optional[float]:
    """参照序列（大盘、行业）在同一天、同样天数里的涨跌幅；对不上日期就返回 None。"""
    if not bars:
        return None
    for idx in range(len(bars) - 1, -1, -1):
        if bars[idx]["date"] == date:
            if idx - days < 0 or bars[idx - days]["close"] <= 0:
                return None
            return (bars[idx]["close"] / bars[idx - days]["close"] - 1.0) * 100.0
        if bars[idx]["date"] < date:
            return None
    return None


def vix_label(value: Optional[float], rules: Dict[str, Any]) -> str:
    v = rules["vix"]
    if value is None:
        return "unknown"
    if value >= v["panic_at_or_above"]:
        return "panic"
    if value >= v["tense_at_or_above"]:
        return "tense"
    return "calm"


def is_selloff_day(bench_1d: Optional[float], n_candidates: int, rules: Dict[str, Any]) -> bool:
    ms = rules["market_selloff"]
    hit_drop = bench_1d is not None and bench_1d <= ms["benchmark_drop_1d_pct"]
    return hit_drop or n_candidates >= ms["min_candidates"]


# ---------- 分档、排序与疑似拆股检查 ----------

def pattern_key(patterns: List[str]) -> str:
    """形态列表归一化为唯一键：sharp_drop、v2 或 sharp_drop+v2。"""
    ordered = [p for p in ("sharp_drop", "v2") if p in patterns]
    return "+".join(ordered)


def classify_tier(patterns: List[str], rules: Dict[str, Any]) -> Tuple[str, str, bool, int, int]:
    """按规则文件把候选归入重点档或参考档，返回 (tier, tier_zh, allows_deep_check, tier_rank, pattern_rank)。"""
    pkey = pattern_key(patterns)
    tiers = rules["triage"]["tiers"]
    # 细查档（重点档）排在前面，其次按配置顺序
    ordered_tiers = sorted(tiers.items(), key=lambda kv: (0 if kv[1]["deep_check"] else 1))
    for t_idx, (t_key, cfg) in enumerate(ordered_tiers):
        if pkey in cfg["pattern_order"]:
            return t_key, cfg["name_zh"], bool(cfg["deep_check"]), t_idx, cfg["pattern_order"].index(pkey)
    return "reference", tiers["reference"]["name_zh"], False, len(ordered_tiers), 999


def rank_candidates(candidates: List[Dict[str, Any]], rules: Dict[str, Any]) -> List[Dict[str, Any]]:
    """按两档推送与细查优先级排好顺序，并标明 tier、tier_zh、triage_rank、deep_check。"""
    tri = rules["triage"]
    rel_priority = {label: i for i, label in enumerate(tri["priority"])}
    max_deep = tri["max_deep_checks"]

    decorated = []
    for cand in candidates:
        item = dict(cand)
        pkey = pattern_key(item.get("patterns") or [])
        tier, tier_zh, allows_deep, t_idx, p_idx = classify_tier(item.get("patterns") or [], rules)
        rel = item.get("relative") or {}
        rel_idx = rel_priority.get(rel.get("label"), len(rel_priority))
        chg = rel.get("stock_change_pct")
        sort_chg = chg if chg is not None else 0.0
        item["pattern_key"] = pkey
        item["tier"] = tier
        item["tier_zh"] = tier_zh
        decorated.append(((t_idx, p_idx, rel_idx, sort_chg, item.get("ticker", "")), allows_deep, item))

    decorated.sort(key=lambda x: x[0])
    out: List[Dict[str, Any]] = []
    deep_count = 0
    for rank, (_, allows_deep, item) in enumerate(decorated, 1):
        do_deep = allows_deep and deep_count < max_deep
        if do_deep:
            deep_count += 1
        item["triage_rank"] = rank
        item["deep_check"] = do_deep
        out.append(item)
    return out


def detect_split_suspect(bars: Bars, lookback_days: int, rules: Dict[str, Any]) -> Tuple[bool, str]:
    """检查触发窗口内是否有单日或隔夜跌幅接近常见拆股比例（防止拆股记录晚一天出现造出假候选）。"""
    sp = rules["split_suspect"]
    tol = float(sp["tolerance_pct"])
    ratios = sp["ratios"]
    if len(bars) < 2 or lookback_days <= 0:
        return False, ""

    start = max(1, len(bars) - lookback_days)
    # 从最近一天往前检查，优先报告最近一次可疑跳空
    for idx in range(len(bars) - 1, start - 1, -1):
        prev_close = bars[idx - 1].get("close") or 0.0
        if prev_close <= 0:
            continue
        checks = []
        close_px = bars[idx].get("close")
        open_px = bars[idx].get("open")
        if close_px is not None and close_px > 0:
            checks.append(("单日", (1.0 - close_px / prev_close) * 100.0))
        if open_px is not None and open_px > 0:
            checks.append(("隔夜开盘", (1.0 - open_px / prev_close) * 100.0))

        best = None
        for kind, drop_pct in checks:
            if drop_pct <= 0:
                continue
            for r in ratios:
                diff = abs(drop_pct - float(r["drop_pct"]))
                if diff <= tol and (best is None or diff < best[0]):
                    best = (diff, kind, drop_pct, r)
        if best is not None:
            _, kind, drop_pct, r = best
            reason = "{} {}跌 {:.1f}%（接近 {} 的 {:g}%），请先核实是否刚发生拆股、数据尚未调整".format(
                bars[idx]["date"], kind, drop_pct, r["label_zh"], r["drop_pct"])
            return True, reason
    return False, ""


# ---------- 合起来：评估一只股票是否为候选 ----------

def evaluate(ticker: str, bars: Bars, rules: Dict[str, Any],
             benchmark_bars: Optional[Bars] = None,
             sector_bars: Optional[Bars] = None) -> Optional[Dict[str, Any]]:
    """命中任一形态且过了质量门槛就返回候选（带全部标注），否则返回 None。"""
    m = measure(ticker, bars, rules)
    if m["status"] != "ok" or not m["quality_ok"]:
        return None
    sd_window = sharp_drop_window(m, rules)
    patterns = []
    if sd_window is not None:
        patterns.append("sharp_drop")
    if is_v2(m, rules):
        patterns.append("v2")
    if not patterns:
        return None

    lookback = max(PATTERN_LOOKBACK[p] for p in patterns)
    rel_window = sd_window if sd_window is not None else V2_WINDOW_DAYS
    closes = [b["close"] for b in bars]
    stock_chg = pct_change(closes, rel_window)
    relative = classify_relative(
        stock_chg,
        window_change_on_date(sector_bars, m["data_date"], rel_window),
        window_change_on_date(benchmark_bars, m["data_date"], rel_window),
        rules,
    )
    relative["window_days"] = rel_window
    needs_verify, verify_reason = detect_split_suspect(bars, lookback, rules)

    m.update({
        "patterns": patterns,
        "pattern_key": pattern_key(patterns),
        "pattern_names_zh": [rules["patterns"][p]["name_zh"] for p in patterns],
        "trend": classify_trend(bars, lookback, rules),
        "relative": relative,
        "needs_verification": needs_verify,
        "verify_reason_zh": verify_reason,
    })
    return m


# ---------- 单只体检明细（每条规则当前值、门槛与离触发差多少） ----------

def _fmt_vol_money(val: float, avoid_equal: Optional[float] = None) -> str:
    if val >= 1e8:
        base = "${:.2f} 亿".format(val / 1e8)
        if avoid_equal is not None and base == "${:.2f} 亿".format(avoid_equal / 1e8):
            return "${:.3f} 亿".format(val / 1e8)
        return base
    if val >= 1e4:
        base = "${:.0f} 万".format(val / 1e4)
        if avoid_equal is not None and base == "${:.0f} 万".format(avoid_equal / 1e4):
            for p in (1, 2, 3):
                cand = "${:.{p}f} 万".format(val / 1e4, p=p)
                if cand != "${:.{p}f} 万".format(avoid_equal / 1e4, p=p):
                    return cand
        return base
    return "${:.0f}".format(val)


def _fmt_pos_gap(gap: float, default_places: int = 1) -> str:
    """格式化非零正差距，防止紧贴门槛时四舍五入显示成 0.0 / 0.00。"""
    if gap <= 0:
        return "0"
    for p in range(default_places, 4):
        if gap >= 0.5 * (10 ** (-p)):
            return "{:.{p}f}".format(gap, p=p)
    return "不到 0.001"


def _fmt_val_near(val: float, threshold: float, default_places: int = 2, signed: bool = False) -> str:
    """未达标当前值格式化：若按默认小数位四舍五入后与门槛字面相同，自动加位避免自相矛盾。"""
    sign = "+" if signed else ""
    for p in range(default_places, 5):
        s_val = ("{:" + sign + "." + str(p) + "f}").format(val)
        s_thr = ("{:" + sign + "." + str(p) + "f}").format(threshold)
        if s_val != s_thr:
            return s_val
    return ("{:" + sign + ".4f}").format(val)


def diagnose(ticker: str, bars: Bars, rules: Dict[str, Any],
             benchmark_bars: Optional[Bars] = None,
             sector_bars: Optional[Bars] = None) -> Dict[str, Any]:
    """单只股票全量体检：无论是否命中，都逐条列出当前值、门槛和离触发还差多少。"""
    m = measure(ticker, bars, rules)
    m.setdefault("data_date", None)
    min_hist = rules["min_history_days"]
    hist_ok = len(bars) >= min_hist
    hist_check = {
        "passed": hist_ok,
        "current": len(bars),
        "threshold": min_hist,
        "gap_days": 0 if hist_ok else min_hist - len(bars),
        "detail_zh": "已有 {} 个交易日，满足至少 {} 天要求".format(len(bars), min_hist) if hist_ok
        else "只有 {} 个交易日，还差 {} 天，需至少 {} 天".format(len(bars), min_hist - len(bars), min_hist),
    }
    if m["status"] != "ok":
        return dict(m, is_candidate=False, patterns=[], pattern_key="", pattern_names_zh=[],
                    tier=None, tier_zh=None, trend=None, relative=None,
                    needs_verification=False, verify_reason_zh="",
                    checks={"history": hist_check})

    q, sd, v2 = rules["quality"], rules["patterns"]["sharp_drop"], rules["patterns"]["v2"]
    close = m["close"]
    adv = m["avg_dollar_volume"]
    d1, d3, d10 = m["change_1d_pct"], m["change_3d_pct"], m["change_10d_pct"]
    vr, rsi = m["volume_ratio"], m["rsi14"]

    # 1) 质量门槛
    price_ok = close >= q["min_close"]
    price_gap = 0.0 if price_ok else q["min_close"] - close
    price_gap_txt = _fmt_pos_gap(price_gap, 2)
    price_gap_zh = "差不到 $0.001" if price_gap_txt.startswith("不到") else "差 $" + price_gap_txt
    price_check = {
        "passed": price_ok,
        "current": close,
        "threshold": q["min_close"],
        "gap": price_gap,
        "detail_zh": "收盘 ${:.2f}（达标，门槛 >= ${:g}）".format(close, q["min_close"]) if price_ok
        else "收盘 ${}，低于 ${:g} 门槛（{}）".format(
            _fmt_val_near(close, q["min_close"], 2), q["min_close"], price_gap_zh),
    }
    adv_ok = adv is not None and adv >= q["min_avg_dollar_volume"]
    adv_gap = None if adv is None else (0.0 if adv_ok else q["min_avg_dollar_volume"] - adv)
    adv_check = {
        "passed": adv_ok,
        "current": adv,
        "threshold": q["min_avg_dollar_volume"],
        "gap": adv_gap,
        "detail_zh": (
            "{} 日日均成交额 {}（达标，门槛 >= {}）".format(
                q["avg_dollar_volume_days"], _fmt_vol_money(adv), _fmt_vol_money(q["min_avg_dollar_volume"]))
            if adv_ok else (
                "日均成交额不足 {}（当前 {}，还差 {}）".format(
                    _fmt_vol_money(q["min_avg_dollar_volume"]),
                    _fmt_vol_money(adv, avoid_equal=q["min_avg_dollar_volume"]),
                    _fmt_vol_money(adv_gap))
                if adv is not None and adv_gap is not None
                else "日均成交额不足 {}（无法计算）".format(_fmt_vol_money(q["min_avg_dollar_volume"]))
            )
        ),
    }
    quality_check = {"passed": m["quality_ok"], "price": price_check, "dollar_volume": adv_check}

    # 2) 急跌型
    d1_ok = d1 is not None and d1 <= sd["drop_1d_pct"]
    d1_gap = None if d1 is None else (0.0 if d1_ok else d1 - sd["drop_1d_pct"])
    d1_check = {
        "passed": d1_ok,
        "current": d1,
        "threshold": sd["drop_1d_pct"],
        "gap_pct_points": d1_gap,
        "detail_zh": "1 日 {:+.2f}%（达标，门槛 <= {:g}%）".format(d1, sd["drop_1d_pct"]) if d1_ok
        else ("1 日 {}%，需跌 {:g}% 以上（还差 {} 个百分点）".format(
            _fmt_val_near(d1, sd["drop_1d_pct"], 2, signed=True), abs(sd["drop_1d_pct"]),
            _fmt_pos_gap(d1_gap, 1)) if d1 is not None else "1 日涨跌无法计算"),
    }
    d3_ok = d3 is not None and d3 <= sd["drop_3d_pct"]
    d3_gap = None if d3 is None else (0.0 if d3_ok else d3 - sd["drop_3d_pct"])
    d3_check = {
        "passed": d3_ok,
        "current": d3,
        "threshold": sd["drop_3d_pct"],
        "gap_pct_points": d3_gap,
        "detail_zh": "3 日 {:+.2f}%（达标，门槛 <= {:g}%）".format(d3, sd["drop_3d_pct"]) if d3_ok
        else ("3 日 {}%，需跌 {:g}% 以上（还差 {} 个百分点）".format(
            _fmt_val_near(d3, sd["drop_3d_pct"], 2, signed=True), abs(sd["drop_3d_pct"]),
            _fmt_pos_gap(d3_gap, 1)) if d3 is not None else "3 日涨跌无法计算"),
    }
    vr_ok = vr is not None and vr >= sd["min_volume_ratio"]
    vr_gap = None if vr is None else (0.0 if vr_ok else sd["min_volume_ratio"] - vr)
    vr_check = {
        "passed": vr_ok,
        "current": vr,
        "threshold": sd["min_volume_ratio"],
        "gap": vr_gap,
        "detail_zh": "成交量 {:.2f} 倍（达标，门槛 >= {:g} 倍）".format(vr, sd["min_volume_ratio"]) if vr_ok
        else ("成交量 {} 倍，需达到 {:g} 倍（还差 {} 倍）".format(
            _fmt_val_near(vr, sd["min_volume_ratio"], 2), sd["min_volume_ratio"],
            _fmt_pos_gap(vr_gap, 2)) if vr is not None else "成交量倍数无法计算"),
    }
    sd_win = sharp_drop_window(m, rules)
    sd_check = {
        "name_zh": sd["name_zh"],
        "passed": sd_win is not None,
        "trigger_window_days": sd_win,
        "drop_1d": d1_check,
        "drop_3d": d3_check,
        "volume_ratio": vr_check,
    }

    # 3) v2 型（严格 < -10% 且 RSI 在 [25, 40]）
    d10_ok = d10 is not None and d10 < v2["drop_10d_pct"]
    d10_gap = None if d10 is None else (0.0 if d10_ok else d10 - v2["drop_10d_pct"])
    if d10 is None:
        d10_detail = "10 日涨跌无法计算"
    elif d10_ok:
        d10_detail = "10 日 {:+.2f}%（达标，门槛跌超 {:g}%）".format(d10, abs(v2["drop_10d_pct"]))
    elif abs(d10 - v2["drop_10d_pct"]) < 1e-6:
        d10_detail = "10 日正好 {:+.2f}%，规则要求跌超 {:g}%（正好不算）".format(d10, abs(v2["drop_10d_pct"]))
    else:
        d10_detail = "10 日 {}%，需跌超 {:g}%（还差 {} 个百分点）".format(
            _fmt_val_near(d10, v2["drop_10d_pct"], 2, signed=True), abs(v2["drop_10d_pct"]),
            _fmt_pos_gap(d10_gap, 1))
    d10_check = {
        "passed": d10_ok,
        "current": d10,
        "threshold": v2["drop_10d_pct"],
        "gap_pct_points": d10_gap,
        "detail_zh": d10_detail,
    }
    if rsi is None:
        rsi_zone, rsi_ok, rsi_gap = "unknown", False, None
        rsi_detail = "RSI 无法计算"
    elif v2["rsi_min"] <= rsi <= v2["rsi_max"]:
        rsi_zone, rsi_ok, rsi_gap = "in_range", True, 0.0
        rsi_detail = "RSI {:.1f}（达标，在 {:g}–{:g} 之间）".format(rsi, v2["rsi_min"], v2["rsi_max"])
    elif rsi > v2["rsi_max"]:
        rsi_zone, rsi_ok, rsi_gap = "above", False, rsi - v2["rsi_max"]
        rsi_detail = "RSI {} 偏高，需降到 {:g}–{:g} 之间（高出 {} 点）".format(
            _fmt_val_near(rsi, v2["rsi_max"], 1), v2["rsi_min"], v2["rsi_max"], _fmt_pos_gap(rsi_gap, 1))
    else:
        rsi_zone, rsi_ok, rsi_gap = "below", False, v2["rsi_min"] - rsi
        rsi_detail = "RSI {} 已过冷（低于 {:g}），需回升 {} 点进入 {:g}–{:g}".format(
            _fmt_val_near(rsi, v2["rsi_min"], 1), v2["rsi_min"], _fmt_pos_gap(rsi_gap, 1),
            v2["rsi_min"], v2["rsi_max"])
    rsi_check = {
        "passed": rsi_ok,
        "current": rsi,
        "min": v2["rsi_min"],
        "max": v2["rsi_max"],
        "zone": rsi_zone,
        "gap": rsi_gap,
        "detail_zh": rsi_detail,
    }
    v2_ok = is_v2(m, rules)
    v2_check = {
        "name_zh": v2["name_zh"],
        "passed": v2_ok,
        "drop_10d": d10_check,
        "rsi": rsi_check,
    }

    cand = evaluate(ticker, bars, rules, benchmark_bars=benchmark_bars, sector_bars=sector_bars)
    out = dict(m)
    out["checks"] = {
        "history": hist_check,
        "quality": quality_check,
        "sharp_drop": sd_check,
        "v2": v2_check,
    }
    if cand is not None:
        tier, tier_zh, _, _, _ = classify_tier(cand["patterns"], rules)
        out.update({
            "is_candidate": True,
            "patterns": cand["patterns"],
            "pattern_key": cand["pattern_key"],
            "pattern_names_zh": cand["pattern_names_zh"],
            "tier": tier,
            "tier_zh": tier_zh,
            "trend": cand["trend"],
            "relative": cand["relative"],
            "needs_verification": cand["needs_verification"],
            "verify_reason_zh": cand["verify_reason_zh"],
        })
    else:
        ref_rel = classify_relative(
            d1,
            window_change_on_date(sector_bars, m["data_date"], 1),
            window_change_on_date(benchmark_bars, m["data_date"], 1),
            rules,
        )
        ref_rel["window_days"] = 1
        out.update({
            "is_candidate": False,
            "patterns": [],
            "pattern_key": "",
            "pattern_names_zh": [],
            "tier": None,
            "tier_zh": None,
            "trend": classify_trend(bars, V2_WINDOW_DAYS, rules),
            "relative": ref_rel,
            "needs_verification": False,
            "verify_reason_zh": "",
        })
    return out
