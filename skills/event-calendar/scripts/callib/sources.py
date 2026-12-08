"""四大数据源抓取、解析、并发加速与 Nasdaq 日期/夏令时双自校准（纯标准库）。

数据源：
1. 美联储官网 FOMC 日程页（免费，免钥匙，黄金锚点）
2. Nasdaq 宏观经济日历 API（免费，免钥匙，并发抓取 + 日期偏移与夏令时时间双校准）
3. Finnhub 财报日历 API（选配 FINNHUB_API_KEY，并发抓取）
4. Massive 除息日 API（选配 MASSIVE_API_KEY，并发抓取）

设计铁律：
- 任何单源失败、部分日期失败或未配置钥匙绝不悄无声息伪装成「无事件」，必须如实上报状态与缺失项。
- 绝不在日志、报错或返回值中泄露任何 API Key。
"""

import concurrent.futures
import datetime
import html as html_lib
import json
import math
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Set, Tuple

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15
NASDAQ_WORKERS = 5
TICKER_WORKERS = 4

FOMC_URL = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
NASDAQ_ECON_URL = "https://api.nasdaq.com/api/calendar/economicevents"
FINNHUB_EARNINGS_URL = "https://finnhub.io/api/v1/calendar/earnings"
MASSIVE_DIVIDENDS_URL = "https://api.massive.com/v3/reference/dividends"

_MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_PANEL_HEADING_RE = re.compile(r"panel-heading[^>]*>.*?(\d{4})\s+FOMC\s+Meetings", re.S | re.I)
_PANEL_FALLBACK_RE = re.compile(r"(\d{4})\s+FOMC\s+Meetings", re.I)
_FOMC_ROW_SPLIT_RE = re.compile(r'<div[^>]*class="[^"]*fomc-meeting(?:\s|")[^>]*>', re.I)
_FOMC_MONTH_RE = re.compile(r'fomc-meeting__month[^>]*>.*?<strong[^>]*>(.*?)</strong>', re.S | re.I)
_FOMC_DATE_RE = re.compile(r'fomc-meeting__date[^>]*>(.*?)</div>', re.S | re.I)
_LEADING_DAYS_RE = re.compile(r"^\s*(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?")
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


class SourceError(RuntimeError):
    """单个数据源拉取或解析异常（不含密钥信息）。"""

    def __init__(self, message: str, short_code: str = "ERROR"):
        super().__init__(message)
        self.short_code = short_code


def _us_dst_bounds(year: int) -> Tuple[datetime.date, datetime.date]:
    mar1 = datetime.date(year, 3, 1)
    first_sun_mar = mar1 + datetime.timedelta(days=(6 - mar1.weekday()) % 7)
    dst_start = first_sun_mar + datetime.timedelta(days=7)

    nov1 = datetime.date(year, 11, 1)
    dst_end = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
    return dst_start, dst_end


def _is_us_dst(d: datetime.date) -> bool:
    dst_start, dst_end = _us_dst_bounds(d.year)
    return dst_start <= d < dst_end


