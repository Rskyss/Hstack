"""财报数字与分析师态度补全（Finnhub 免费版 + 可选 yfinance 营收补充）。

遵循统一约定：
- 钥匙只从环境变量 FINNHUB_API_KEY 读取，并只放进 HTTP 请求头 X-Finnhub-Token，绝不拼进 URL。
- 没配钥匙、限流、出错或查不到时分别标明原因，数值字段严格输出 None，绝不编数。
- 针对 Finnhub 采用轻量重试与熔断策略（401 全局短路、403 按端点短路、连续 429/网络故障熔断），
  防止上游不可用时拖垮整轮扫描。
- yfinance 是唯一可选依赖：导入失败或报错时静默降级为"查不到"；拿到的营收必须校验季度对齐，
  且绝不拿 Finnhub 营收预期跨源计算超/不及预期。
"""

import json
import math
import os
import time
import urllib.parse
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from . import net

Fetch = Callable[..., Tuple[int, bytes]]
# yf_revenue(ticker, target_date) -> (revenue_actual, quarter_end_iso) 或 None
YfRevenueFn = Callable[[str, str], Optional[Tuple[float, Optional[str]]]]

FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/stock/earnings?symbol={sym}"
FINNHUB_CALENDAR_URL = "https://finnhub.io/api/v1/calendar/earnings?symbol={sym}&from={frm}&to={to}"
FINNHUB_REC_URL = "https://finnhub.io/api/v1/stock/recommendation?symbol={sym}"

JSON_ERROR_STATUS = -2
# Finnhub 轻量重试与熔断参数（防止持续 429/超时把定时扫描卡死）
FINNHUB_TRANSIENT_STATUSES = {0, 500, 502, 503, 504}
FINNHUB_RETRY_WAIT_429 = 2.0
FINNHUB_RETRY_WAIT_TRANSIENT = 1.5
FINNHUB_MAX_CONSECUTIVE_429 = 2
FINNHUB_MAX_CONSECUTIVE_OUTAGE = 3
# Finnhub 把非自然财季末归一化到自然季度末，period 通常 >= 实际财季末（0~+65 天），
# 52/53 周财季最多略晚几天（-7~0 天）；非对称区间 [-15, 68] 可接纳全部同季并拦截上一季/下一季
YF_PERIOD_ALIGN_MIN_DAYS = -15
YF_PERIOD_ALIGN_MAX_DAYS = 68
YF_REPORT_ALIGN_MAX_DAYS = 90
# Finnhub 归一化 period 最多比实际发布日超前一个季度（约 92 天），超出必为未来财报
FUTURE_PERIOD_MAX_LEAD_DAYS = 92


