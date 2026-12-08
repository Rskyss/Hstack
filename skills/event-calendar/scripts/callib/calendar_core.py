"""事件分级、合并去重、美东/北京双时区换算、全窗口防撞车检测与中文渲染。"""

import datetime
import math
import re
from typing import Any, Dict, List, Optional, Tuple


def _us_dst_bounds(year: int) -> Tuple[datetime.date, datetime.date]:
    mar1 = datetime.date(year, 3, 1)
    first_sun_mar = mar1 + datetime.timedelta(days=(6 - mar1.weekday()) % 7)
    dst_start = first_sun_mar + datetime.timedelta(days=7)

    nov1 = datetime.date(year, 11, 1)
    dst_end = nov1 + datetime.timedelta(days=(6 - nov1.weekday()) % 7)
    return dst_start, dst_end


def is_us_dst(d: datetime.date) -> bool:
    dst_start, dst_end = _us_dst_bounds(d.year)
    return dst_start <= d < dst_end


def today_et(now_utc: Optional[datetime.datetime] = None) -> datetime.date:
    if now_utc is None:
        now_utc = datetime.datetime.now(datetime.timezone.utc)
    elif now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=datetime.timezone.utc)
    else:
        now_utc = now_utc.astimezone(datetime.timezone.utc)
    dst_start, dst_end = _us_dst_bounds(now_utc.year)
    start_utc = datetime.datetime(dst_start.year, dst_start.month, dst_start.day, 7, 0, tzinfo=datetime.timezone.utc)
    end_utc = datetime.datetime(dst_end.year, dst_end.month, dst_end.day, 6, 0, tzinfo=datetime.timezone.utc)
    offset_hours = -4 if start_utc <= now_utc < end_utc else -5
    return (now_utc + datetime.timedelta(hours=offset_hours)).date()


