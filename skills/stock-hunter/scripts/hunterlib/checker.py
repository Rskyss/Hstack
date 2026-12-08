"""单只股票体检（T7）：输入任意代码，逐条检查现行规则当前值、门槛与差距。

- 标普 500 成分股优先使用本地行情，与全市场扫描完全同源同算；若本地滞后于市场最新日会显眼提醒；
- 标普 500 以外按 single_check 规则开关控制：允许时按需拉取行情（先 Yahoo，遇来源故障且配了 Massive
  钥匙时轻量回退 Massive 单只整段接口），绝不写入 prices/ 也不写入留底台账，并明确标明"不在猎手范围，仅供参考"。
"""

import json
import os
import time
import urllib.parse
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import data, engine, enrich, net, scanner

Bars = List[Dict[str, Any]]
ON_DEMAND_RETRY_WAIT = 1.5
ON_DEMAND_TRANSIENT = {0, 500, 502, 503, 504}
normalize_ticker = data.normalize_ticker


def _find_member(ticker: str, members: List[Dict[str, str]]) -> Optional[Dict[str, str]]:
    by_exact = {m["ticker"].upper(): m for m in members}
    if ticker in by_exact:
        return by_exact[ticker]
    alt = ticker.replace("-", ".")
    if alt in by_exact:
        return by_exact[alt]
    return None


def _last_closed_et_day(today: date, now: float) -> date:
    """最近一个美股常规盘已收盘的交易日（跳过周末与当日未收盘）。"""
    d = today
    for _ in range(10):
        if d.weekday() < 5 and data.session_closed(d.isoformat(), now):
            return d
        d -= timedelta(days=1)
    return today


def _prev_weekday(day: date) -> date:
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def _fetch_yahoo_on_demand(ticker: str, rng: str, fetch: data.Fetch,
                           now: float) -> Tuple[Optional[Bars], str, str]:
    """区分 Yahoo 的'成功 / 代码不存在 / 来源故障'三类结果。"""
    url = data.YAHOO_URL.format(sym=data.yahoo_symbol(ticker), rng=rng)
    status, body = fetch(url, headers={"User-Agent": net.BROWSER_UA})
    if status == 404:
        return None, "ticker_not_found", ""
    if status != 200:
        return None, "source_error", "Yahoo 暂时不可用（状态 {}）".format(status)
    try:
        payload = json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return None, "source_error", "Yahoo 返回内容异常（疑似风控拦截页面）"
    if not isinstance(payload, dict) or not isinstance(payload.get("chart"), dict):
        return None, "source_error", "Yahoo 返回结构异常"
    chart = payload["chart"]
    err = chart.get("error") or {}
    if isinstance(err, dict) and err:
        if err.get("code") == "Not Found":
            return None, "ticker_not_found", ""
        return None, "source_error", "Yahoo 返回错误（{}）".format(err.get("code") or "未知")
    res_list = chart.get("result")
    if not res_list:
        return None, "ticker_not_found", ""
    try:
        bars = data.parse_yahoo_chart(payload, now=now)
    except (ValueError, TypeError, KeyError, AttributeError, data.DataSourceError):
        return None, "source_error", "Yahoo 返回的行情格式异常"
    if not bars:
        return None, "ticker_not_found", ""
    return bars, "ok", ""


def _massive_call_light(fetch: data.Fetch, url: str, headers: Dict[str, str],
                        sleep: Callable[[float], None]) -> Tuple[int, bytes]:
    """交互式单只体检专用轻量请求：0/5xx 最多轻重试 1 次，429 不睡 60 秒长等。"""
    status, body = fetch(url, headers=headers)
    if status in ON_DEMAND_TRANSIENT:
        sleep(ON_DEMAND_RETRY_WAIT)
        status, body = fetch(url, headers=headers)
    return status, body


