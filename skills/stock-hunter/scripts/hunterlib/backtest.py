"""历史验证：如果过去每天都按这套规则挑股票，次日开盘买入、拿 5/10/20 个交易日，结果会怎样。

判断"哪天出信号"完全复用 engine 里的形态和标注函数，保证和每天扫描是同一套规则
（tests/test_backtest.py 里有逐日对照）。为了快，指标按时间顺序一次算完整条序列。
"""

import json
import math
import os
import statistics
import tempfile
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import data, engine
from .rules import horizons_text, regime_label_zh

Bars = List[Dict[str, Any]]


# ---------- 指标序列（和 engine.measure 逐日一致） ----------

def indicator_series(bars: Bars, rules: Dict[str, Any]) -> Dict[str, List[Optional[float]]]:
    n = len(bars)
    closes = [b["close"] for b in bars]
    volumes = [b["volume"] for b in bars]
    period = rules["patterns"]["v2"]["rsi_period"]
    vdays = rules["patterns"]["sharp_drop"]["volume_avg_days"]
    adays = rules["quality"]["avg_dollar_volume_days"]

    def chg(days):
        return [None if i < days else (closes[i] / closes[i - days] - 1.0) * 100.0 for i in range(n)]

    rsi: List[Optional[float]] = [None] * n
    if n > period:
        gains = losses = 0.0
        for i in range(1, period + 1):
            delta = closes[i] - closes[i - 1]
            if delta > 0:
                gains += delta
            elif delta < 0:
                losses -= delta
        avg_gain, avg_loss = gains / period, losses / period
        for i in range(period, n):
            if i > period:
                delta = closes[i] - closes[i - 1]
                avg_gain = (avg_gain * (period - 1) + max(delta, 0.0)) / period
                avg_loss = (avg_loss * (period - 1) + max(-delta, 0.0)) / period
            if avg_loss == 0.0:
                rsi[i] = 50.0 if avg_gain == 0.0 else 100.0
            else:
                rsi[i] = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    vol_ratio: List[Optional[float]] = [None] * n
    adv: List[Optional[float]] = [None] * n
    for i in range(n):
        if i >= vdays:
            base = sum(volumes[i - vdays:i]) / float(vdays)
            vol_ratio[i] = volumes[i] / base if base > 0 else 0.0
        if i + 1 >= adays:
            adv[i] = sum(b["close"] * b["volume"] for b in bars[i + 1 - adays:i + 1]) / float(adays)

    return {"close": closes, "change_1d_pct": chg(1), "change_3d_pct": chg(3),
            "change_10d_pct": chg(engine.V2_WINDOW_DAYS), "rsi14": rsi,
            "volume_ratio": vol_ratio, "avg_dollar_volume": adv}


def _date_index(bars: Optional[Bars]) -> Dict[str, int]:
    return {b["date"]: k for k, b in enumerate(bars or [])}


def _ref_change(ref: Optional[Bars], idx_map: Dict[str, int], d: str, days: int) -> Optional[float]:
    k = idx_map.get(d)
    if ref is None or k is None or k - days < 0:
        return None
    return (ref[k]["close"] / ref[k - days]["close"] - 1.0) * 100.0


# ---------- 找信号 ----------