def _http_get_text(
    url: str, headers: Optional[Dict[str, str]] = None, timeout: int = DEFAULT_TIMEOUT
) -> str:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, text/html, */*",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        safe_base = url.split("?", 1)[0]
        raise SourceError(
            "接口返回 HTTP {} ({})".format(exc.code, safe_base),
            short_code="HTTP {}".format(exc.code),
        ) from exc
    except Exception as exc:
        safe_base = url.split("?", 1)[0]
        raise SourceError(
            "请求接口失败: {} ({})".format(type(exc).__name__, safe_base),
            short_code=type(exc).__name__,
        ) from exc


def _http_get_json(
    url: str, headers: Optional[Dict[str, str]] = None, timeout: int = DEFAULT_TIMEOUT
) -> Dict[str, Any]:
    raw = _http_get_text(url, headers=headers, timeout=timeout)
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        safe_base = url.split("?", 1)[0]
        raise SourceError("返回内容不是合法 JSON ({})".format(safe_base), short_code="JSONError") from exc
    if not isinstance(obj, dict):
        safe_base = url.split("?", 1)[0]
        raise SourceError("返回顶层不是 JSON 对象 ({})".format(safe_base), short_code="BadPayload")
    return obj


def _clean_text(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    s = html_lib.unescape(str(raw))
    s = _TAG_STRIP_RE.sub("", s)
    s = s.replace("\xa0", " ").strip()
    if not s or s in ("--", "N/A", "-"):
        return None
    return re.sub(r"\s+", " ", s)


def _safe_float(raw: Any) -> Optional[float]:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    try:
        val = float(str(raw).replace(",", "").strip())
        return val if math.isfinite(val) else None
    except ValueError:
        return None


def _parse_month_num(token: str) -> Optional[int]:
    t = re.sub(r"[^a-zA-Z]", "", (token or "")).lower()
    return _MONTH_MAP.get(t)


def parse_fomc_html(html_text: str) -> List[Dict[str, Any]]:
    """解析美联储官网 FOMC 会议 HTML。

    加固项：
    - 先剥离 HTML 注释；
    - 优先锚定 panel-heading 切分各年份面板（无死代码）；
    - 按单条 fomc-meeting 行块分别匹配 month/date，彻底杜绝缺字段时的跨行吞噬；
    - 行首提取日期区间，杜绝括号脚注如 '16-17* (1)' 中的数字污染日期；
    - 支持 en-dash/em-dash、过滤 canceled/unscheduled、校验会议跨度 0~5 天。
    """
    if not html_text:
        return []
    cleaned_html = _HTML_COMMENT_RE.sub("", html_text)
    matches = list(_PANEL_HEADING_RE.finditer(cleaned_html))
    if not matches:
        matches = list(_PANEL_FALLBACK_RE.finditer(cleaned_html))
    if not matches:
        return []

    events = []
    seen_keys = set()
    for i, m in enumerate(matches):
        year = int(m.group(1))
        start_pos = m.end()
        end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(cleaned_html)
        section = cleaned_html[start_pos:end_pos]

        # 按单条会议行块切分；若最小精简片段未包 fomc-meeting 容器，再回退到按 month 切块
        row_chunks = _FOMC_ROW_SPLIT_RE.split(section)
        if len(row_chunks) > 1:
            blocks = row_chunks[1:]
        else:
            month_splits = re.split(r'(?=<div[^>]*fomc-meeting__month)', section, flags=re.I)
            blocks = [b for b in month_splits if "fomc-meeting__month" in b.lower()]

        for block in blocks:
            mm = _FOMC_MONTH_RE.search(block)
            dm = _FOMC_DATE_RE.search(block)
            if not mm or not dm:
                continue
            month_raw = _clean_text(mm.group(1))
            date_raw = _clean_text(dm.group(1))
            if not month_raw or not date_raw:
                continue

            lower_date = date_raw.lower()
            if "unscheduled" in lower_date or "cancel" in lower_date:
                continue
            has_sep = "*" in date_raw
            is_notation = "notation" in lower_date

            month_parts = [p.strip() for p in re.split(r"[/\-–—]", month_raw) if p.strip()]
            m_nums = [_parse_month_num(p) for p in month_parts]
            m_nums = [n for n in m_nums if n is not None]
            if not m_nums:
                continue

            dm_lead = _LEADING_DAYS_RE.match(date_raw)
            if not dm_lead:
                continue
            start_day = int(dm_lead.group(1))
            end_day = int(dm_lead.group(2)) if dm_lead.group(2) else start_day

            start_month = m_nums[0]
            end_month = m_nums[-1]
            end_year = year
            if len(m_nums) == 1 and end_day < start_day:
                end_month = start_month + 1
                if end_month > 12:
                    end_month = 1
                    end_year = year + 1
            elif len(m_nums) >= 2 and end_month < start_month:
                end_year = year + 1

            try:
                start_dt = datetime.date(year, start_month, start_day)
                end_dt = datetime.date(end_year, end_month, end_day)
            except ValueError:
                continue

            span = (end_dt - start_dt).days
            if span < 0 or span > 5:
                continue

            decision_date = end_dt.isoformat()
            key = (decision_date, is_notation)
            if key in seen_keys:
                continue
            seen_keys.add(key)

            title = (
                "美联储 FOMC 临时通讯投票（Notation Vote）"
                if is_notation
                else (
                    "美联储 FOMC 利率决议 + 经济预测/点阵图（SEP）"
                    if has_sep
                    else "美联储 FOMC 利率决议"
                )
            )
            events.append(
                {
                    "date": decision_date,
                    "meeting_start": start_dt.isoformat(),
                    "meeting_end": end_dt.isoformat(),
                    "time_et": None if is_notation else "14:00",
                    "category": "macro",
                    "subtype": "fomc",
                    "importance": "medium" if is_notation else "high",
                    "title": title,
                    "has_sep": has_sep,
                    "ticker": None,
                    "source": "federalreserve.gov",
                    "details": {
                        "raw_month": month_raw,
                        "raw_date": date_raw,
                    },
                }
            )
    events.sort(key=lambda e: e["date"])
    return events


def fetch_fomc_events(timeout: int = DEFAULT_TIMEOUT) -> List[Dict[str, Any]]:
    html_text = _http_get_text(FOMC_URL, timeout=timeout)
    events = parse_fomc_html(html_text)
    if not events:
        raise SourceError("美联储官网 FOMC 页面未解析出任何会议记录", short_code="EmptyFOMC")
    return events


def parse_nasdaq_econ_payload(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """从 Nasdaq 宏观经济日历单日返回中提取美国（United States）事件。"""
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    rows = data.get("rows")
    if not isinstance(rows, list):
        return []
    us_rows = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        country = _clean_text(row.get("country"))
        if country != "United States":
            continue
        name = _clean_text(row.get("eventName"))
        if not name:
            continue
        time_raw = _clean_text(row.get("gmt"))
        time_raw_norm = time_raw if (time_raw and re.match(r"^\d{1,2}:\d{2}$", time_raw)) else None
        if time_raw_norm and len(time_raw_norm) == 4:
            time_raw_norm = "0" + time_raw_norm
        us_rows.append(
            {
                "event_name": name,
                "time_et": time_raw_norm,
                "actual": _clean_text(row.get("actual")),
                "consensus": _clean_text(row.get("consensus")),
                "previous": _clean_text(row.get("previous")),
                "description": _clean_text(row.get("description")),
            }
        )
    return us_rows


def _detect_day_hour_shift(real_date: datetime.date, rows: List[Dict[str, Any]]) -> int:
    """校准 Nasdaq `gmt` 字段在夏令时按固定 EST (UTC-5) 输出导致早 1 小时的问题。

    优先用当日已知绝对固定墙钟时间的美国宏观锚点自检（CPI/NFP/PPI/初请 = 08:30 ET，FOMC = 14:00 ET）：
    - 若锚点显示 07:30（或 FOMC 显示 13:00）→ 确认为 +1 小时偏移；
    - 若锚点已显示 08:30（或 14:00）→ 确认为 0 小时偏移（无需再加）；
    - 无锚点时：冬令时返回 0，夏令时按实测规律（Nasdaq 固定输出 EST）返回 +1。
    """
    anchor_checks = [
        (re.compile(r"^(core\s+)?(cpi|ppi)(\b|,|\s)|^initial jobless claims\b|\bnon-?farm payrolls\b", re.I), 8, 30),
        (re.compile(r"\b(fed interest rate decision|fomc statement|fomc\s+(?:meeting\s+)?minutes)\b", re.I), 14, 0),
    ]
    for row in rows:
        t = row.get("time_et")
        if not t:
            continue
        for pat, exp_h, exp_m in anchor_checks:
            if pat.search(row["event_name"]):
                try:
                    hh, mm = [int(x) for x in t.split(":", 1)]
                except ValueError:
                    continue
                if mm == exp_m:
                    diff = exp_h - hh
                    if diff in (-1, 0, 1):
                        return diff
    return 1 if _is_us_dst(real_date) else 0


def _apply_hour_shift_to_rows(
    real_date: datetime.date, rows: List[Dict[str, Any]]
) -> List[Tuple[datetime.date, Dict[str, Any]]]:
    """对单日全部 Nasdaq 事件应用小时校准并正确处理跨午夜日期进位。"""
    hour_shift = _detect_day_hour_shift(real_date, rows)
    result: List[Tuple[datetime.date, Dict[str, Any]]] = []
    for row in rows:
        new_row = dict(row)
        target_date = real_date
        t = new_row.get("time_et")
        if t and hour_shift != 0:
            try:
                hh, mm = [int(x) for x in t.split(":", 1)]
                dt = datetime.datetime(real_date.year, real_date.month, real_date.day, hh, mm) + datetime.timedelta(
                    hours=hour_shift
                )
                target_date = dt.date()
                new_row["time_et"] = "{:02d}:{:02d}".format(dt.hour, dt.minute)
            except ValueError:
                pass
        result.append((target_date, new_row))
    return result


def detect_nasdaq_date_offset(
    raw_by_req_date: Dict[str, List[Dict[str, Any]]],
    fomc_decision_dates: Optional[Set[str]] = None,
) -> Tuple[int, str, bool]:
    """自动校准 Nasdaq 宏观日历的日期偏移（美东真实日期 = 请求日期 + offset）。

    返回 (offset, calibration_note, is_verified)。
    校准策略（按置信度由高到低）：
    1. FOMC 黄金锚点：用 Fed Interest Rate Decision / FOMC Statement 精确锁定 offset ∈ {-1, 0, +1}；
    2. 周末空档对比（兼容偶发 1 条访谈与节假日周一，支持 {-1, 0, +1} 三种模式）；
    3. 保底经验值 -1（标注未交叉复验）。
    """
    fomc_dates = fomc_decision_dates or set()
    if fomc_dates:
        for req_s, rows in sorted(raw_by_req_date.items()):
            if any(
                "fed interest rate decision" in r["event_name"].lower()
                or "fomc statement" in r["event_name"].lower()
                for r in rows
            ):
                req_d = datetime.date.fromisoformat(req_s)
                if req_s in fomc_dates:
                    return 0, "FOMC 黄金锚点确认无偏移 (offset=0)", True
                if (req_d - datetime.timedelta(days=1)).isoformat() in fomc_dates:
                    return -1, "FOMC 黄金锚点确认 Nasdaq 存在 -1 天偏移（已自动校正）", True
                if (req_d + datetime.timedelta(days=1)).isoformat() in fomc_dates:
                    return 1, "FOMC 黄金锚点确认 Nasdaq 存在 +1 天偏移（已自动校正）", True

    # 周末空档探测（按周分组统计 Fri/Sat/Sun/Mon 的事件数，容忍单日偶发 1 条非核心事件）
    by_wd: Dict[int, List[int]] = {4: [], 5: [], 6: [], 0: []}
    for req_s, rows in raw_by_req_date.items():
        wd = datetime.date.fromisoformat(req_s).weekday()
        if wd in by_wd:
            by_wd[wd].append(len(rows))

    def _avg(lst: List[int]) -> float:
        return sum(lst) / float(len(lst)) if lst else -1.0

    sat_avg, sun_avg, mon_avg, fri_avg = _avg(by_wd[5]), _avg(by_wd[6]), _avg(by_wd[0]), _avg(by_wd[4])
    if by_wd[5] and by_wd[6] and by_wd[0]:
        # offset = -1: 周日+周一几乎无数据，周六却有大量常规数据（周五事件）
        if sat_avg >= 3.0 and sun_avg <= 1.0 and mon_avg <= 1.0:
            return -1, "周末空档校验确认 Nasdaq 存在 -1 天偏移（已自动校正）", True
        # offset = 0: 周六+周日几乎无数据，周一有常规数据
        if sat_avg <= 1.0 and sun_avg <= 1.0 and mon_avg >= 2.0:
            return 0, "周末空档校验确认 Nasdaq 无偏移 (offset=0)", True
    if by_wd[4] and by_wd[5] and by_wd[6]:
        # offset = +1: 周五+周六无数据，周日有大量常规数据（周一事件）
        if fri_avg <= 1.0 and sat_avg <= 1.0 and sun_avg >= 3.0:
            return 1, "周末空档校验确认 Nasdaq 存在 +1 天偏移（已自动校正）", True

    return -1, "按已验证经验默认校正 -1 天偏移（窗口内无有效锚点供交叉复验）", False


def _fetch_nasdaq_dates_concurrent(
    dates: List[datetime.date], timeout: int = DEFAULT_TIMEOUT
) -> Tuple[Dict[str, List[Dict[str, Any]]], List[str]]:
    """使用有限线程池并发抓取多日 Nasdaq 宏观日历，返回 (成功映射, 失败日期列表)。"""
    raw_by_req: Dict[str, List[Dict[str, Any]]] = {}
    failed_reqs: List[str] = []

    def _fetch_one(d: datetime.date) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        ds = d.isoformat()
        url = "{}?date={}".format(NASDAQ_ECON_URL, ds)
        try:
            payload = _http_get_json(url, timeout=timeout)
            return ds, parse_nasdaq_econ_payload(payload)
        except SourceError:
            return ds, None

    workers = min(NASDAQ_WORKERS, max(1, len(dates)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_fetch_one, d) for d in dates]
        for fut in concurrent.futures.as_completed(futures):
            ds, rows = fut.result()
            if rows is None:
                failed_reqs.append(ds)
            else:
                raw_by_req[ds] = rows
    failed_reqs.sort()
    return raw_by_req, failed_reqs


def fetch_nasdaq_macro_window(
    start_date: datetime.date,
    end_date: datetime.date,
    fomc_decision_dates: Optional[Set[str]] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Tuple[Dict[str, List[Dict[str, Any]]], int, str, List[str]]:
    """并发拉取 [start_date, end_date] 美东宏观经济日历，自动校准日期偏移与夏令时时间，并如实回报失败日期。

    返回 (calibrated_by_real_date, offset, note, missing_target_dates)。
    """
    # 首尾各扩 1 天 [start_date - 1, end_date + 1]，确保 offset ∈ {-1, 0, +1} 绝不漏掉首尾任何一天（含 0DTE）
    req_start = start_date - datetime.timedelta(days=1)
    req_end = end_date + datetime.timedelta(days=1)
    req_dates: List[datetime.date] = []
    cur = req_start
    while cur <= req_end:
        req_dates.append(cur)
        cur += datetime.timedelta(days=1)

    raw_by_req, failed_reqs = _fetch_nasdaq_dates_concurrent(req_dates, timeout=timeout)
    if not raw_by_req:
        raise SourceError("Nasdaq 宏观日历全部日期请求失败", short_code="AllFailed")

    offset, note, verified = detect_nasdaq_date_offset(raw_by_req, fomc_decision_dates=fomc_decision_dates)

    # 若窗口较短且未命中 FOMC/周末锚点，按需补拉最近一个周六~周一探针（最多 3 个并发请求）
    if not verified:
        days_since_sat = (start_date.weekday() - 5) % 7
        probe_sat = start_date - datetime.timedelta(days=days_since_sat)
        probes = [
            probe_sat + datetime.timedelta(days=delta)
            for delta in (0, 1, 2)
            if (probe_sat + datetime.timedelta(days=delta)).isoformat() not in raw_by_req
            and (probe_sat + datetime.timedelta(days=delta)).isoformat() not in failed_reqs
        ]
        if probes:
            extra_ok, _ = _fetch_nasdaq_dates_concurrent(probes, timeout=timeout)
            raw_by_req.update(extra_ok)
            offset, note, verified = detect_nasdaq_date_offset(raw_by_req, fomc_decision_dates=fomc_decision_dates)

    # 计算目标窗口 [start_date, end_date] 内实际缺失（失败）的真实美东日期
    failed_req_set = set(failed_reqs)
    missing_target_dates: List[str] = []
    cur_t = start_date
    while cur_t <= end_date:
        needed_req = (cur_t - datetime.timedelta(days=offset)).isoformat()
        if needed_req in failed_req_set or needed_req not in raw_by_req:
            missing_target_dates.append(cur_t.isoformat())
        cur_t += datetime.timedelta(days=1)

    total_target_days = (end_date - start_date).days + 1
    if len(missing_target_dates) == total_target_days:
        raise SourceError("Nasdaq 宏观日历目标窗口内全部日期拉取失败", short_code="WindowFailed")

    # 校准日期偏移 + 夏令时小时校准并按目标窗口过滤
    calibrated: Dict[str, List[Dict[str, Any]]] = {}
    for req_s, rows in sorted(raw_by_req.items()):
        base_real_d = datetime.date.fromisoformat(req_s) + datetime.timedelta(days=offset)
        shifted_pairs = _apply_hour_shift_to_rows(base_real_d, rows)
        for final_d, row in shifted_pairs:
            if start_date <= final_d <= end_date:
                calibrated.setdefault(final_d.isoformat(), []).append(row)

    return calibrated, offset, note, missing_target_dates


def parse_finnhub_earnings_payload(
    payload: Dict[str, Any],
    tickers_filter: Optional[Set[str]] = None,
    start_date: Optional[datetime.date] = None,
    end_date: Optional[datetime.date] = None,
) -> List[Dict[str, Any]]:
    items = payload.get("earningsCalendar")
    if not isinstance(items, list):
        return []
    hour_map = {"bmo": "盘前(BMO)", "amc": "盘后(AMC)", "dmh": "盘中(DMH)"}
    out = []
    seen = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        sym = str(it.get("symbol") or "").strip().upper()
        dt_s = str(it.get("date") or "").strip()
        if not sym or not dt_s:
            continue
        try:
            dt_obj = datetime.date.fromisoformat(dt_s)
        except ValueError:
            continue
        if dt_obj.isoformat() != dt_s:
            continue
        if start_date and dt_obj < start_date:
            continue
        if end_date and dt_obj > end_date:
            continue
        if tickers_filter and sym not in tickers_filter:
            continue
        key = (sym, dt_s)
        if key in seen:
            continue
        seen.add(key)
        hr_code = str(it.get("hour") or "").strip().lower()
        hr_label = hour_map.get(hr_code, "时段未明")
        q = it.get("quarter")
        yr = it.get("year")
        period = "FY{} Q{}".format(yr, q) if (yr and q) else "季度未明"
        out.append(
            {
                "date": dt_s,
                "time_et": "08:00" if hr_code == "bmo" else ("16:05" if hr_code == "amc" else None),
                "session_label": hr_label,
                "category": "earnings",
                "subtype": "earnings",
                "importance": "high",
                "ticker": sym,
                "title": "{} 财报发布（{}，{}）".format(sym, period, hr_label),
                "source": "finnhub",
                "details": {
                    "quarter": q,
                    "year": yr,
                    "hour": hr_code or None,
                    "eps_estimate": _safe_float(it.get("epsEstimate")),
                    "revenue_estimate": _safe_float(it.get("revenueEstimate")),
                },
            }
        )
    out.sort(key=lambda e: (e["date"], e["ticker"]))
    return out


def fetch_finnhub_earnings(
    tickers: List[str],
    start_date: datetime.date,
    end_date: datetime.date,
    api_key: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    key = api_key if api_key is not None else os.environ.get("FINNHUB_API_KEY", "").strip()
    if not key:
        return [], {"status": "unconfigured", "note": "未配置 FINNHUB_API_KEY，已跳过财报日历查询"}
    if not tickers:
        return [], {"status": "skipped", "note": "未指定股票代码，无需查询个股财报"}

    all_events: List[Dict[str, Any]] = []
    failed_details: List[str] = []
    headers = {"X-Finnhub-Token": key}

    def _one(sym: str) -> Tuple[str, Optional[List[Dict[str, Any]]], Optional[str]]:
        params = urllib.parse.urlencode(
            {"from": start_date.isoformat(), "to": end_date.isoformat(), "symbol": sym}
        )
        url = "{}?{}".format(FINNHUB_EARNINGS_URL, params)
        try:
            payload = _http_get_json(url, headers=headers, timeout=timeout)
            return sym, parse_finnhub_earnings_payload(payload, {sym}, start_date, end_date), None
        except SourceError as exc:
            return sym, None, exc.short_code

    workers = min(TICKER_WORKERS, max(1, len(tickers)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for sym, evs, err_code in pool.map(_one, tickers):
            if evs is None:
                failed_details.append("{}({})".format(sym, err_code or "ERR"))
            else:
                all_events.extend(evs)

    if len(failed_details) == len(tickers):
        return [], {"status": "error", "note": "Finnhub 财报日历全部请求失败: {}".format(", ".join(failed_details))}
    if failed_details:
        return all_events, {
            "status": "partial",
            "note": "Finnhub 部分标的失败: {}，其余正常".format(", ".join(failed_details)),
        }
    return all_events, {"status": "ok", "note": "已查 {} 只标的财报日历".format(len(tickers))}


def parse_massive_dividends_payload(
    payload: Dict[str, Any], ticker: str, start_date: datetime.date, end_date: datetime.date
) -> List[Dict[str, Any]]:
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    sym_target = ticker.strip().upper()
    out = []
    seen = set()
    for it in results:
        if not isinstance(it, dict):
            continue
        item_sym = str(it.get("ticker") or sym_target).strip().upper()
        if item_sym != sym_target:
            continue
        ex_date_s = str(it.get("ex_dividend_date") or "").strip()
        if not ex_date_s:
            continue
        try:
            ex_d = datetime.date.fromisoformat(ex_date_s)
        except ValueError:
            continue
        if ex_d.isoformat() != ex_date_s or not (start_date <= ex_d <= end_date):
            continue
        amt = _safe_float(it.get("cash_amount"))
        if amt is not None and amt <= 0:
            amt = None
        cur = str(it.get("currency") or "USD").strip().upper()
        pay_date = str(it.get("pay_date") or "").strip() or None
        div_type = str(it.get("dividend_type") or "").strip() or None
        key = (sym_target, ex_date_s, div_type, round(amt, 6) if amt is not None else None)
        if key in seen:
            continue
        seen.add(key)
        amt_str = "{:.4f}".format(amt).rstrip("0").rstrip(".") if amt is not None else "金额未明"
        out.append(
            {
                "date": ex_date_s,
                "time_et": None,
                "category": "dividend",
                "subtype": "ex_dividend",
                "importance": "medium",
                "ticker": sym_target,
                "title": "{} 除息日（每股 {} {}，派息日 {}）".format(
                    sym_target, amt_str, cur, pay_date or "未明"
                ),
                "source": "massive",
                "details": {
                    "cash_amount": amt,
                    "currency": cur,
                    "pay_date": pay_date,
                    "declaration_date": it.get("declaration_date"),
                    "dividend_type": div_type,
                },
            }
        )
    out.sort(key=lambda e: e["date"])
    return out


def fetch_massive_dividends(
    tickers: List[str],
    start_date: datetime.date,
    end_date: datetime.date,
    api_key: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    key = api_key if api_key is not None else os.environ.get("MASSIVE_API_KEY", "").strip()
    if not key:
        return [], {"status": "unconfigured", "note": "未配置 MASSIVE_API_KEY，已跳过除息日查询"}
    if not tickers:
        return [], {"status": "skipped", "note": "未指定股票代码，无需查询个股除息日"}

    all_events: List[Dict[str, Any]] = []
    failed_details: List[str] = []
    headers = {"Authorization": "Bearer " + key}

    def _one(sym: str) -> Tuple[str, Optional[List[Dict[str, Any]]], Optional[str]]:
        params = urllib.parse.urlencode(
            {
                "ticker": sym,
                "ex_dividend_date.gte": start_date.isoformat(),
                "ex_dividend_date.lte": end_date.isoformat(),
                "limit": "100",
            }
        )
        url = "{}?{}".format(MASSIVE_DIVIDENDS_URL, params)
        try:
            payload = _http_get_json(url, headers=headers, timeout=timeout)
            return sym, parse_massive_dividends_payload(payload, sym, start_date, end_date), None
        except SourceError as exc:
            return sym, None, exc.short_code

    workers = min(TICKER_WORKERS, max(1, len(tickers)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        for sym, evs, err_code in pool.map(_one, tickers):
            if evs is None:
                failed_details.append("{}({})".format(sym, err_code or "ERR"))
            else:
                all_events.extend(evs)

    if len(failed_details) == len(tickers):
        return [], {"status": "error", "note": "Massive 除息日接口全部请求失败: {}".format(", ".join(failed_details))}
    if failed_details:
        return all_events, {
            "status": "partial",
            "note": "Massive 部分标的除息日失败: {}，其余正常".format(", ".join(failed_details)),
        }
    return all_events, {"status": "ok", "note": "已查 {} 只标的除息日".format(len(tickers))}
