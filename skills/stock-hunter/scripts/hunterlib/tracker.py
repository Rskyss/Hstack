"""战绩跟踪与按月汇总（T9）：补次日开盘价及 5/10/20 个交易日收盘价，按组统计并与同期标普 500 对比。

口径与历史验证（backtest.py）完全一致：
- 下一个交易日（次日）开盘买入，买入当天算第 1 天，在第 5、10、20 个交易日收盘看涨跌（以 20 天为主）；
- 同期标普 500（SPY）按完全相同的买入日开盘、卖出日收盘对齐；
- 同一只股票命中后 20 个交易日内只算第一次（先全历史去重，再按 --month 发现月或 --settled-month 到期结算月切分汇总）；
- 保留、暂缓、排除、未排雷分开统计，同时按两档、形态、突然跌/长期走弱、相对跌幅、下跌类型、月份汇总；
- 每次 update 成功后自动补齐并原子持久化已到期的快照（ledger/track-snapshots.json），防止日后退市、
  滑出 2 年窗口或临时截断导致已锁定战绩丢失；未到期标"未到期"，缺行情或价格异常标"缺少行情/价格异常"。
"""

import bisect
import calendar
import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import backtest, data, ledger

Bars = List[Dict[str, Any]]
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class SnapshotError(RuntimeError):
    """战绩快照文件损坏或无法读取（绝不静默清空覆写）。"""


def snapshots_path(home: Path) -> Path:
    return ledger.ledger_dir(home) / "track-snapshots.json"


def _valid_month(text: Any) -> Optional[str]:
    if not isinstance(text, str):
        return None
    s = text.strip()
    return s if MONTH_RE.match(s) else None


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _pos_price(val: Any) -> Optional[float]:
    f = _finite_float(val)
    return f if f is not None and f > 0 else None


def _str_field(val: Any, default: str) -> str:
    if isinstance(val, str) and val.strip():
        return val.strip()
    return default


def _snap_key(data_date: str, tkey: str) -> str:
    return "{}|{}".format(data_date, tkey)


def load_snapshots(home: Path) -> Dict[str, Dict[str, Any]]:
    """读取持久化战绩快照；文件存在却无法读取或结构损坏时抛 SnapshotError，绝不静默覆写。"""
    path = snapshots_path(home)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SnapshotError("战绩快照文件损坏或无法读取（{}）：{}。请检查或删除该损坏文件后重试，程序未覆写原文件。".format(path, exc))
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), dict):
        raise SnapshotError("战绩快照文件结构异常（{}）：缺少有效的 items 字段，程序未覆写原文件。".format(path))
    return dict(raw["items"])


def save_snapshots(home: Path, items: Dict[str, Dict[str, Any]]) -> None:
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "items": items,
    }
    data._write_json_atomic(snapshots_path(home), payload)


def _date_index(bars: Bars) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for idx, b in enumerate(bars):
        if isinstance(b, dict):
            d = ledger._valid_iso_date(b.get("date"))
            if d:
                out[d] = idx
    return out


def _sanitize_settled_horizon(raw: Any) -> Optional[Dict[str, Any]]:
    """校验旧快照里单个持有期是否为完整合法的已到期记录。"""
    if not isinstance(raw, dict) or raw.get("status") != "settled":
        return None
    ret = _finite_float(raw.get("ret"))
    ex_date = ledger._valid_iso_date(raw.get("exit_date"))
    ex_price = _pos_price(raw.get("exit_price"))
    if ret is None or not ex_date or ex_price is None:
        return None
    bret = _finite_float(raw.get("bench_ret"))
    excess = None if bret is None else ret - bret
    return {
        "status": "settled",
        "status_zh": "已到期",
        "exit_date": ex_date,
        "exit_price": ex_price,
        "ret": ret,
        "bench_ret": bret,
        "excess_vs_bench": excess,
    }


def _pending_horizon() -> Dict[str, Any]:
    return {
        "status": "pending",
        "status_zh": "未到期",
        "exit_date": None,
        "exit_price": None,
        "ret": None,
        "bench_ret": None,
        "excess_vs_bench": None,
    }