def _fetch_massive_on_demand(ticker: str, rules: Dict[str, Any], key: str, fetch: data.Fetch,
                             sleep: Callable[[float], None], today: date,
                             now: float) -> Tuple[Optional[Bars], str, str]:
    """轻量 Massive 单只整段拉取：精准区分代码不存在、来源故障/限流、数据异常；支持 BRK-A -> BRK.A 与 403 退一日。"""
    cfg = rules["data"]
    last_closed = _last_closed_et_day(today, now)
    years = min(data._range_years(cfg["daily_range"]), data.MASSIVE_FREE_YEARS)
    start = last_closed - timedelta(days=years * 365 - 30)
    auth = {"Authorization": "Bearer " + key}

    # Massive 使用点号表示股类（如 BRK.A），含连字符时优先试点号再试原样
    sym_candidates = [ticker.replace("-", "."), ticker] if "-" in ticker else [ticker]

    for sym in sym_candidates:
        q_sym = urllib.parse.quote(sym, safe="")
        end_dates = [last_closed, _prev_weekday(last_closed)]
        for idx, end_d in enumerate(end_dates):
            url = data.MASSIVE_TICKER_URL.format(ticker=q_sym, start=start.isoformat(), end=end_d.isoformat())
            status, body = _massive_call_light(fetch, url, auth, sleep)
            if status == 403 and idx == 0:
                continue    # 免费版收盘后当天数据可能尚未开放，退回上一个收盘日再试一次
            if status == 404:
                break       # 该代码在 Massive 不存在，若有备选拼写再试下一个
            if status == 429:
                return None, "data_source_unavailable", "备用来源 Massive 暂时限流，请 1 分钟后重试。"
            if status == 401:
                return None, "data_source_unavailable", "备用来源 Massive 钥匙无效（状态 401），请检查 MASSIVE_API_KEY。"
            if status != 200:
                return None, "data_source_unavailable", "备用来源 Massive 暂时不可用（状态 {}）。".format(status)
            try:
                payload = json.loads(body.decode("utf-8", "replace"))
                rows = payload.get("results") or []
            except (ValueError, AttributeError):
                return None, "data_source_unavailable", "备用来源 Massive 返回内容格式不对。"
            if not rows:
                break       # results 为空：尝试备选拼写或确认不存在
            if any(not isinstance(r, dict) or data._bad_bar(r) for r in rows):
                return None, "data_anomaly", "备用来源 Massive 返回的 {} 行情存在损坏数据，暂不可用于体检。".format(ticker)
            bars = [data._to_bar(r) for r in rows]
            # 盘中双保险：丢弃尚未收盘的交易日
            bars = [b for b in bars if data.session_closed(b["date"], now)]
            if not bars:
                return None, "ticker_not_found", ""
            if any(a["date"] >= b["date"] for a, b in zip(bars, bars[1:])):
                return None, "data_anomaly", (
                    "备用来源 Massive 返回的 {} 行情存在重复或乱序交易日，暂不可用于体检。".format(ticker)
                )
            if any(not data.WHOLE_SERIES_JUMP_LOW <= b["open"] / a["close"] <= data.WHOLE_SERIES_JUMP_HIGH
                   for a, b in zip(bars, bars[1:])):
                return None, "data_anomaly", (
                    "备用来源 Massive 返回的 {} 行情出现超过 3 倍或低于 1/3 的极端跳变"
                    "（疑似代码换手或数据异常），暂不可用于体检。".format(ticker)
                )
            return bars, "ok", ""

    return None, "ticker_not_found", ""


def _fetch_on_demand(ticker: str, rules: Dict[str, Any], fetch: data.Fetch,
                     sleep: Callable[[float], None], env: Dict[str, str],
                     today: date, now: float) -> Tuple[Optional[Bars], Optional[str], Optional[str], str]:
    """按需拉取单只股票日线。返回 (bars, source, err_reason, err_summary_zh)。"""
    not_found_msg = "查不到 {} 的行情数据，请确认股票代码是否拼写正确（可能是不存在的代码、已退市或非美股常规代码）。".format(ticker)
    bars, y_kind, y_msg = _fetch_yahoo_on_demand(ticker, rules["data"]["daily_range"], fetch, now)
    if y_kind == "ok" and bars:
        return bars, "yahoo", None, ""
    if y_kind == "ticker_not_found":
        return None, None, "ticker_not_found", not_found_msg

    # Yahoo 遇到来源故障（429/403/401/5xx/超时/风控页），配了 Massive 钥匙则轻量回退
    key = (env.get("MASSIVE_API_KEY") or "").strip()
    if key:
        m_bars, m_kind, m_msg = _fetch_massive_on_demand(ticker, rules, key, fetch, sleep, today, now)
        if m_kind == "ok" and m_bars:
            return m_bars, "massive", None, ""
        if m_kind == "ticker_not_found":
            return None, None, "ticker_not_found", not_found_msg
        return None, None, m_kind, m_msg

    return (
        None, None, "data_source_unavailable",
        "{}，且未配置备用来源 MASSIVE_API_KEY，暂时无法按需拉取 {} 的行情。".format(y_msg, ticker),
    )