def find_signals(bars: Bars, rules: Dict[str, Any], bench: Optional[Bars], sector: Optional[Bars],
                 dedupe_days: Optional[int] = None) -> List[Dict[str, Any]]:
    """逐日判断；同一只股票触发后 dedupe_days 个交易日内不重复计入。"""
    dedupe = rules["backtest"]["dedupe_days"] if dedupe_days is None else dedupe_days
    q = rules["quality"]
    s = indicator_series(bars, rules)
    bench_idx, sector_idx = _date_index(bench), _date_index(sector)
    out: List[Dict[str, Any]] = []
    last_i: Optional[int] = None
    for i in range(rules["min_history_days"] - 1, len(bars)):
        if s["close"][i] < q["min_close"] or s["avg_dollar_volume"][i] is None \
                or s["avg_dollar_volume"][i] < q["min_avg_dollar_volume"]:
            continue
        m = {k: s[k][i] for k in ("change_1d_pct", "change_3d_pct", "change_10d_pct", "rsi14", "volume_ratio")}
        sd_window = engine.sharp_drop_window(m, rules)
        patterns = (["sharp_drop"] if sd_window is not None else []) + (["v2"] if engine.is_v2(m, rules) else [])
        if not patterns:
            continue
        if last_i is not None and i - last_i <= dedupe:
            continue
        last_i = i
        lookback = max(engine.PATTERN_LOOKBACK[p] for p in patterns)
        trend = engine.classify_trend(bars[: i + 1], lookback, rules)
        w = sd_window if sd_window is not None else engine.V2_WINDOW_DAYS
        d = bars[i]["date"]
        rel = engine.classify_relative(
            engine.pct_change(s["close"][: i + 1], w),
            _ref_change(sector, sector_idx, d, w), _ref_change(bench, bench_idx, d, w), rules)
        out.append({"i": i, "date": d, "patterns": patterns, "trend": trend["label"],
                    "relative": rel["label"], "metrics": m})
    return out


# ---------- 结果 ----------

def outcomes(sig: Dict[str, Any], bars: Bars, bench: Optional[Bars], rules: Dict[str, Any],
             bench_idx: Optional[Dict[str, int]] = None) -> Dict[int, Dict[str, Any]]:
    """下一个交易日（次日）开盘买入，买入当天算第 1 天，在第 h 个交易日收盘时看涨跌；没到期的为 None。
    大盘按同样的日期（个股的买入日、卖出日）对齐，日期对不上就不比。"""
    i, n = sig["i"], len(bars)
    if bench and bench_idx is None:
        bench_idx = _date_index(bench)
    out = {}
    for h in rules["track"]["horizons_days"]:
        ret = bret = None
        if i + h < n and bars[i + 1]["open"] > 0:
            ret = bars[i + h]["close"] / bars[i + 1]["open"] - 1.0
            if bench:
                kb, ks = bench_idx.get(bars[i + 1]["date"]), bench_idx.get(bars[i + h]["date"])
                if kb is not None and ks is not None and bench[kb]["open"] > 0:
                    bret = bench[ks]["close"] / bench[kb]["open"] - 1.0
        out[h] = {"ret": ret, "bench_ret": bret}
    return out


def add_to_baseline(acc: Dict[int, Dict[str, List[float]]], bars: Bars, horizons: List[int],
                    since: Optional[str] = None) -> None:
    """把一只股票并进"同一天随便买一只标普股票"的累计里（逐只累加，不必把所有股票同时放在内存里）。"""
    n = len(bars)
    for k in range(n - 1):
        d = bars[k]["date"]
        if (since and d < since) or bars[k + 1]["open"] <= 0:
            continue
        for h in horizons:
            if k + h < n:
                tot = acc[h].setdefault(d, [0.0, 0])
                tot[0] += bars[k + h]["close"] / bars[k + 1]["open"] - 1.0
                tot[1] += 1


def universe_baseline(price_map: Dict[str, Bars], horizons: List[int]) -> Dict[int, Dict[str, float]]:
    acc: Dict[int, Dict[str, List[float]]] = {h: {} for h in horizons}
    for bars in price_map.values():
        add_to_baseline(acc, bars, horizons)
    return {h: {d: s / c for d, (s, c) in acc[h].items()} for h in horizons}


def regime(bench: Bars, k: int, rules: Dict[str, Any]) -> str:
    bt = rules["backtest"]
    window = [b["close"] for b in bench[max(0, k - bt["regime_window_days"] + 1): k + 1]]
    dd = (1.0 - bench[k]["close"] / max(window)) * 100.0
    if dd >= bt["regime_bear_pct"]:
        return "bear"
    if dd >= bt["regime_correction_pct"]:
        return "correction"
    return "normal"