def _unavailable_horizon(status_zh: str, exit_date: Optional[str] = None) -> Dict[str, Any]:
    return {
        "status": "unavailable",
        "status_zh": status_zh,
        "exit_date": exit_date,
        "exit_price": None,
        "ret": None,
        "bench_ret": None,
        "excess_vs_bench": None,
    }


def _bench_return(bench: Bars, bench_idx: Dict[str, int], entry_date: str, exit_date: str) -> Optional[float]:
    kb = bench_idx.get(entry_date)
    ks = bench_idx.get(exit_date)
    if kb is None or ks is None:
        return None
    b_open = _pos_price(bench[kb].get("open"))
    b_close = _pos_price(bench[ks].get("close"))
    if b_open is None or b_close is None:
        return None
    return b_close / b_open - 1.0


def _compute_entry_and_horizons(
    sig_date: str, bars: Bars, bar_idx: Dict[str, int],
    bench: Bars, bench_idx: Dict[str, int],
    horizons: List[int], prev_snap: Any,
) -> Dict[str, Any]:
    """用最新行情计算次日开盘价与各持有期收益；严格保护已锁定快照不被截断、脏价或 SPY 滑窗销毁。"""
    snap_dict = prev_snap if isinstance(prev_snap, dict) else {}
    old_entry_date = ledger._valid_iso_date(snap_dict.get("entry_date"))
    old_entry_price = _pos_price(snap_dict.get("entry_price"))
    raw_old_h = snap_dict.get("horizons") if isinstance(snap_dict.get("horizons"), dict) else {}
    old_settled: Dict[str, Dict[str, Any]] = {}
    for h in horizons:
        hk = str(h)
        clean = _sanitize_settled_horizon(raw_old_h.get(hk))
        if clean is not None:
            old_settled[hk] = clean

    i = bar_idx.get(sig_date)
    n = len(bars)

    # 分支 A：个股行情缺失、退市或信号日滑出 2 年窗口（i is None）
    if i is None:
        h_out: Dict[str, Dict[str, Any]] = {}
        for h in horizons:
            hk = str(h)
            if hk in old_settled:
                kept = dict(old_settled[hk])
                if kept["bench_ret"] is None and old_entry_date and kept["exit_date"]:
                    bret = _bench_return(bench, bench_idx, old_entry_date, kept["exit_date"])
                    if bret is not None:
                        kept["bench_ret"] = bret
                        kept["excess_vs_bench"] = kept["ret"] - bret
                h_out[hk] = kept
            else:
                h_out[hk] = _unavailable_horizon("缺少行情")
        return {"entry_date": old_entry_date, "entry_price": old_entry_price, "horizons": h_out}

    # 分支 B：信号日是最新一天，次日尚未到达（i + 1 >= n）
    if i + 1 >= n:
        h_out = {}
        used_old = False
        for h in horizons:
            hk = str(h)
            if hk in old_settled:
                h_out[hk] = dict(old_settled[hk])
                used_old = True
            else:
                h_out[hk] = _pending_horizon()
        return {
            "entry_date": old_entry_date if used_old else None,
            "entry_price": old_entry_price if used_old else None,
            "horizons": h_out,
        }

    # 分支 C：次日已到达（i + 1 < n）
    live_entry_date = ledger._valid_iso_date(bars[i + 1].get("date"))
    live_entry_price = _pos_price(bars[i + 1].get("open"))

    # 子分支 C1：次日开盘价异常 -> 绝不与旧快照混除、也绝不标 pending
    if live_entry_price is None or not live_entry_date:
        h_out = {}
        used_old = False
        for h in horizons:
            hk = str(h)
            if hk in old_settled:
                h_out[hk] = dict(old_settled[hk])
                used_old = True
            else:
                h_out[hk] = _unavailable_horizon("价格异常")
        return {
            "entry_date": old_entry_date if used_old else live_entry_date,
            "entry_price": old_entry_price if used_old else None,
            "horizons": h_out,
        }

    # 子分支 C2：次日开盘价正常
    h_out = {}
    for h in horizons:
        hk = str(h)
        old_s = old_settled.get(hk)
        if i + h < n:
            ex_date = ledger._valid_iso_date(bars[i + h].get("date"))
            ex_close = _pos_price(bars[i + h].get("close"))
            if ex_date and ex_close is not None:
                ret = ex_close / live_entry_price - 1.0
                bret = _bench_return(bench, bench_idx, live_entry_date, ex_date)
                # 若 SPY 滑窗/临时缺日，保留同一 (entry_date, exit_date) 下已锁定的基准收益
                if bret is None and old_s and old_entry_date == live_entry_date and old_s["exit_date"] == ex_date:
                    bret = old_s["bench_ret"]
                h_out[hk] = {
                    "status": "settled",
                    "status_zh": "已到期",
                    "exit_date": ex_date,
                    "exit_price": ex_close,
                    "ret": ret,
                    "bench_ret": bret,
                    "excess_vs_bench": None if bret is None else ret - bret,
                }
            elif old_s is not None:
                h_out[hk] = dict(old_s)
            else:
                h_out[hk] = _unavailable_horizon("价格异常", exit_date=ex_date)
        else:
            # 保护已锁定战绩不被行情临时截断覆盖成 pending
            if old_s is not None:
                h_out[hk] = dict(old_s)
            else:
                h_out[hk] = _pending_horizon()

    return {"entry_date": live_entry_date, "entry_price": live_entry_price, "horizons": h_out}