def _fmt_opt(val: Optional[float], fmt: str, suffix: str = "") -> str:
    if val is None:
        return "查不到"
    return fmt.format(val) + suffix


def _enrich_summary_bits(res: Dict[str, Any]) -> List[str]:
    bits: List[str] = []
    e = res.get("earnings") or {}
    a = res.get("analyst") or {}
    es, as_ = e.get("status"), a.get("status")
    if es == "not_configured" and as_ == "not_configured":
        return ["财报与分析师：未配置（需设置环境变量 FINNHUB_API_KEY）。"]
    if es == "skipped" and as_ == "skipped":
        return []
    if es == "ok":
        bits.append("财报：{}。".format(e["summary_zh"]))
    elif es in ("rate_limited", "unavailable", "not_configured"):
        bits.append("财报：{}。".format(e.get("reason_zh") or "暂时查不到"))
    if as_ == "ok":
        bits.append("分析师：{}。".format(a["summary_zh"]))
    elif as_ in ("rate_limited", "unavailable", "not_configured"):
        bits.append("分析师：{}。".format(a.get("reason_zh") or "暂时查不到"))
    return bits


def _build_check_summary(res: Dict[str, Any], rules: Dict[str, Any]) -> str:
    ticker = res["ticker"]
    d = res["data_date"]
    prefixes: List[str] = []
    if not res["in_universe"]:
        track_note = "，不计入战绩" if not res["count_in_track"] else ""
        prefixes.append("【{}{}】".format(res["outside_label_zh"], track_note))
    if res.get("is_stale"):
        prefixes.append("【数据滞后：本地行情停在 {}，落后于市场最新日 {}，请先运行 update】".format(
            d, res.get("local_market_date")))
    prefix = "".join(prefixes)

    if res["status"] != "ok":
        return "{}按 {} 收盘：{} 历史交易日不足（{}），暂时无法评估。".format(
            prefix, d or "未知日期", ticker, res["checks"]["history"]["detail_zh"])

    parts: List[str] = []
    if res["is_candidate"]:
        pats = "、".join(res["pattern_names_zh"])
        rel = res.get("relative") or {}
        basis = rel.get("basis")
        if basis == "sector" and res.get("sector_etf"):
            rel_txt = "相对行业（{}）属{}".format(res["sector_etf"], rel.get("label_zh", "查不到"))
        elif basis == "benchmark":
            rel_txt = "相对大盘（{}）属{}".format(rules["benchmark"]["symbol"], rel.get("label_zh", "查不到"))
        else:
            rel_txt = rel.get("label_zh", "无法判断相对跌幅")
        trend_zh = (res.get("trend") or {}).get("label_zh", "查不到")
        parts.append(
            "{}按 {} 收盘：{} 符合猎手条件（{}｜{}）。收盘 {}，1 日 {}，10 日 {}，RSI {}，量比 {}；{}，{}。".format(
                prefix, d, ticker, res["tier_zh"], pats,
                _fmt_opt(res.get("close"), "${:.2f}"),
                _fmt_opt(res.get("change_1d_pct"), "{:+.1f}%"),
                _fmt_opt(res.get("change_10d_pct"), "{:+.1f}%"),
                _fmt_opt(res.get("rsi14"), "{:.1f}"),
                _fmt_opt(res.get("volume_ratio"), "{:.2f}", " 倍"),
                trend_zh, rel_txt,
            )
        )
        if res.get("needs_verification"):
            parts.append("注意：{}。".format(res["verify_reason_zh"]))
    else:
        ck = res["checks"]
        reasons: List[str] = []
        if not ck["quality"]["passed"]:
            q_fails = [x["detail_zh"] for x in (ck["quality"]["price"], ck["quality"]["dollar_volume"]) if not x["passed"]]
            hit_pats = [x["name_zh"] for x in (ck["sharp_drop"], ck["v2"]) if x["passed"]]
            pat_note = "（已命中{}，但被质量门槛拦下）".format("、".join(hit_pats)) if hit_pats else ""
            reasons.append("质量门槛未过（{}）{}".format("；".join(q_fails), pat_note))
        sd = ck["sharp_drop"]
        if not sd["passed"]:
            sd_bits = []
            if not sd["drop_1d"]["passed"] and not sd["drop_3d"]["passed"]:
                sd_bits.append(sd["drop_1d"]["detail_zh"])
                sd_bits.append(sd["drop_3d"]["detail_zh"])
            if not sd["volume_ratio"]["passed"]:
                sd_bits.append(sd["volume_ratio"]["detail_zh"])
            reasons.append("{}：{}".format(sd["name_zh"], "；".join(sd_bits)))
        v2 = ck["v2"]
        if not v2["passed"]:
            v2_bits = [x["detail_zh"] for x in (v2["drop_10d"], v2["rsi"]) if not x["passed"]]
            reasons.append("{}：{}".format(v2["name_zh"], "；".join(v2_bits)))
        parts.append("{}按 {} 收盘：{} 不符合猎手条件（收盘 {}）。{}".format(
            prefix, d, ticker, _fmt_opt(res.get("close"), "${:.2f}"), " | ".join(reasons) + "。"))

    parts.extend(_enrich_summary_bits(res))
    return "".join(parts)