def bear_segments(bench: Bars, rules: Dict[str, Any], since: Optional[str] = None) -> List[List[str]]:
    """大盘离一年高点跌到熊市线以下的时期，按出现顺序列出 [开始日, 结束日]。
    大盘在熊市线附近来回穿时会碎成很多小段，相隔不超过 bear_merge_gap_days 个交易日的合并成一段。"""
    merge_gap = rules["backtest"]["bear_merge_gap_days"]
    segs: List[List[Any]] = []
    for k, b in enumerate(bench):
        if since and b["date"] < since:
            continue
        if regime(bench, k, rules) == "bear":
            if segs and k - segs[-1][2] <= merge_gap:
                segs[-1][1], segs[-1][2] = b["date"], k
            else:
                segs.append([b["date"], b["date"], k])
    return [[a, z] for a, z, _ in segs]


def stats(values: List[float]) -> Dict[str, Any]:
    v = sorted(x for x in values if x is not None)
    if not v:
        return {"count": 0}
    return {"count": len(v), "mean": sum(v) / len(v), "median": statistics.median(v),
            "win_rate": sum(1 for x in v if x > 0) / len(v),
            "p10": v[max(0, int(len(v) * 0.1) - 1)] if len(v) >= 10 else v[0],
            "worst": v[0], "best": v[-1]}


def summarize(rows: List[Dict[str, Any]], h: int) -> Dict[str, Any]:
    rets = [r["out"][h]["ret"] for r in rows if r["out"][h]["ret"] is not None]
    st = stats(rets)
    vs_bench = [r["out"][h]["ret"] - r["out"][h]["bench_ret"] for r in rows
                if r["out"][h]["ret"] is not None and r["out"][h]["bench_ret"] is not None]
    vs_base = [r["out"][h]["ret"] - r["out"][h]["base_ret"] for r in rows
               if r["out"][h]["ret"] is not None and r["out"][h].get("base_ret") is not None]
    bench_rets = [r["out"][h]["bench_ret"] for r in rows
                  if r["out"][h]["ret"] is not None and r["out"][h]["bench_ret"] is not None]
    st["signals"] = len(rows)
    st["bench_mean"] = sum(bench_rets) / len(bench_rets) if bench_rets else None
    st["excess_vs_bench"] = sum(vs_bench) / len(vs_bench) if vs_bench else None
    st["beat_bench_rate"] = sum(1 for x in vs_bench if x > 0) / len(vs_bench) if vs_bench else None
    st["excess_vs_universe"] = sum(vs_base) / len(vs_base) if vs_base else None
    return st


# ---------- 整体运行 ----------