def _dedupe_candidates(
    cands: List[Dict[str, Any]],
    price_cache: Dict[str, Tuple[Bars, Dict[str, int]]],
    bench_dates_sorted: List[str],
    dedupe_days: int,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """按日期升序做同股 N 个交易日去重，返回 (计入战绩列表, 被去重跳过列表)。"""
    ordered = sorted(cands, key=lambda r: (r["data_date"], data.ticker_key(r["ticker"])))
    last_date_by_tkey: Dict[str, str] = {}
    counted: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for rec in ordered:
        d = rec["data_date"]
        tkey = data.ticker_key(rec["ticker"])
        prev_d = last_date_by_tkey.get(tkey)
        is_dup = False
        if prev_d is not None and dedupe_days > 0:
            _, bidx = price_cache.get(tkey, ([], {}))
            if d in bidx and prev_d in bidx:
                is_dup = (bidx[d] - bidx[prev_d]) <= dedupe_days
            elif bench_dates_sorted and bench_dates_sorted[0] <= prev_d and d <= bench_dates_sorted[-1]:
                # 用 bisect 统计 (prev_d, d] 之间交易日数，能平滑容忍 SPY 偶发缺日
                lo = bisect.bisect_right(bench_dates_sorted, prev_d)
                hi = bisect.bisect_right(bench_dates_sorted, d)
                is_dup = (hi - lo) <= dedupe_days
            else:
                is_dup = (date.fromisoformat(d) - date.fromisoformat(prev_d)).days <= int(dedupe_days * 7 / 5)
        if is_dup:
            skipped.append(dict(rec, deduped_by_date=prev_d))
        else:
            last_date_by_tkey[tkey] = d
            counted.append(rec)
    return counted, skipped


def _load_ticker_bars(home: Path, ticker: str,
                      cache: Dict[str, Tuple[Bars, Dict[str, int]]]) -> Tuple[Bars, Dict[str, int]]:
    tkey = data.ticker_key(ticker)
    if tkey in cache:
        return cache[tkey]
    raw = ticker.strip()
    up = raw.upper()
    candidates = []
    for sym in (raw, up, up.replace("-", "."), up.replace(".", "-")):
        if sym and sym not in candidates:
            candidates.append(sym)
    bars: Bars = []
    for sym in candidates:
        bars = data.load_prices(home, sym)
        if bars:
            break
    pair = (bars, _date_index(bars))
    cache[tkey] = pair
    return pair


def _filter_unique_candidates(
    raw_candidates: List[Dict[str, Any]], rules: Dict[str, Any]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """过滤畸形行、按 (data_date, ticker_key) 去重，并按 single_check.count_in_track 过滤标普外记录。
    返回 (有效候选列表, 被排除标普外记录的日期列表)。"""
    allow_outside_track = bool(rules["single_check"]["count_in_track"])
    seen = set()
    kept: List[Dict[str, Any]] = []
    excluded_outside_dates: List[str] = []
    for r in raw_candidates:
        key = ledger._row_key(r)
        if key is None or key in seen:
            continue
        seen.add(key)
        is_outside = (r.get("in_universe") is False) or (r.get("count_in_track") is False)
        if is_outside and not allow_outside_track:
            excluded_outside_dates.append(key[0])
            continue
        kept.append(dict(r, data_date=key[0], ticker=r["ticker"].strip().upper()))
    return kept, excluded_outside_dates


def _sync_snapshots(
    home: Path, cands: List[Dict[str, Any]], rules: Dict[str, Any],
    bench: Bars, bench_idx: Dict[str, int],
    price_cache: Dict[str, Tuple[Bars, Dict[str, int]]],
    force_write_if_missing: bool = False,
) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """统一刷新并原子落盘全部候选的战绩快照（供 refresh_snapshots 与 run_track 共用）。"""
    horizons = rules["track"]["horizons_days"]
    snaps = load_snapshots(home)
    updated = 0
    current_map: Dict[str, Dict[str, Any]] = {}
    for c in cands:
        tkey = data.ticker_key(c["ticker"])
        skey = _snap_key(c["data_date"], tkey)
        bars, bidx = _load_ticker_bars(home, c["ticker"], price_cache)
        old = snaps.get(skey)
        cur = _compute_entry_and_horizons(c["data_date"], bars, bidx, bench, bench_idx, horizons, old)
        current_map[skey] = cur
        if cur != old:
            snaps[skey] = cur
            updated += 1
    if updated or (force_write_if_missing and cands and not snapshots_path(home).is_file()):
        save_snapshots(home, snaps)
    return current_map, updated


def refresh_snapshots(home: Path, rules: Dict[str, Any]) -> Dict[str, Any]:
    """给台账中已记录的候选补齐次日开盘价与 5/10/20 日收盘快照并原子落盘（供 update 自动调用）。"""
    raw_cands = ledger.load_candidates(home)
    cands, _ = _filter_unique_candidates(raw_cands, rules)
    if not cands:
        return {"total": 0, "updated": 0, "settled_primary": 0}

    primary = str(rules["track"]["primary_horizon_days"])
    bench = data.load_prices(home, rules["benchmark"]["symbol"])
    bench_idx = _date_index(bench)
    price_cache: Dict[str, Tuple[Bars, Dict[str, int]]] = {}
    current_map, updated = _sync_snapshots(
        home, cands, rules, bench, bench_idx, price_cache, force_write_if_missing=True)
    settled_primary = sum(1 for v in current_map.values() if v["horizons"][primary]["status"] == "settled")
    return {"total": len(cands), "updated": updated, "settled_primary": settled_primary}


def _summarize_rows(items: List[Dict[str, Any]], h: int) -> Dict[str, Any]:
    hk = str(h)
    rets: List[float] = []
    bench_rets: List[float] = []
    vs_bench: List[float] = []
    pending = 0
    unavailable = 0
    for it in items:
        hd = it["horizons"][hk]
        st_name = hd["status"]
        if st_name == "settled" and hd["ret"] is not None:
            rets.append(hd["ret"])
            if hd["bench_ret"] is not None:
                bench_rets.append(hd["bench_ret"])
                vs_bench.append(hd["ret"] - hd["bench_ret"])
        elif st_name == "pending":
            pending += 1
        else:
            unavailable += 1
    st = backtest.stats(rets)
    st["signals"] = len(items)
    st["pending"] = pending
    st["unavailable"] = unavailable
    st["bench_mean"] = sum(bench_rets) / len(bench_rets) if bench_rets else None
    st["excess_vs_bench"] = sum(vs_bench) / len(vs_bench) if vs_bench else None
    st["beat_bench_rate"] = sum(1 for x in vs_bench if x > 0) / len(vs_bench) if vs_bench else None
    return st


def _pct(val: Optional[float], signed: bool = True) -> str:
    if val is None:
        return "—"
    return ("{:+.1f}%" if signed else "{:.0f}%").format(val * 100.0)


def _vs_bench_zh(val: Optional[float]) -> str:
    if val is None:
        return "暂无法与标普对比"
    pts = abs(val) * 100.0
    if pts < 0.05:
        return "与标普基本持平"
    return "{}标普 {:.1f} 个百分点".format("跑赢" if val > 0 else "跑输", pts)


def _easter_sunday(year: int) -> date:
    """匿名格里高利算法计算公历复活节日期（用于推算美股休市的 Good Friday 耶稣受难日）。"""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month, day = divmod(h + l - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _us_month_end_holidays(year: int) -> set:
    """返回可能落在自然月最后工作日的固定规律美股（NYSE）休市日：Good Friday 与 5 月最后周一 Memorial Day。"""
    good_friday = _easter_sunday(year) - timedelta(days=2)
    memorial = date(year, 5, 31)
    while memorial.weekday() != 0:
        memorial -= timedelta(days=1)
    return {good_friday, memorial}


def _settled_exit_date(h_entry: Any) -> Optional[str]:
    """仅当主周期真正已结算（status == 'settled'）时返回合法卖出日，两类价格异常统一归未结算。"""
    if not isinstance(h_entry, dict) or h_entry.get("status") != "settled":
        return None
    return ledger._valid_iso_date(h_entry.get("exit_date"))


def _month_is_incomplete(target_month: str, data_date: Optional[str]) -> bool:
    """判断按到期月汇总时，当前数据是否尚未走完该自然月的最后一个美股交易日。"""
    if not data_date or not _valid_month(target_month):
        return False
    d_m = data_date[:7]
    if d_m > target_month:
        return False
    if d_m < target_month:
        return True
    try:
        cur = date.fromisoformat(data_date)
    except ValueError:
        return False
    year, mon = int(target_month[:4]), int(target_month[5:7])
    holidays = _us_month_end_holidays(year)
    last_day = date(year, mon, calendar.monthrange(year, mon)[1])
    while last_day.weekday() >= 5 or last_day in holidays:
        last_day -= timedelta(days=1)
    return cur < last_day


def _build_track_summary(res: Dict[str, Any], rules: Dict[str, Any]) -> str:
    sm = res.get("settled_month")
    m = res.get("month")
    primary = res["primary_horizon"]
    pk = str(primary)
    p = res["by_horizon"][pk]
    date_note = "（数据截至 {} 收盘）".format(res["data_date"]) if res.get("data_date") else ""

    if sm:
        d_range = res.get("discovery_date_range")
        if d_range and len(d_range) == 2:
            span = d_range[0] if d_range[0] == d_range[1] else "{} 至 {}".format(d_range[0], d_range[1])
            scope = "{} 到期结算批次（发现于 {}）".format(sm, span)
        else:
            scope = "{} 到期结算批次".format(sm)
    elif m:
        scope = "{} 月".format(m)
    else:
        scope = "累计"

    if res["tracked_count"] == 0:
        if sm:
            return "{}（拿 {} 个交易日）还没有已到期的猎手候选记录{}。".format(scope, primary, date_note)
        if m:
            return "{}还没有可计入战绩的猎手候选记录。".format(scope)
        return "还没有可统计的猎手候选记录（尚未运行扫描或暂无候选）。"

    dedupe_note = "（已按 {} 个交易日去重，跳过 {} 条重复命中）".format(
        rules["track"]["dedupe_days"], res["deduped_skipped_count"]) if res["deduped_skipped_count"] else ""
    incomplete_note = (
        " 注：当前行情只到 {}，{} 月尚未结束，结果仅为截至目前该月内已到期部分。".format(res["data_date"], sm)
        if (sm and _month_is_incomplete(sm, res.get("data_date"))) else ""
    )

    if p["count"] == 0:
        ref_bits = []
        for h in rules["track"]["horizons_days"]:
            if h == primary:
                continue
            st = res["by_horizon"][str(h)]
            if st["count"] > 0:
                ref_bits.append("{} 天已到期 {} 只平均 {}".format(h, st["count"], _pct(st["mean"])))
        ref_txt = "；参考：{}".format("，".join(ref_bits)) if ref_bits else ""
        if p["unavailable"] == 0:
            state_txt = "目前全都未到期（未到期 {} 只）".format(p["pending"])
        elif p["pending"] == 0:
            state_txt = "目前暂无有效到期记录（缺少行情或价格异常 {} 只）".format(p["unavailable"])
        else:
            state_txt = "目前未到期 {} 只、缺少行情或价格异常 {} 只".format(p["pending"], p["unavailable"])
        return "{}共追踪 {} 只猎手候选{}{}，按次日开盘买、拿 {} 个交易日算{}{}。{}".format(
            scope, res["tracked_count"], dedupe_note, date_note, primary, state_txt, ref_txt, incomplete_note)

    unavail_note = "、异常/缺行情 {} 只".format(p["unavailable"]) if p["unavailable"] else ""
    if p["bench_mean"] is None:
        bench_txt = "同期标普数据缺失，暂无法对比"
    else:
        bench_txt = "同期标普平均 {}，平均每次{}".format(_pct(p["bench_mean"]), _vs_bench_zh(p["excess_vs_bench"]))
    parts = [
        "{}共追踪 {} 只猎手候选{}{}，拿 {} 个交易日已到期 {} 只（未到期 {} 只{}）："
        "平均 {}，中位数 {}，上涨占 {}，最差 {}；{}。".format(
            scope, res["tracked_count"], dedupe_note, date_note, primary, p["count"], p["pending"], unavail_note,
            _pct(p["mean"]), _pct(p["median"]), _pct(p["win_rate"], False), _pct(p["worst"]), bench_txt,
        )
    ]
    g_dec = res["groups"]["decision"]
    dec_labels = [
        ("keep", rules["verdict_decisions"]["keep"]),
        ("defer", rules["verdict_decisions"]["defer"]),
        ("exclude", rules["verdict_decisions"]["exclude"]),
        ("unreviewed", "未排雷"),
    ]
    dec_bits = []
    for k, zh in dec_labels:
        st = g_dec.get(k)
        if st and st["signals"] > 0:
            if st["count"] > 0:
                dec_bits.append("{} {} 只到期平均 {}".format(zh, st["count"], _pct(st["mean"])))
            else:
                sub = []
                if st["pending"]:
                    sub.append("{} 只未到期".format(st["pending"]))
                if st["unavailable"]:
                    sub.append("{} 只缺行情/异常".format(st["unavailable"]))
                dec_bits.append("{} {}".format(zh, "、".join(sub)))
    if dec_bits:
        parts.append("按排雷分组：{}。".format("；".join(dec_bits)))
    if incomplete_note:
        parts.append(incomplete_note)
    return "".join(parts)


def _extract_pattern_key(cand: Dict[str, Any]) -> str:
    pk = _str_field(cand.get("pattern_key"), "")
    if pk:
        return pk
    raw_pats = cand.get("patterns")
    if isinstance(raw_pats, list):
        clean = [p.strip() for p in raw_pats if isinstance(p, str) and p.strip()]
        if clean:
            return "+".join(clean)
    return "unknown"


def _resolve_track_data_date(
    bench: Bars, price_cache: Dict[str, Tuple[Bars, Dict[str, int]]],
    cands: List[Dict[str, Any]], snaps: Dict[str, Dict[str, Any]],
) -> Optional[str]:
    dates: List[str] = []
    bd = data._bar_latest_date(bench) if bench else None
    if bd:
        dates.append(bd)
    for bars, _ in price_cache.values():
        sd = data._bar_latest_date(bars) if bars else None
        if sd:
            dates.append(sd)
    for c in cands:
        dates.append(c["data_date"])
    for sp in snaps.values():
        ed = ledger._valid_iso_date(sp.get("entry_date"))
        if ed:
            dates.append(ed)
        for hd in (sp.get("horizons") or {}).values():
            xd = ledger._valid_iso_date(hd.get("exit_date"))
            if xd:
                dates.append(xd)
    return max(dates) if dates else None


def run_track(home: Path, rules: Dict[str, Any], month: Optional[str] = None,
              settled_month: Optional[str] = None) -> Dict[str, Any]:
    """计算并汇总战绩（支持 --month 按发现月份汇总，或 --settled-month 按主周期到期结算月份汇总；先全历史去重再切分）。"""
    if month is not None and settled_month is not None:
        return {"ok": False, "reason": "bad_arguments",
                "summary_zh": "--month（按发现月份）和 --settled-month（按到期结算月份）不能同时使用，请二选一。"}
    m_filter: Optional[str] = None
    if month is not None:
        m_filter = _valid_month(month)
        if not m_filter:
            return {"ok": False, "reason": "bad_arguments",
                    "summary_zh": "月份格式不对（需 YYYY-MM，例如 2026-12）：{}。".format(month)}
    sm_filter: Optional[str] = None
    if settled_month is not None:
        sm_filter = _valid_month(settled_month)
        if not sm_filter:
            return {"ok": False, "reason": "bad_arguments",
                    "summary_zh": "到期结算月份格式不对（需 YYYY-MM，例如 2026-11）：{}。".format(settled_month)}

    horizons = rules["track"]["horizons_days"]
    primary = rules["track"]["primary_horizon_days"]
    dedupe_days = rules["track"]["dedupe_days"]

    try:
        raw_cands = ledger.load_candidates(home)
        verdicts = ledger.load_verdicts(home)
        cands, excluded_outside_dates = _filter_unique_candidates(raw_cands, rules)
        bench = data.load_prices(home, rules["benchmark"]["symbol"])
        bench_idx = _date_index(bench)
        bench_dates_sorted = sorted(bench_idx.keys())
        price_cache: Dict[str, Tuple[Bars, Dict[str, int]]] = {}
        snap_by_key, _ = _sync_snapshots(home, cands, rules, bench, bench_idx, price_cache)
    except SnapshotError as exc:
        return {"ok": False, "reason": "snapshot_corrupt", "summary_zh": str(exc)}
    except OSError as exc:
        return {"ok": False, "reason": "ledger_io_error", "summary_zh": "读取台账失败：{}。".format(exc)}

    latest_v = ledger.latest_verdicts_map(verdicts)

    # 先全历史按 N 个交易日去重，避免跨月连续命中在新月被误算为首次
    counted_all, skipped_all = _dedupe_candidates(cands, price_cache, bench_dates_sorted, dedupe_days)

    pk = str(primary)
    if sm_filter:
        counted = []
        for c in counted_all:
            skey = _snap_key(c["data_date"], data.ticker_key(c["ticker"]))
            ex_d = _settled_exit_date(snap_by_key[skey]["horizons"].get(pk))
            if ex_d and ex_d.startswith(sm_filter):
                counted.append(c)
        batch_keys = {(c["data_date"], data.ticker_key(c["ticker"])) for c in counted}
        skipped = [
            s for s in skipped_all
            if (s.get("deduped_by_date"), data.ticker_key(s["ticker"])) in batch_keys
        ]
        raw_in_scope = len(counted) + len(skipped)
        excluded_outside = 0
    elif m_filter:
        counted = [c for c in counted_all if c["data_date"].startswith(m_filter)]
        skipped = [c for c in skipped_all if c["data_date"].startswith(m_filter)]
        raw_in_scope = sum(1 for c in cands if c["data_date"].startswith(m_filter))
        excluded_outside = sum(1 for d in excluded_outside_dates if d.startswith(m_filter))
    else:
        counted = counted_all
        skipped = skipped_all
        raw_in_scope = len(cands)
        excluded_outside = len(excluded_outside_dates)

    items: List[Dict[str, Any]] = []
    for c in counted:
        tkey = data.ticker_key(c["ticker"])
        skey = _snap_key(c["data_date"], tkey)
        snap = snap_by_key[skey]
        v = latest_v.get((c["data_date"], tkey))
        decision = _str_field(v.get("decision"), "unreviewed") if v else "unreviewed"
        decision_zh = _str_field(v.get("decision_zh"), decision) if (v and decision != "unreviewed") else "未排雷"
        drop_type = _str_field(v.get("drop_type"), "unreviewed") if v else "unreviewed"
        drop_type_zh = _str_field(v.get("drop_type_zh"), drop_type) if (v and drop_type != "unreviewed") else "未排雷"
        items.append({
            "data_date": c["data_date"],
            "ticker": c["ticker"],
            "tier": _str_field(c.get("tier"), "unknown"),
            "tier_zh": _str_field(c.get("tier_zh"), "未知"),
            "pattern_key": _extract_pattern_key(c),
            "trend_label": _str_field(c.get("trend_label"), "unknown"),
            "relative_label": _str_field(c.get("relative_label"), "unknown"),
            "decision": decision,
            "decision_zh": decision_zh,
            "drop_type": drop_type,
            "drop_type_zh": drop_type_zh,
            "entry_date": snap["entry_date"],
            "entry_price": snap["entry_price"],
            "horizons": snap["horizons"],
        })

    def _group(key_fn, fixed_keys: Optional[List[str]] = None) -> Dict[str, Dict[str, Any]]:
        buckets: Dict[str, List[Dict[str, Any]]] = {k: [] for k in (fixed_keys or [])}
        for it in items:
            buckets.setdefault(key_fn(it), []).append(it)
        return {k: _summarize_rows(v, primary) for k, v in buckets.items()}

    def _settled_month_key(it: Dict[str, Any]) -> str:
        ex_d = _settled_exit_date(it["horizons"].get(pk))
        return ex_d[:7] if ex_d else "unsettled"

    data_date = _resolve_track_data_date(bench, price_cache, cands, snap_by_key)
    discovery_range = (
        [min(it["data_date"] for it in items), max(it["data_date"] for it in items)]
        if items else None
    )

    res: Dict[str, Any] = {
        "ok": True,
        "month": m_filter,
        "settled_month": sm_filter,
        "discovery_date_range": discovery_range,
        "data_date": data_date,
        "primary_horizon": primary,
        "dedupe_days": dedupe_days,
        "excluded_outside_universe_count": excluded_outside,
        "raw_candidates_count": raw_in_scope,
        "deduped_skipped_count": len(skipped),
        "tracked_count": len(items),
        "by_horizon": {str(h): _summarize_rows(items, h) for h in horizons},
        "groups": {
            "decision": _group(lambda it: it["decision"], ["keep", "defer", "exclude", "unreviewed"]),
            "tier": _group(lambda it: it["tier"], ["focus", "reference"]),
            "pattern": _group(lambda it: it["pattern_key"]),
            "trend": _group(lambda it: it["trend_label"]),
            "relative": _group(lambda it: it["relative_label"]),
            "drop_type": _group(lambda it: it["drop_type"]),
            "month": _group(lambda it: it["data_date"][:7]),
            "settled_month": _group(_settled_month_key),
        },
        "items": items,
        "deduped_skipped": [
            {"data_date": s["data_date"], "ticker": s["ticker"], "deduped_by_date": s["deduped_by_date"]}
            for s in skipped
        ],
    }
    res["summary_zh"] = _build_track_summary(res, rules)
    return res