def _finite_num(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _safe_int(val: Any) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    return None


def _valid_iso_date(val: Any) -> Optional[str]:
    if not isinstance(val, str) or len(val) != 10:
        return None
    try:
        return date.fromisoformat(val).isoformat()
    except ValueError:
        return None


def _col_to_iso_date(col: Any) -> Optional[str]:
    if isinstance(col, datetime):
        return col.date().isoformat()
    if isinstance(col, date):
        return col.isoformat()
    if hasattr(col, "strftime"):
        try:
            return _valid_iso_date(col.strftime("%Y-%m-%d"))
        except Exception:
            pass
    return _valid_iso_date(str(col)[:10])


def _fmt_usd(val: float) -> str:
    return "-${:.2f}".format(abs(val)) if val < 0 else "${:.2f}".format(val)


def _fmt_money_zh(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(val)
    if av >= 1e8:
        return "{}${:.2f} 亿".format(sign, av / 1e8)
    if av >= 1e4:
        return "{}${:.0f} 万".format(sign, av / 1e4)
    return "{}${:.0f}".format(sign, av)


def _default_yfinance_revenue(ticker: str, target_date: str) -> Optional[Tuple[float, Optional[str]]]:
    """可选依赖 yfinance：按财季列日期降序读取 <= target_date 的最近一季实际营收，未装或出错静默返回 None。"""
    try:
        import yfinance as yf  # type: ignore
    except Exception:
        return None
    try:
        sym = ticker.replace(".", "-")
        t = yf.Ticker(sym)
        df = getattr(t, "quarterly_income_stmt", None)
        if df is None or getattr(df, "empty", True):
            df = getattr(t, "quarterly_financials", None)
        if df is None or getattr(df, "empty", True):
            return None

        t_iso = _valid_iso_date(target_date)
        dated_cols: List[Tuple[str, Any]] = []
        for col in getattr(df, "columns", ()):
            c_iso = _col_to_iso_date(col)
            if not c_iso:
                continue
            if t_iso and c_iso > t_iso:
                continue
            dated_cols.append((c_iso, col))
        dated_cols.sort(key=lambda x: x[0], reverse=True)

        for row_name in ("Total Revenue", "Operating Revenue"):
            if row_name not in df.index:
                continue
            series = df.loc[row_name]
            for c_iso, col in dated_cols:
                try:
                    raw = series[col]
                    if raw is None or isinstance(raw, bool):
                        continue
                    num = _finite_num(float(raw))
                except (TypeError, ValueError, KeyError):
                    continue
                if num is not None:
                    return num, c_iso
    except Exception:
        return None
    return None


def _yfinance_aligned_with_quarter(col_date: Optional[str], period: Optional[str],
                                   report_date: Optional[str]) -> bool:
    """确认 yfinance 拿到的财季营收与 Finnhub 主财报属于同一季度，防止跨季张冠李戴。"""
    c_iso = _valid_iso_date(col_date)
    if not c_iso:
        return False
    cd = date.fromisoformat(c_iso)
    p_iso = _valid_iso_date(period)
    if p_iso:
        diff = (date.fromisoformat(p_iso) - cd).days
        return YF_PERIOD_ALIGN_MIN_DAYS <= diff <= YF_PERIOD_ALIGN_MAX_DAYS
    r_iso = _valid_iso_date(report_date)
    if r_iso:
        diff = (date.fromisoformat(r_iso) - cd).days
        return 0 <= diff <= YF_REPORT_ALIGN_MAX_DAYS
    return False


def _empty_earnings(status: str, reason_zh: str, summary_zh: str) -> Dict[str, Any]:
    rev_status = status if status in ("not_configured", "skipped", "rate_limited") else "unavailable"
    return {
        "status": status,
        "period": None,
        "year": None,
        "quarter": None,
        "report_date": None,
        "report_hour": None,
        "within_earnings_window": None,
        "reported_symbol": None,
        "eps_actual": None,
        "eps_estimate": None,
        "eps_surprise": None,
        "eps_surprise_pct": None,
        "revenue_status": rev_status,
        "revenue_actual": None,
        "revenue_estimate": None,
        "revenue_surprise_pct": None,
        "revenue_source": None,
        "next_earnings_date": None,
        "source": None,
        "reason_zh": reason_zh,
        "summary_zh": summary_zh,
    }


def _empty_analyst(status: str, reason_zh: str, summary_zh: str) -> Dict[str, Any]:
    return {
        "status": status,
        "period": None,
        "prev_period": None,
        "strong_buy": None,
        "buy": None,
        "hold": None,
        "sell": None,
        "strong_sell": None,
        "bullish": None,
        "bearish": None,
        "total": None,
        "prev_bullish": None,
        "bullish_change": None,
        "prev_bearish": None,
        "bearish_change": None,
        "source": None,
        "reason_zh": reason_zh,
        "summary_zh": summary_zh,
    }


def _status_from_http(http_status: int, kind_zh: str) -> Tuple[str, str]:
    if http_status == 429:
        return "rate_limited", "Finnhub {}请求达到限流上限，暂时查不到".format(kind_zh)
    if http_status == 401:
        return "unavailable", "Finnhub 钥匙无效或被拒绝（状态 401）"
    if http_status == 403:
        return "unavailable", "Finnhub {}接口无权访问（状态 403），暂时查不到".format(kind_zh)
    if http_status == JSON_ERROR_STATUS:
        return "unavailable", "Finnhub {}返回内容不是合法 JSON，暂时查不到".format(kind_zh)
    if http_status == 0:
        return "unavailable", "Finnhub {}接口网络不通或超时，暂时查不到".format(kind_zh)
    return "unavailable", "Finnhub {}接口出错（状态 {}），暂时查不到".format(kind_zh, http_status)


def _yq_tuple(rec: Dict[str, Any]) -> Optional[Tuple[int, int]]:
    y, q = _safe_int(rec.get("year")), _safe_int(rec.get("quarter"))
    if y is None or q is None:
        return None
    return (y, q)


def _yq_key(rec: Dict[str, Any]) -> Tuple[int, int, str]:
    y = _safe_int(rec.get("year")) or 0
    q = _safe_int(rec.get("quarter")) or 0
    p = _valid_iso_date(rec.get("period")) or _valid_iso_date(rec.get("date")) or ""
    return (y, q, p)


def _clean_symbol(raw: Any, fallback: str) -> str:
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return fallback


def _is_related_symbol(sym_a: str, sym_b: str) -> bool:
    """判断两个代码是否为同股或同公司不同股类（如 BRK.B 与 BRK.A / BRK-B）。"""
    na = sym_a.strip().upper().replace("-", ".")
    nb = sym_b.strip().upper().replace("-", ".")
    if na == nb:
        return True
    base_a, _, share_a = na.partition(".")
    base_b, _, share_b = nb.partition(".")
    return bool(base_a and base_a == base_b and (share_a or share_b))


def _filter_calendar_by_symbol(items: List[Any], ticker: str) -> List[Dict[str, Any]]:
    """按股票代码过滤日历条目，避免多股票或无关代码串台；允许同公司关联股类（如 BRK.B -> BRK.A）。"""
    rows = [r for r in items if isinstance(r, dict) and _valid_iso_date(r.get("date"))]
    if not rows:
        return []
    t_up = ticker.strip().upper()
    exact = [r for r in rows if isinstance(r.get("symbol"), str) and r["symbol"].strip().upper() == t_up]
    if exact:
        return exact
    related = [
        r for r in rows
        if isinstance(r.get("symbol"), str) and r["symbol"].strip() and _is_related_symbol(r["symbol"], ticker)
    ]
    return related


def _parse_calendar(
    cal_payload: Any, ticker: str, target_date: str
) -> Tuple[Optional[Dict[str, Any]], Dict[Tuple[int, int], Dict[str, Any]], Optional[str], Set[Tuple[int, int]]]:
    """从财报日历拆出：
    1) 截至 target_date 最新一条带 epsActual 的已公布财报（可作主数据源补漏）
    2) 按 (year, quarter) 索引的全部已过发布日条目（含暂未填 epsActual 的，用来补发布日与窗口）
    3) 下一次预告发布日（> target_date 最早一条）
    4) 尚未发布的 (year, quarter) 集合（用于拦截未来财报穿越）
    """
    t_iso = _valid_iso_date(target_date)
    if not t_iso or not isinstance(cal_payload, dict):
        return None, {}, None, set()
    items = cal_payload.get("earningsCalendar")
    if not isinstance(items, list):
        return None, {}, None, set()

    filtered = _filter_calendar_by_symbol(items, ticker)
    past_with_eps: List[Dict[str, Any]] = []
    past_all: List[Dict[str, Any]] = []
    future_dates: List[str] = []
    future_yqs: Set[Tuple[int, int]] = set()
    for r in filtered:
        d = _valid_iso_date(r.get("date"))
        if not d:
            continue
        yq = _yq_tuple(r)
        if d > t_iso:
            future_dates.append(d)
            if yq is not None:
                future_yqs.add(yq)
        else:
            past_all.append(r)
            if _finite_num(r.get("epsActual")) is not None:
                past_with_eps.append(r)

    past_with_eps.sort(key=lambda r: (r["date"], _yq_key(r)), reverse=True)
    past_all.sort(key=lambda r: (r["date"], _yq_key(r)), reverse=True)
    past_by_yq: Dict[Tuple[int, int], Dict[str, Any]] = {}
    for r in past_all:
        yq = _yq_tuple(r)
        if yq is not None and yq not in past_by_yq:
            past_by_yq[yq] = r

    next_date = min(future_dates) if future_dates else None
    return (past_with_eps[0] if past_with_eps else None), past_by_yq, next_date, future_yqs


def _build_earnings_summary(e: Dict[str, Any], ticker: str) -> str:
    head = ""
    if e["year"] and e["quarter"]:
        head = "{} Q{}".format(e["year"], e["quarter"])
    elif e["period"]:
        head = str(e["period"])
    if e["report_date"]:
        head += "（发布日 {}）".format(e["report_date"])
    if e["reported_symbol"] and e["reported_symbol"].upper() != ticker.upper():
        head += "（按 {} 口径）".format(e["reported_symbol"])

    parts: List[str] = []
    eps_a, eps_e, eps_pct = e["eps_actual"], e["eps_estimate"], e["eps_surprise_pct"]
    if eps_a is not None:
        if eps_e is not None:
            if eps_pct is None:
                cmp_txt = "预期 {}".format(_fmt_usd(eps_e))
            elif abs(eps_pct) < 0.05:
                cmp_txt = "预期 {}，基本符合预期".format(_fmt_usd(eps_e))
            else:
                cmp_txt = "预期 {}，{}预期 {:.1f}%".format(
                    _fmt_usd(eps_e), "超出" if eps_pct > 0 else "不及", abs(eps_pct))
            parts.append("每股利润 {}，{}".format(_fmt_usd(eps_a), cmp_txt))
        else:
            parts.append("每股利润 {}（缺少市场预期）".format(_fmt_usd(eps_a)))

    rev_a, rev_e, rev_pct = e["revenue_actual"], e["revenue_estimate"], e["revenue_surprise_pct"]
    if rev_a is not None:
        if e["revenue_source"] == "finnhub" and rev_e is not None and rev_pct is not None:
            cmp_rev = "基本符合预期" if abs(rev_pct) < 0.05 else "{}预期 {:.1f}%".format(
                "超出" if rev_pct > 0 else "不及", abs(rev_pct))
            parts.append("营收 {}，预期 {}，{}".format(_fmt_money_zh(rev_a), _fmt_money_zh(rev_e), cmp_rev))
        elif e["revenue_source"] == "finnhub" and rev_e is not None:
            parts.append("营收 {}，预期 {}".format(_fmt_money_zh(rev_a), _fmt_money_zh(rev_e)))
        elif e["revenue_source"] == "yfinance" and rev_e is not None:
            parts.append("营收 {}（来源 yfinance，与市场预期口径不同不作比较）".format(_fmt_money_zh(rev_a)))
        else:
            parts.append("营收 {}（预期查不到）".format(_fmt_money_zh(rev_a)))
    else:
        parts.append("营收：查不到")

    if e["next_earnings_date"]:
        parts.append("下次财报预计 {}".format(e["next_earnings_date"]))
    prefix = (head + "：") if head else ""
    return prefix + "；".join(parts)


def _normalize_surprise_pct(raw_pct: Optional[float], surprise: Optional[float],
                            estimate: Optional[float]) -> Optional[float]:
    """计算并核对超/不及预期百分比的方向，防止亏损预期下符号反转或预期为 0 时除零溢出。"""
    if estimate is not None and estimate == 0:
        return None
    pct = raw_pct
    if pct is None and surprise is not None and estimate:
        pct = _finite_num(surprise / abs(estimate) * 100.0)
    if pct is not None and surprise is not None:
        if (surprise > 0 and pct < 0) or (surprise < 0 and pct > 0):
            pct = -pct
    return _finite_num(pct)


def _is_future_earnings_row(row: Dict[str, Any], t_iso: Optional[str],
                            past_by_yq: Dict[Tuple[int, int], Dict[str, Any]],
                            future_yqs: Set[Tuple[int, int]]) -> bool:
    yq = _yq_tuple(row)
    if yq is not None and yq in future_yqs:
        return True
    if not t_iso:
        return False
    # 已被日历明确确认发布日 <= target_date 的绝非未来财报
    if yq is not None and yq in past_by_yq:
        return False
    p_iso = _valid_iso_date(row.get("period"))
    if p_iso:
        td = date.fromisoformat(t_iso)
        pd = date.fromisoformat(p_iso)
        if pd > td + timedelta(days=FUTURE_PERIOD_MAX_LEAD_DAYS):
            return True
    return False


def _parse_earnings(ticker: str, target_date: str, earn_http: Tuple[int, Any],
                    cal_http: Tuple[int, Any], rules: Dict[str, Any],
                    yf_revenue: Optional[YfRevenueFn]) -> Dict[str, Any]:
    e_status, e_data = earn_http
    t_iso = _valid_iso_date(target_date)
    cal_past, past_by_yq, next_date, future_yqs = _parse_calendar(
        cal_http[1] if cal_http[0] == 200 else None, ticker, target_date)

    if e_status != 200:
        st, reason = _status_from_http(e_status, "财报")
        return _empty_earnings(st, reason, reason)
    if not isinstance(e_data, list):
        reason = "Finnhub 财报返回格式不对，暂时查不到"
        return _empty_earnings("unavailable", reason, reason)

    valid_rows = [
        r for r in e_data
        if isinstance(r, dict) and _finite_num(r.get("actual")) is not None
        and not _is_future_earnings_row(r, t_iso, past_by_yq, future_yqs)
    ]
    valid_rows.sort(key=_yq_key, reverse=True)
    top = valid_rows[0] if valid_rows else None

    # 如果近期财报日历里有一条严格更新的已公布记录（或主接口为空但日历已有），优先采用日历记录
    use_cal_as_primary = False
    if cal_past is not None:
        c_yq = _yq_tuple(cal_past)
        if top is None:
            use_cal_as_primary = True
        else:
            t_yq = _yq_tuple(top)
            if c_yq is not None and (t_yq is None or c_yq > t_yq):
                use_cal_as_primary = True

    if top is None and not use_cal_as_primary:
        reason = "Finnhub 暂时没有 {} 的财报记录".format(ticker)
        out = _empty_earnings("unavailable", reason, reason)
        out["next_earnings_date"] = next_date
        return out

    if use_cal_as_primary and cal_past is not None:
        eps_actual = _finite_num(cal_past.get("epsActual"))
        eps_estimate = _finite_num(cal_past.get("epsEstimate"))
        eps_surprise = None if eps_actual is None or eps_estimate is None else eps_actual - eps_estimate
        eps_surprise_pct = _normalize_surprise_pct(None, eps_surprise, eps_estimate)
        period = None   # 日历只有发布日，不拿发布日冒充财季末 period
        year = _safe_int(cal_past.get("year"))
        quarter = _safe_int(cal_past.get("quarter"))
        reported_symbol = _clean_symbol(cal_past.get("symbol"), ticker)
        matched_cal: Optional[Dict[str, Any]] = cal_past
    else:
        assert top is not None
        eps_actual = _finite_num(top.get("actual"))
        eps_estimate = _finite_num(top.get("estimate"))
        eps_surprise = _finite_num(top.get("surprise"))
        if eps_surprise is None and eps_actual is not None and eps_estimate is not None:
            eps_surprise = eps_actual - eps_estimate
        eps_surprise_pct = _normalize_surprise_pct(_finite_num(top.get("surprisePercent")), eps_surprise, eps_estimate)
        period = _valid_iso_date(top.get("period"))
        year = _safe_int(top.get("year"))
        quarter = _safe_int(top.get("quarter"))
        reported_symbol = _clean_symbol(top.get("symbol"), ticker)
        matched_cal = past_by_yq.get((year, quarter)) if (year is not None and quarter is not None) else None

    report_date = _valid_iso_date(matched_cal.get("date")) if matched_cal else None
    report_hour = (matched_cal.get("hour") or None) if matched_cal else None
    within_window: Optional[bool] = None
    if report_date and t_iso:
        diff = (date.fromisoformat(t_iso) - date.fromisoformat(report_date)).days
        within_window = 0 <= diff <= rules["triage"]["earnings_window_days"]

    rev_actual = _finite_num(matched_cal.get("revenueActual")) if matched_cal else None
    rev_estimate = _finite_num(matched_cal.get("revenueEstimate")) if matched_cal else None
    rev_source: Optional[str] = "finnhub" if rev_actual is not None else None
    source = "finnhub"

    if rev_actual is None and yf_revenue is not None:
        yf_res = yf_revenue(ticker, target_date)
        if isinstance(yf_res, tuple) and len(yf_res) == 2:
            yf_val = _finite_num(yf_res[0])
            yf_col = yf_res[1]
            if yf_val is not None and _yfinance_aligned_with_quarter(yf_col, period, report_date):
                rev_actual = yf_val
                rev_source = "yfinance"
                source = "finnhub+yfinance"

    # 绝不拿 yfinance 实际营收与 Finnhub 预期跨源混算超/不及预期百分比
    rev_surprise_pct: Optional[float] = None
    if rev_source == "finnhub" and rev_actual is not None and rev_estimate is not None and rev_estimate > 0:
        rev_surprise_pct = (rev_actual - rev_estimate) / rev_estimate * 100.0

    out = {
        "status": "ok",
        "period": period,
        "year": year,
        "quarter": quarter,
        "report_date": report_date,
        "report_hour": report_hour,
        "within_earnings_window": within_window,
        "reported_symbol": reported_symbol,
        "eps_actual": eps_actual,
        "eps_estimate": eps_estimate,
        "eps_surprise": eps_surprise,
        "eps_surprise_pct": eps_surprise_pct,
        "revenue_status": "ok" if rev_actual is not None else "unavailable",
        "revenue_actual": rev_actual,
        "revenue_estimate": rev_estimate,
        "revenue_surprise_pct": rev_surprise_pct,
        "revenue_source": rev_source,
        "next_earnings_date": next_date,
        "source": source,
        "reason_zh": "",
        "summary_zh": "",
    }
    out["summary_zh"] = _build_earnings_summary(out, ticker)
    return out


def _int_count(val: Any) -> Optional[int]:
    num = _finite_num(val)
    if num is None or num < 0:
        return None
    return int(round(num))


def _parse_analyst(ticker: str, target_date: str, rec_http: Tuple[int, Any]) -> Dict[str, Any]:
    r_status, r_data = rec_http
    if r_status != 200:
        st, reason = _status_from_http(r_status, "分析师评级")
        return _empty_analyst(st, reason, reason)
    if not isinstance(r_data, list):
        reason = "Finnhub 分析师评级返回格式不对，暂时查不到"
        return _empty_analyst("unavailable", reason, reason)

    t_iso = _valid_iso_date(target_date)
    by_period: Dict[str, Dict[str, Any]] = {}
    for row in r_data:
        if not isinstance(row, dict):
            continue
        p = _valid_iso_date(row.get("period"))
        if not p or (t_iso and p > t_iso):
            continue
        vals = [_int_count(row.get(k)) for k in ("strongBuy", "buy", "hold", "sell", "strongSell")]
        if any(v is None for v in vals) or sum(vals) == 0:
            continue
        if p not in by_period:
            by_period[p] = {
                "period": p, "strong_buy": vals[0], "buy": vals[1],
                "hold": vals[2], "sell": vals[3], "strong_sell": vals[4],
            }
    if not by_period:
        reason = "Finnhub 暂时没有 {} 的分析师评级记录".format(ticker)
        return _empty_analyst("unavailable", reason, reason)

    periods = sorted(by_period.keys(), reverse=True)
    cur = by_period[periods[0]]
    prev = by_period[periods[1]] if len(periods) >= 2 else None

    bullish = cur["strong_buy"] + cur["buy"]
    bearish = cur["sell"] + cur["strong_sell"]
    total = bullish + cur["hold"] + bearish
    if prev is not None:
        prev_bullish: Optional[int] = prev["strong_buy"] + prev["buy"]
        prev_bearish: Optional[int] = prev["sell"] + prev["strong_sell"]
        bullish_change: Optional[int] = bullish - prev_bullish
        bearish_change: Optional[int] = bearish - prev_bearish
        prev_period: Optional[str] = prev["period"]
    else:
        prev_bullish = prev_bearish = bullish_change = bearish_change = None
        prev_period = None

    cur_ym = cur["period"][:7]
    if prev_period is None or bullish_change is None:
        chg_txt = "缺少上月对比"
    elif bullish_change == 0:
        chg_txt = "与 {} 持平".format(prev_period[:7])
    else:
        chg_txt = "较 {} {}{} 家".format(
            prev_period[:7], "增加 " if bullish_change > 0 else "减少 ", abs(bullish_change))
    summary = "{} 看多 {} 家（{}），观望 {} 家，看空 {} 家".format(
        cur_ym, bullish, chg_txt, cur["hold"], bearish)

    return {
        "status": "ok",
        "period": cur["period"],
        "prev_period": prev_period,
        "strong_buy": cur["strong_buy"],
        "buy": cur["buy"],
        "hold": cur["hold"],
        "sell": cur["sell"],
        "strong_sell": cur["strong_sell"],
        "bullish": bullish,
        "bearish": bearish,
        "total": total,
        "prev_bullish": prev_bullish,
        "bullish_change": bullish_change,
        "prev_bearish": prev_bearish,
        "bearish_change": bearish_change,
        "source": "finnhub",
        "reason_zh": "",
        "summary_zh": summary,
    }


class _FinnhubSession:
    """同一轮扫描共享的 Finnhub 会话：节流、同股缓存、轻量重试与故障熔断。"""

    def __init__(self, key: str, gap: float, fetch: Fetch, sleep: Callable[[float], None]):
        self.headers = {"X-Finnhub-Token": key}
        self.gap = gap
        self.fetch = fetch
        self.sleep = sleep
        self.calls = 0
        self.auth_error: Optional[int] = None
        self.forbidden_endpoints: Set[str] = set()
        self.rate_limited_tripped = False
        self.outage_status: Optional[int] = None
        self.streak_429 = 0
        self.streak_outage = 0
        self.cache: Dict[Tuple[str, str], Tuple[int, Any]] = {}

    def _raw_call(self, url: str) -> Tuple[int, bytes]:
        if self.calls and self.gap > 0:
            self.sleep(self.gap)
        self.calls += 1
        return self.fetch(url, headers=self.headers)

    def get(self, cache_key: Tuple[str, str], url: str) -> Tuple[int, Any]:
        endpoint = cache_key[0]
        if cache_key in self.cache:
            return self.cache[cache_key]
        if self.auth_error is not None:
            return self.auth_error, None
        if endpoint in self.forbidden_endpoints:
            return 403, None
        if self.rate_limited_tripped:
            return 429, None
        if self.outage_status is not None:
            return self.outage_status, None

        status, body = self._raw_call(url)
        # 轻量单次重试：避免偶发抖动，同时防止持续限流/超时卡死整轮扫描
        if status == 429:
            self.sleep(FINNHUB_RETRY_WAIT_429)
            status, body = self._raw_call(url)
        elif status in FINNHUB_TRANSIENT_STATUSES:
            self.sleep(FINNHUB_RETRY_WAIT_TRANSIENT)
            status, body = self._raw_call(url)

        if status == 401:
            self.auth_error = 401
            res: Tuple[int, Any] = (401, None)
        elif status == 403:
            self.forbidden_endpoints.add(endpoint)
            res = (403, None)
        elif status == 429:
            self.streak_429 += 1
            self.streak_outage = 0
            if self.streak_429 >= FINNHUB_MAX_CONSECUTIVE_429:
                self.rate_limited_tripped = True
            res = (429, None)
        elif status in FINNHUB_TRANSIENT_STATUSES:
            self.streak_outage += 1
            self.streak_429 = 0
            if self.streak_outage >= FINNHUB_MAX_CONSECUTIVE_OUTAGE:
                self.outage_status = status
            res = (status, None)
        elif status == 200:
            self.streak_429 = 0
            self.streak_outage = 0
            try:
                res = (200, json.loads(body.decode("utf-8", "replace")))
            except ValueError:
                res = (JSON_ERROR_STATUS, None)
        else:
            self.streak_429 = 0
            self.streak_outage = 0
            res = (status, None)

        self.cache[cache_key] = res
        return res


def _calendar_bounds(dates: List[str], rules: Dict[str, Any], today: Optional[date] = None) -> Tuple[str, str]:
    now_d = today or date.today()
    valid = [date.fromisoformat(d) for d in dates if _valid_iso_date(d)]
    anchor_lo = min(valid) if valid else now_d
    anchor_hi = max(valid) if valid else now_d
    lookback = rules["triage"]["earnings_window_days"] + 5
    lookahead = rules["enrich"]["calendar_lookahead_days"]
    upper = max(anchor_hi + timedelta(days=lookahead), now_d)
    return (anchor_lo - timedelta(days=lookback)).isoformat(), upper.isoformat()


def skipped_enrichment(reason_zh: str = "按参数跳过财报和分析师查询") -> Dict[str, Any]:
    return {
        "earnings": _empty_earnings("skipped", reason_zh, reason_zh),
        "analyst": _empty_analyst("skipped", reason_zh, reason_zh),
    }


def enrich_candidates(candidates: List[Dict[str, Any]], rules: Dict[str, Any],
                      fetch: Fetch = net.http_get, sleep: Optional[Callable[[float], None]] = None,
                      env: Optional[Dict[str, str]] = None,
                      yf_revenue: Optional[YfRevenueFn] = None,
                      today: Optional[date] = None) -> List[Dict[str, Any]]:
    """原地为一批候选补上 earnings / analyst 及其顶层状态字段；同股跨多天自动复用缓存。"""
    if not candidates:
        return candidates
    env = os.environ if env is None else env
    key = (env.get("FINNHUB_API_KEY") or "").strip()
    if not key:
        reason = "未配置（需设置环境变量 FINNHUB_API_KEY）"
        for c in candidates:
            c["earnings"] = _empty_earnings("not_configured", reason, reason)
            c["analyst"] = _empty_analyst("not_configured", reason, reason)
            c["earnings_status"] = "not_configured"
            c["analyst_status"] = "not_configured"
        return candidates

    sleep_fn = time.sleep if sleep is None else sleep
    yf_fn = _default_yfinance_revenue if yf_revenue is None else yf_revenue
    gap = float(rules["enrich"]["finnhub_min_interval_seconds"])
    session = _FinnhubSession(key, gap, fetch, sleep_fn)
    cal_from, cal_to = _calendar_bounds([c.get("data_date", "") for c in candidates], rules, today=today)
    yf_cache: Dict[Tuple[str, str], Optional[Tuple[float, Optional[str]]]] = {}

    def cached_yf(ticker: str, target_date: str) -> Optional[Tuple[float, Optional[str]]]:
        ck = (ticker, target_date)
        if ck not in yf_cache:
            yf_cache[ck] = yf_fn(ticker, target_date)
        return yf_cache[ck]

    for c in candidates:
        ticker = c["ticker"]
        target_date = c.get("data_date") or ""
        q_sym = urllib.parse.quote(ticker, safe="")
        earn_http = session.get(("earnings", ticker), FINNHUB_EARNINGS_URL.format(sym=q_sym))
        cal_http = session.get(
            ("calendar", ticker),
            FINNHUB_CALENDAR_URL.format(sym=q_sym, frm=cal_from, to=cal_to),
        )
        rec_http = session.get(("rec", ticker), FINNHUB_REC_URL.format(sym=q_sym))

        e = _parse_earnings(ticker, target_date, earn_http, cal_http, rules, cached_yf)
        a = _parse_analyst(ticker, target_date, rec_http)
        c["earnings"] = e
        c["analyst"] = a
        c["earnings_status"] = e["status"]
        c["analyst_status"] = a["status"]
    return candidates


def enrich_ticker(ticker: str, target_date: str, rules: Dict[str, Any],
                  fetch: Fetch = net.http_get, sleep: Optional[Callable[[float], None]] = None,
                  env: Optional[Dict[str, str]] = None,
                  yf_revenue: Optional[YfRevenueFn] = None,
                  today: Optional[date] = None) -> Dict[str, Any]:
    """查询单只股票的财报数字和分析师态度。"""
    item: Dict[str, Any] = {"ticker": ticker, "data_date": target_date}
    enrich_candidates([item], rules, fetch=fetch, sleep=sleep, env=env, yf_revenue=yf_revenue, today=today)
    return {"earnings": item["earnings"], "analyst": item["analyst"]}