def run_backtest(home: Path, rules: Dict[str, Any], folder: str = "history",
                 years: Optional[float] = None, warnings: Optional[List[str]] = None) -> Dict[str, Any]:
    if years is not None:
        if isinstance(years, bool) or not isinstance(years, (int, float)) or not math.isfinite(years) or years <= 0:
            raise ValueError("年数必须是大于 0 的有限数字")
    try:
        members = data.load_universe(home)["members"]
    except data.UniverseError as exc:
        return {"ok": False, "reason": exc.reason, "summary_zh": str(exc)}
    horizons = rules["track"]["horizons_days"]
    primary = rules["track"]["primary_horizon_days"]
    bench = data.load_prices(home, rules["benchmark"]["symbol"], folder)
    bench_idx = _date_index(bench)
    vix = {b["date"]: b["close"] for b in data.load_prices(home, rules["vix"]["symbol"], folder)}
    sectors = {name: data.load_prices(home, v["etf"], folder) for name, v in rules["sector_etfs"].items()}

    since = None
    notes: List[str] = []
    if years and bench:
        end_d = date.fromisoformat(bench[-1]["date"])
        max_days = (end_d - date.min).days
        raw_days = years * 365.25
        since = date.min.isoformat() if raw_days >= max_days else (end_d - timedelta(days=int(raw_days))).isoformat()
    elif years:
        notes.append("没有大盘数据（{}），\"只看最近 {:g} 年\"没有生效，用的是全部历史".format(
            rules["benchmark"]["symbol"], years))

    acc: Dict[int, Dict[str, List[float]]] = {h: {} for h in horizons}
    rows: List[Dict[str, Any]] = []
    first, last, stocks = None, None, 0
    for m in members:
        bars = data.load_prices(home, m["ticker"], folder)        # 逐只读、逐只算、用完就丢
        if len(bars) < rules["min_history_days"]:
            continue
        stocks += 1
        add_to_baseline(acc, bars, horizons, since)
        lo = max(bars[0]["date"], since) if since else bars[0]["date"]
        first = lo if first is None else min(first, lo)
        last = bars[-1]["date"] if last is None else max(last, bars[-1]["date"])
        for sig in find_signals(bars, rules, bench or None, sectors.get(m["sector"]) or None):
            if since and sig["date"] < since:
                continue
            k = bench_idx.get(sig["date"])
            rows.append({"ticker": m["ticker"], "date": sig["date"], "patterns": sig["patterns"],
                         "trend": sig["trend"], "relative": sig["relative"],
                         "vix": engine.vix_label(vix.get(sig["date"]), rules),
                         "regime": regime(bench, k, rules) if k is not None else "unknown",
                         "out": outcomes(sig, bars, bench or None, rules, bench_idx)})
    if not stocks:
        return {"ok": False, "reason": "no_prices", "summary_zh": "没有可用的行情数据，先运行 update。"}

    base = {h: {d: s / c for d, (s, c) in acc[h].items()} for h in horizons}
    for r in rows:
        for h in horizons:
            r["out"][h]["base_ret"] = base[h].get(r["date"])

    def group(key_fn) -> Dict[str, Dict[str, Any]]:
        g: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            g.setdefault(key_fn(r), []).append(r)
        return {k: summarize(v, primary) for k, v in g.items()}

    segments = bear_segments(bench, rules, since) if bench else []
    summary = {
        "ok": True, "folder": folder, "period": [first, last],
        "years": round((date.fromisoformat(last) - date.fromisoformat(first)).days / 365.25, 1),
        "stocks": stocks, "signals": len(rows), "primary_horizon": primary,
        "by_horizon": {h: summarize(rows, h) for h in horizons},
        "groups": {
            "pattern": group(lambda r: "+".join(r["patterns"])),
            "trend": group(lambda r: r["trend"]),
            "relative": group(lambda r: r["relative"]),
            "vix": group(lambda r: r["vix"]),
            "regime": group(lambda r: r["regime"]),
            "year": group(lambda r: r["date"][:4]),
        },
        "bear_segments": [{"start": a, "end": z, "stats": summarize(
            [r for r in rows if a <= r["date"] <= z], primary)} for a, z in segments],
        "warnings_zh": list(warnings or []),
    }
    summary["headline"] = headline(summary)
    report = render_report(summary, rules)
    # 文件名区分数据来源和年数，不同跑法的报告互不覆盖：
    # 用每天扫描的数据（prices）加 -daily；只看最近 N 年加 -Ny
    stem = "backtest-{}{}{}".format(last, "-daily" if folder == "prices" else "",
                                    "-{:g}y".format(years) if since else "")
    path = home / "reports" / (stem + ".md")
    _write_text_atomic(path, report)
    _write_text_atomic(home / "reports" / (stem + "-signals.json"), json.dumps(rows, ensure_ascii=False))
    summary["report_path"] = str(path)
    summary["notes_zh"] = notes
    summary["summary_zh"] = summary["headline"]
    summary["data_date"] = last
    return summary


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------- 报告 ----------