def et_to_beijing_label(date_iso: str, time_et: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """将美东日期+当地墙钟时间转换为美东标签与北京时间标签（自动识别夏令时+12h / 冬令时+13h）。"""
    if not time_et:
        return None, None
    try:
        d = datetime.date.fromisoformat(date_iso)
        hh, mm = [int(x) for x in time_et.split(":", 1)]
        et_dt = datetime.datetime(d.year, d.month, d.day, hh, mm)
    except ValueError:
        return None, None
    tz_label = "EDT" if is_us_dst(d) else "EST"
    diff_hours = 12 if is_us_dst(d) else 13
    bj_dt = et_dt + datetime.timedelta(hours=diff_hours)
    et_str = "{} {:02d}:{:02d} {}".format(date_iso, hh, mm, tz_label)
    bj_str = "{} {:02d}:{:02d} 北京".format(bj_dt.strftime("%Y-%m-%d"), bj_dt.hour, bj_dt.minute)
    return et_str, bj_str


# 高影响 / 中影响美国宏观事件分类与归并规则（含常见全称与别名）
_MACRO_RULES: List[Tuple[str, str, str, re.Pattern]] = [
    (
        "fomc",
        "high",
        "美联储 FOMC 利率决议与政策声明",
        re.compile(r"\b(fed interest rate decision|fomc statement|fomc economic projections|fomc press conference)\b", re.I),
    ),
    (
        "fomc_minutes",
        "high",
        "美联储 FOMC 会议纪要",
        re.compile(r"\bfomc\s+(?:meeting\s+)?minutes\b", re.I),
    ),
    (
        "cpi",
        "high",
        "美国 CPI / 核心 CPI 通胀数据",
        re.compile(r"^(core\s+)?(cpi(\b|,|\s)|consumer price index\b)", re.I),
    ),
    (
        "nfp",
        "high",
        "美国非农就业与失业率（NFP）",
        re.compile(r"\b(non-?farm payrolls|unemployment rate|average hourly earnings)\b", re.I),
    ),
    (
        "pce",
        "high",
        "美国 PCE / 核心 PCE 物价指数",
        re.compile(r"^(core\s+)?(pce\s+price\s+index\b|personal consumption expenditures\b)", re.I),
    ),
    (
        "ppi",
        "high",
        "美国 PPI / 核心 PPI 生产者物价",
        re.compile(r"^(core\s+)?(ppi(\b|\s)|producer price index\b)", re.I),
    ),
    (
        "gdp",
        "high",
        "美国 GDP 季度增速",
        re.compile(r"^gdp\b", re.I),
    ),
    (
        "retail",
        "high",
        "美国零售销售（Retail Sales）",
        re.compile(r"^(core\s+)?retail sales\b", re.I),
    ),
    (
        "fed_chair_testimony",
        "high",
        "美联储主席国会听证会",
        re.compile(r"\bfed\s+chair\b.*\btestif", re.I),
    ),
    (
        "jobless",
        "medium",
        "美国当周初请失业金人数",
        re.compile(r"^initial jobless claims\b", re.I),
    ),
    (
        "ism",
        "medium",
        "美国 ISM 制造业/服务业 PMI",
        re.compile(r"^ism\s+(manufacturing|non-manufacturing|services)\s+pmi\b", re.I),
    ),
    (
        "adp",
        "medium",
        "美国 ADP 就业数据",
        re.compile(r"^adp\s+nonfarm\s+employment\b|^adp\s+employment\s+change(?!\s+weekly)\b", re.I),
    ),
    (
        "consumer_sent",
        "medium",
        "美国消费者信心指数",
        re.compile(r"\b(michigan consumer sentiment|cb consumer confidence)\b", re.I),
    ),
    (
        "fed_speech",
        "medium",
        "美联储官员公开讲话",
        re.compile(r"\b(fed\b.*\bspeaks|fomc member\b.*\bspeaks|powell speaks)\b", re.I),
    ),
]


def _pick_representative_items(raw_items: List[Dict[str, Any]], max_items: int = 5) -> List[Dict[str, Any]]:
    """同日同组子指标优先保留带预期值（consensus）与不同名称的核心代表项，避免重复名截断主体指标。"""
    # 先按（是否有预期值, 名字长度短优先）排序，再做名称多样性优先选取
    ranked = sorted(
        raw_items,
        key=lambda x: (0 if x.get("consensus") else 1, len(x.get("name") or "")),
    )
    picked: List[Dict[str, Any]] = []
    seen_names: Dict[str, int] = {}
    # 第一轮：每个不同名称最多先取 1 条（优先保 Core CPI + CPI 各有一条）
    for it in ranked:
        nm = it["name"]
        if nm not in seen_names:
            seen_names[nm] = 1
            picked.append(it)
            if len(picked) >= max_items:
                return picked
    # 第二轮：还有空位再补同名的第二口径（如月率+年率）
    for it in ranked:
        if it in picked:
            continue
        nm = it["name"]
        if seen_names.get(nm, 0) < 2:
            seen_names[nm] = seen_names.get(nm, 0) + 1
            picked.append(it)
            if len(picked) >= max_items:
                return picked
    return picked


def classify_and_merge_nasdaq_macro(
    calibrated_by_date: Dict[str, List[Dict[str, Any]]],
    include_medium: bool = False,
    fomc_dates_already_covered: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """将 Nasdaq 单日原始美国宏观事件按重要度过滤，并将同日同类子指标合并成清晰单条事件。"""
    covered_fomc = fomc_dates_already_covered or set()
    events: List[Dict[str, Any]] = []

    for date_iso in sorted(calibrated_by_date.keys()):
        rows = calibrated_by_date[date_iso]
        grouped: Dict[str, Dict[str, Any]] = {}
        raw_items_map: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            name = row["event_name"]
            matched = None
            for subtype, importance, title_zh, pat in _MACRO_RULES:
                if pat.search(name):
                    matched = (subtype, importance, title_zh)
                    break
            if not matched:
                continue
            subtype, importance, title_zh = matched
            if importance == "medium" and not include_medium:
                continue
            if subtype == "fomc" and date_iso in covered_fomc:
                continue

            if subtype not in grouped:
                grouped[subtype] = {
                    "date": date_iso,
                    "time_et": row.get("time_et"),
                    "category": "macro",
                    "subtype": subtype,
                    "importance": importance,
                    "ticker": None,
                    "title": title_zh,
                    "source": "nasdaq_econ",
                    "details": {"items": []},
                }
                raw_items_map[subtype] = []
            g = grouped[subtype]
            if not g["time_et"] and row.get("time_et"):
                g["time_et"] = row["time_et"]
            raw_items_map[subtype].append(
                {
                    "name": name,
                    "consensus": row.get("consensus"),
                    "previous": row.get("previous"),
                    "actual": row.get("actual"),
                }
            )
        for subtype, g in grouped.items():
            g["details"]["items"] = _pick_representative_items(raw_items_map[subtype], max_items=5)
            events.append(g)

    events.sort(key=lambda e: (e["date"], e.get("time_et") or "99:99", e["subtype"]))
    return events


def enrich_event_times(events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """为所有带美东时间的事件补充美东/北京双时区标签。"""
    out = []
    for ev in events:
        copy = dict(ev)
        et_str, bj_str = et_to_beijing_label(copy["date"], copy.get("time_et"))
        copy["et_label"] = et_str or "{}（美东全天/时段未明）".format(copy["date"])
        copy["beijing_label"] = bj_str
        out.append(copy)
    return out


def _relative_day_text(delta: int, is_from_today: bool) -> str:
    if delta == 0:
        return "今日" if is_from_today else "窗口起始当日"
    if delta == 1:
        return "明日" if is_from_today else "起始后 1 天"
    return "{} 天后".format(delta) if is_from_today else "起始后 {} 天".format(delta)


def detect_collisions(
    events: List[Dict[str, Any]],
    ref_date: datetime.date,
    actual_today: Optional[datetime.date] = None,
) -> List[Dict[str, Any]]:
    """识别全窗口防撞车高危预警（兼容未来 --from 语义、含中后段宏观共振与除息去重）。"""
    warnings: List[Dict[str, Any]] = []
    real_today = actual_today or today_et()
    is_from_today = ref_date == real_today
    prefix_near = "未来 2 日内（含今日）" if is_from_today else "窗口起始 2 日内"

    high_events = [e for e in events if e.get("importance") == "high"]

    # 1. 起始 2 日内（0 <= delta <= 2）高危事件密集预警
    near_2d = []
    for e in high_events:
        d = datetime.date.fromisoformat(e["date"])
        delta = (d - ref_date).days
        if 0 <= delta <= 2:
            near_2d.append(e)
    if len(near_2d) >= 2:
        desc = " + ".join("{} {}".format(e["date"], e["title"]) for e in near_2d[:5])
        warnings.append(
            {
                "level": "high",
                "code": "DENSE_NEAR_BINARY",
                "message": "{}存在 {} 项高危二元事件密集撞车：{}（切忌此时全仓开期权或追高）".format(
                    prefix_near, len(near_2d), desc
                ),
            }
        )
    elif len(near_2d) == 1:
        e = near_2d[0]
        warnings.append(
            {
                "level": "warn",
                "code": "IMMINENT_BINARY",
                "message": "{}即将落地高危事件：{} {}（注意开仓时机与事件后 IV 回落）".format(
                    prefix_near, e["date"], e["title"]
                ),
            }
        )

    # 2. 全窗口中后段（delta > 2）滑动 ±1 日高危宏观×宏观密集共振检测
    macro_high = sorted(
        [e for e in high_events if e["category"] == "macro"],
        key=lambda x: x["date"],
    )
    reported_macro_clusters = set()
    for i, m1 in enumerate(macro_high):
        d1 = datetime.date.fromisoformat(m1["date"])
        if (d1 - ref_date).days <= 2:
            continue
        cluster = [m1]
        for m2 in macro_high[i + 1 :]:
            d2 = datetime.date.fromisoformat(m2["date"])
            if (d2 - d1).days <= 1:
                cluster.append(m2)
            else:
                break
        if len(cluster) >= 2:
            key = tuple((c["date"], c["subtype"]) for c in cluster)
            if key not in reported_macro_clusters:
                reported_macro_clusters.add(key)
                desc = " + ".join("{} {}".format(c["date"], c["title"]) for c in cluster[:4])
                warnings.append(
                    {
                        "level": "warn",
                        "code": "MIDWINDOW_MACRO_CLUSTER",
                        "message": "窗口中后段存在 24 小时内高危宏观事件扎堆：{}（提前控仓防波动放大）".format(desc),
                    }
                )

    # 3. 同日或隔日「个股财报 × 高影响宏观事件」共振撞车
    earn_high = [e for e in high_events if e["category"] == "earnings"]
    for ee in earn_high:
        ed = datetime.date.fromisoformat(ee["date"])
        clashes = [
            me for me in macro_high if abs((datetime.date.fromisoformat(me["date"]) - ed).days) <= 1
        ]
        if clashes:
            clash_names = "、".join("{}({})".format(m["title"], m["date"]) for m in clashes[:3])
            warnings.append(
                {
                    "level": "high",
                    "code": "EARNINGS_MACRO_COLLISION",
                    "message": "{} 财报（{}）与高影响宏观事件（{}）在 24 小时内正面撞车，双倍波动风险！".format(
                        ee["ticker"], ee["date"], clash_names
                    ),
                }
            )

    # 4. 起始 14 天内高危个股财报 / 除息提醒（同标的同日除息去重）
    seen_div_warn = set()
    for e in events:
        d = datetime.date.fromisoformat(e["date"])
        delta = (d - ref_date).days
        if 0 <= delta <= 14:
            rel_txt = _relative_day_text(delta, is_from_today)
            if e["category"] == "earnings":
                warnings.append(
                    {
                        "level": "warn",
                        "code": "UPCOMING_EARNINGS_14D",
                        "message": "{} 将于{}（{}）发布财报，财报前买期权隐含波动率极高、财报后易遭遇 IV 骤降".format(
                            e["ticker"], rel_txt, e["date"]
                        ),
                    }
                )
            elif e["category"] == "dividend":
                dk = (e["ticker"], e["date"])
                if dk in seen_div_warn:
                    continue
                seen_div_warn.add(dk)
                warnings.append(
                    {
                        "level": "info",
                        "code": "UPCOMING_EX_DIV_14D",
                        "message": "{} 将于{}（{}）除息，除息日正股理论向下跳空分红金额，持有实值 Call 期权需留意价格折让".format(
                            e["ticker"], rel_txt, e["date"]
                        ),
                    }
                )

    return warnings


def _fmt_revenue(raw: Any) -> Optional[str]:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        val = float(str(raw).replace(",", "").strip())
        if not math.isfinite(val):
            return None
        return "{:,.0f}".format(val)
    except ValueError:
        return None


def format_calendar_zh(report: Dict[str, Any]) -> str:
    """将聚合事件日历与防撞车报告渲染为清晰的中文摘要。"""
    w = report["window"]
    lines = []
    title_scope = "、".join(report["tickers"]) if report.get("tickers") else "仅宏观"
    lines.append(
        "=== 美股持仓与宏观事件防撞车日历（{} 至 {}，美东口径｜范围：{}） ===".format(
            w["start_date"], w["end_date"], title_scope
        )
    )
    lines.append("")

    warnings = report.get("collision_warnings") or []
    lines.append("【一、防撞车与二元事件预警】")
    if warnings:
        for item in warnings:
            lines.append("- [{}] {}".format(item["level"].upper(), item["message"]))
    else:
        lines.append("- 监测窗口内未检测到高危二元事件密集撞车（请同时核对下方数据源覆盖情况）。")
    lines.append("")

    events = report.get("events") or []
    lines.append("【二、时间轴事件明细（共 {} 条）】".format(len(events)))
    if not events:
        lines.append("- 该窗口内暂无命中事件。")
    else:
        for e in events:
            imp_tag = "高危" if e["importance"] == "high" else "关注"
            cat_map = {"macro": "宏观", "earnings": "财报", "dividend": "除息"}
            cat_zh = cat_map.get(e["category"], e["category"])
            time_part = e["et_label"]
            if e.get("beijing_label"):
                time_part += " / " + e["beijing_label"]
            lines.append(
                "- [{}·{}] {} ｜ {}（来源: {}）".format(
                    imp_tag, cat_zh, time_part, e["title"], e["source"]
                )
            )
            details = e.get("details") or {}
            if e["category"] == "macro" and details.get("items"):
                sub_parts = []
                for it in details["items"][:3]:
                    vals = []
                    if it.get("consensus"):
                        vals.append("预期 " + it["consensus"])
                    if it.get("previous"):
                        vals.append("前值 " + it["previous"])
                    sub_parts.append(it["name"] + ("（{}）".format("，".join(vals)) if vals else ""))
                lines.append("    明细: " + "；".join(sub_parts))
            elif e["category"] == "earnings":
                eps = details.get("eps_estimate")
                rev_s = _fmt_revenue(details.get("revenue_estimate"))
                extra = []
                if eps is not None:
                    extra.append("预期 EPS {}".format(eps))
                if rev_s is not None:
                    extra.append("预期营收 {}".format(rev_s))
                if extra:
                    lines.append("    预期: " + "，".join(extra))
    lines.append("")

    lines.append("【三、数据源覆盖与校准状态】")
    for src_name, st in (report.get("sources_status") or {}).items():
        lines.append("- {}: [{}] {}".format(src_name, st.get("status", "unknown"), st.get("note", "")))

    if report.get("notes"):
        for n in report["notes"]:
            lines.append("- 说明: " + n)

    lines.append("")
    lines.append(report["disclaimer"])
    return "\n".join(lines)