def _scan_day_candidate_count(home: Path, data_date: str) -> Optional[int]:
    """若当天已有全市场扫描存档，读取其总候选数，保证 market.is_selloff_day 与同日 scan 一致。"""
    path = home / "runs" / "scan-{}.json".format(data_date)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        cands = raw.get("candidates")
        return len(cands) if isinstance(cands, list) else None
    except (OSError, ValueError, AttributeError):
        return None


def run_check(home: Path, ticker: str, rules: Dict[str, Any],
              target_date: Optional[str] = None,
              fetch: Optional[data.Fetch] = None,
              sleep: Optional[Callable[[float], None]] = None,
              env: Optional[Dict[str, str]] = None,
              enrich_enabled: bool = True,
              no_fetch: bool = False,
              yf_revenue: Optional[enrich.YfRevenueFn] = None,
              today: Optional[date] = None,
              now: Optional[float] = None) -> Dict[str, Any]:
    """执行单只股票体检（纯只读查询，不修改本地行情、扫描状态或留底台账）。"""
    norm = normalize_ticker(ticker)
    if not norm:
        return {"ok": False, "reason": "bad_arguments", "summary_zh": "股票代码格式不对：{}。".format(ticker)}

    try:
        members = data.load_universe(home)["members"]
    except data.UniverseError as exc:
        return {"ok": False, "reason": exc.reason, "summary_zh": str(exc)}

    member = _find_member(norm, members)
    in_universe = member is not None
    actual_ticker = member["ticker"] if member else norm
    sc = rules["single_check"]

    if not in_universe and not sc["allow_outside_universe"]:
        return {
            "ok": False,
            "reason": "outside_universe_disallowed",
            "ticker": actual_ticker,
            "in_universe": False,
            "summary_zh": "{} 不在标普 500 成分股内，当前规则不允许查标普以外的股票。".format(actual_ticker),
        }

    env_map = os.environ if env is None else env
    fetch_fn = net.http_get if fetch is None else fetch
    sleep_fn = time.sleep if sleep is None else sleep
    now_ts = time.time() if now is None else now
    today_d = today or datetime.fromtimestamp(now_ts, tz=timezone.utc).date()

    bars: Bars = []
    price_source = "local"
    if in_universe:
        bars = data.load_prices(home, actual_ticker)
    if not bars:
        if no_fetch:
            return {
                "ok": False,
                "reason": "no_prices",
                "ticker": actual_ticker,
                "in_universe": in_universe,
                "summary_zh": "本地没有 {} 的行情数据，且本次指定了不联网拉取。".format(actual_ticker),
            }
        fetched, src, err_reason, err_msg = _fetch_on_demand(
            actual_ticker, rules, fetch_fn, sleep_fn, env_map, today_d, now_ts)
        if not fetched:
            return {
                "ok": False,
                "reason": err_reason or "ticker_not_found",
                "ticker": actual_ticker,
                "in_universe": in_universe,
                "summary_zh": err_msg,
            }
        bars = fetched
        price_source = src or "yahoo"

    if target_date is not None:
        bars = scanner._slice_up_to(bars, target_date)
        if not bars or bars[-1]["date"] != target_date:
            return {
                "ok": False,
                "reason": "date_not_found",
                "ticker": actual_ticker,
                "in_universe": in_universe,
                "data_date": target_date,
                "summary_zh": "{} 在 {} 没有行情数据（可能是美股休市日、超出可用数据范围或当日尚未收盘）。".format(
                    actual_ticker, target_date),
            }
    data_date = bars[-1]["date"]

    bench_all = data.load_prices(home, rules["benchmark"]["symbol"])
    local_market_date = bench_all[-1]["date"] if bench_all else None
    meta = data.load_meta(home)
    in_massive_stale = actual_ticker in set(meta.get("massive_stale") or [])
    is_stale = bool(
        in_universe and target_date is None and local_market_date and data_date < local_market_date
    )

    bench_cut = scanner._slice_up_to(bench_all, data_date)
    vix_cut = scanner._slice_up_to(data.load_prices(home, rules["vix"]["symbol"]), data_date)
    sector = member.get("sector", "") if member else ""
    sec_info = rules["sector_etfs"].get(sector) or {}
    sec_etf = sec_info.get("etf")
    sec_cut = scanner._slice_up_to(data.load_prices(home, sec_etf), data_date) if sec_etf else []

    diag = engine.diagnose(actual_ticker, bars, rules,
                           benchmark_bars=bench_cut or None, sector_bars=sec_cut or None)
    scan_cnt = _scan_day_candidate_count(home, data_date)
    market = scanner._build_market_info(data_date, bench_cut, vix_cut, scan_cnt or 0, rules)
    market["selloff_scope"] = "full_scan" if scan_cnt is not None else "benchmark_only"

    if diag["status"] != "ok":
        enr = enrich.skipped_enrichment("历史交易日不足，跳过财报与分析师查询")
    elif enrich_enabled:
        enr = enrich.enrich_ticker(
            actual_ticker, data_date, rules,
            fetch=fetch_fn, sleep=sleep_fn, env=env_map, yf_revenue=yf_revenue, today=today_d,
        )
    else:
        enr = enrich.skipped_enrichment()

    res: Dict[str, Any] = dict(diag)
    res.update({
        "ok": True,
        "ticker": actual_ticker,
        "name": member.get("name", "") if member else "",
        "in_universe": in_universe,
        "outside_label_zh": "" if in_universe else sc["outside_label_zh"],
        "count_in_track": True if in_universe else bool(sc["count_in_track"]),
        "price_source": price_source,
        "is_stale": is_stale,
        "in_massive_stale": in_massive_stale,
        "local_market_date": local_market_date,
        "sector": sector,
        "sector_zh": sec_info.get("name_zh"),
        "sector_etf": sec_etf,
        "sector_change_1d_pct": engine.window_change_on_date(sec_cut, data_date, 1) if sec_cut else None,
        "market": market,
        "earnings": enr["earnings"],
        "analyst": enr["analyst"],
        "earnings_status": enr["earnings"]["status"],
        "analyst_status": enr["analyst"]["status"],
    })
    res["summary_zh"] = _build_check_summary(res, rules)
    return res