def _pct(x: Optional[float], signed: bool = True) -> str:
    if x is None:
        return "—"
    return ("{:+.1f}%" if signed else "{:.0f}%").format(x * 100)


def _vs(x: Optional[float]) -> str:
    """平均跑赢 / 跑输多少个百分点，给人看的说法。"""
    if x is None:
        return "无法比较"
    pts = abs(x) * 100
    if pts < 0.05:
        return "基本持平"
    return "{} {:.1f} 个百分点".format("跑赢" if x > 0 else "跑输", pts)


def headline(s: Dict[str, Any]) -> str:
    p = s["by_horizon"][s["primary_horizon"]]
    if not s["signals"]:
        return "过去约 {} 年（{} 至 {}），这套规则在 {} 只标普股票上没有挑出任何信号。".format(
            s["years"], s["period"][0], s["period"][1], s["stocks"])
    if not p["count"]:
        return "过去约 {} 年里，这套规则挑出 {} 次信号，但都还没满 {} 个交易日，无法评估。".format(
            s["years"], s["signals"], s["primary_horizon"])
    return ("过去约 {} 年（{} 至 {}），这套规则在 {} 只标普股票上挑出 {} 次信号。按次日开盘买入、拿 {} 个交易日算："
            "平均 {}，中位数 {}，上涨的占 {}；同期标普 500 平均 {}，平均每次{}；"
            "和同一天随便买一只标普股票比，平均{}；最差一次 {}。").format(
        s["years"], s["period"][0], s["period"][1], s["stocks"], s["signals"], s["primary_horizon"],
        _pct(p["mean"]), _pct(p["median"]), _pct(p["win_rate"], False), _pct(p["bench_mean"]),
        _vs(p["excess_vs_bench"]), _vs(p["excess_vs_universe"]), _pct(p["worst"]))


GROUP_TITLES = {
    "pattern": ("按形态", {"sharp_drop": "急跌型", "v2": "v2 型", "sharp_drop+v2": "急跌型 + v2 型同时命中"}),
    "trend": ("按突然跌 / 长期走弱", None),
    "relative": ("按被拖累 / 自己跌", None),
    "vix": ("按出信号那天的恐慌指数", None),
    "regime": ("按出信号时大盘的处境", None),
    "year": ("按年份", None),
}


def _label(kind: str, key: str, rules: Dict[str, Any]) -> str:
    names = GROUP_TITLES[kind][1]
    if names:
        return names.get(key, key)
    if kind == "trend":
        return rules["trend"]["labels_zh"].get(key, key)
    if kind == "relative":
        return rules["relative"]["labels_zh"].get(key, key)
    if kind == "vix":
        return rules["vix"]["labels_zh"].get(key, key)
    if kind == "regime":
        return regime_label_zh(key, rules)
    return key


def _row(name: str, st: Dict[str, Any]) -> str:
    if not st.get("count"):
        return "| {} | {} | — | — | — | — | — | — | — |".format(name, st.get("signals", 0))
    return "| {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
        name, st["count"], _pct(st["mean"]), _pct(st["median"]), _pct(st["win_rate"], False),
        _pct(st["excess_vs_bench"]), _pct(st["excess_vs_universe"]), _pct(st["p10"]), _pct(st["worst"]))


HEADER = ("| | 次数 | 平均 | 中位数 | 上涨占比 | 比标普（跑赢为正） | 比随便买一只（跑赢为正） | 最差的一成（约） | 最差一次 |\n"
          "|---|---:|---:|---:|---:|---:|---:|---:|---:|")


def render_report(s: Dict[str, Any], rules: Dict[str, Any]) -> str:
    h = s["primary_horizon"]
    hs = horizons_text(rules)
    caveats = s["warnings_zh"] + [
        "这份结果**偏乐观**：用今天的标普名单回看过去，中途被踢出的差公司不在里面（幸存者偏差）；"
        "排雷那一步（读新闻判断）没有回测。详见文末\"局限\"。"]
    lines = ["# 股票猎手 · 历史验证报告", "",
             "数据：{} 至 {}（约 {} 年），{} 只当前标普 500 成分股。".format(
                 s["period"][0], s["period"][1], s["years"], s["stocks"]),
             "", "> **先看这里**"]
    lines += ["> - {}".format(c) for c in caveats]
    lines += [
        "", "## 一句话结论", "", s["headline"], "",
        "## 怎么读这份报告", "",
        "- **口径**：每次信号出现后，**下一个交易日（次日）开盘买入**，买入当天算第 1 天，"
        "在第 {} 个交易日收盘时看涨跌，以 {} 天（约一个月）为主。".format(hs, h),
        "- **比标普**：同一段时间里，比买标普 500 指数基金多涨（或少跌）多少，看的是\"值不值得费劲挑\"。正数是跑赢，负数是跑输。",
        "- **比随便买一只**：同一天随便买一只标普股票的平均结果作对照，看的是\"这套规则挑得比瞎挑好不好\"。",
        "- **最差的一成**：把所有结果从差到好排，最差那 10% 的大致门槛。十次里有一次，会差到这个程度或更差。",
        "- 同一只股票出信号后的 {} 个交易日内，不重复计入。".format(rules["backtest"]["dedupe_days"]),
        "", "## 不同持有天数", "", HEADER,
    ]
    for hh, st in s["by_horizon"].items():
        lines.append(_row("拿 {} 个交易日".format(hh), st))
    for kind, (title, _) in GROUP_TITLES.items():
        lines += ["", "## {}（拿 {} 个交易日）".format(title, h), "", HEADER]
        groups = s["groups"][kind]
        for key in sorted(groups):
            lines.append(_row(_label(kind, key, rules), groups[key]))
    lines += ["", "## 熊市分段（拿 {} 个交易日）".format(h), ""]
    if s["bear_segments"]:
        lines.append(HEADER)
        for seg in s["bear_segments"]:
            lines.append(_row("{} 至 {}".format(seg["start"], seg["end"]), seg["stats"]))
    else:
        lines.append("这段数据里，没有出现大盘离一年高点跌 {:g}% 以上的熊市时期。".format(
            rules["backtest"]["regime_bear_pct"]))
    lines += [
        "", "## 局限（看结论前必须知道）", "",
        "1. **幸存者偏差，结果偏乐观**：用的是**今天**的标普 500 名单回看过去，中途因为表现差被踢出标普的公司不在里面。真实情况只会比报告差，不会更好。",
        "2. **包含公司进入标普之前的年份**：有些公司是近几年才进标普的，报告也算了它们入选之前的走势。",
        "3. **排雷那一步没有回测**：报告只检验\"价格形态 + 数字标注\"。真实使用时 agent 还会读新闻、看财报，把真利空排除掉，效果可能更好，也可能更差，要靠以后的战绩回答。",
        "4. **没算交易成本**：美股买卖基本零佣金，但买卖价差和滑点没有扣除。",
        "5. **信号扎堆**：大跌的日子里很多股票同时出信号，它们的结果高度相关，不是相互独立的样本。\"次数\"看起来多，实际说服力要打折扣。熊市那几段要单独看。",
        "6. **复权价格**：用的是含分红调整的价格，早年的价格会比当时实际成交价低一些，对\"收盘价不低于 {} 美元\"这条门槛略有影响。".format(
            "{:g}".format(rules["quality"]["min_close"])),
        "7. **行业按今天的分类套用全部年份**：标普的行业分类（GICS）2018 年调整过；通信服务行业基金 XLC 2018 年才出现，之前的信号改用大盘对比，\"被拖累 / 自己跌\"在早年不那么准。",
        "", rules["disclaimer_zh"], "",
    ]
    return "\n".join(lines)
