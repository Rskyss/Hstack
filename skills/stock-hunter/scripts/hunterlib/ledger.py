"""留底台账：候选记录（candidates.jsonl）、排雷结论（verdicts.jsonl）与最近猎物查询（recent）。

所有台账均采用 JSON Lines 只追加并原子替换写入；文件存在却读取失败时绝不吞异常覆写历史。
"""

import json
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from . import data


def ledger_dir(home: Path) -> Path:
    return home / "ledger"


def candidates_path(home: Path) -> Path:
    return ledger_dir(home) / "candidates.jsonl"


def verdicts_path(home: Path) -> Path:
    return ledger_dir(home) / "verdicts.jsonl"


def _write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".jsonl")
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


def load_candidates(home: Path) -> List[Dict[str, Any]]:
    """读取所有已留底的候选记录；文件不存在返回空列表，跳过空行或损坏行；读文件遇 I/O 错直接抛出。"""
    path = candidates_path(home)
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def append_candidates(home: Path, records: Iterable[Dict[str, Any]]) -> int:
    """按 (data_date, ticker) 幂等追加候选记录：保留全部旧行不修改，只把新条目原子追加到末尾。"""
    incoming = list(records)
    if not incoming:
        return 0
    path = candidates_path(home)
    old_text = ""
    seen = set()
    if path.is_file():
        # 文件存在却无法读取时绝不吞异常覆写，防止意外清空历史台账
        old_text = path.read_text(encoding="utf-8")
        for line in old_text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                od, ot = _valid_iso_date(obj.get("data_date")), obj.get("ticker")
                if od and isinstance(ot, str) and ot.strip():
                    seen.add((od, data.ticker_key(ot)))

    new_lines: List[str] = []
    for rec in incoming:
        rd, rt = _valid_iso_date(rec.get("data_date")), rec.get("ticker")
        if not rd or not isinstance(rt, str) or not rt.strip():
            continue
        key = (rd, data.ticker_key(rt))
        if key in seen:
            continue
        seen.add(key)
        new_lines.append(json.dumps(rec, ensure_ascii=False))
    if not new_lines:
        return 0

    prefix = old_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    _write_text_atomic(path, prefix + "\n".join(new_lines) + "\n")
    return len(new_lines)


def consecutive_hit_days(ticker: str, target_date: str, trading_dates: List[str],
                         existing_rows: List[Dict[str, Any]]) -> int:
    """含 target_date 当天在内，该股票在交易日序列上连续命中了几天（首次命中为 1）。"""
    tkey = data.ticker_key(ticker)
    hit_dates = {
        rk[0] for r in existing_rows
        if (rk := _row_key(r)) is not None and rk[1] == tkey and rk[0] < target_date
    }
    if not hit_dates:
        return 1
    try:
        pos = trading_dates.index(target_date)
    except ValueError:
        return 1
    streak = 1
    k = pos - 1
    while k >= 0 and trading_dates[k] in hit_dates:
        streak += 1
        k -= 1
    return streak


def build_candidate_record(cand: Dict[str, Any], market: Dict[str, Any],
                           recorded_at: Optional[str] = None) -> Dict[str, Any]:
    """把扫描结果里的单只候选整理成写入 candidates.jsonl 的留底条目。"""
    trend = cand.get("trend") or {}
    rel = cand.get("relative") or {}
    earn = cand.get("earnings") or {}
    ana = cand.get("analyst") or {}
    stamp = recorded_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {
        "data_date": cand["data_date"],
        "ticker": cand["ticker"],
        "name": cand.get("name", ""),
        "sector": cand.get("sector", ""),
        "sector_zh": cand.get("sector_zh"),
        "sector_etf": cand.get("sector_etf"),
        "close": cand.get("close"),
        "change_1d_pct": cand.get("change_1d_pct"),
        "change_3d_pct": cand.get("change_3d_pct"),
        "change_10d_pct": cand.get("change_10d_pct"),
        "rsi14": cand.get("rsi14"),
        "volume_ratio": cand.get("volume_ratio"),
        "patterns": list(cand.get("patterns") or []),
        "pattern_key": cand.get("pattern_key", ""),
        "pattern_names_zh": list(cand.get("pattern_names_zh") or []),
        "tier": cand.get("tier"),
        "tier_zh": cand.get("tier_zh"),
        "deep_check": bool(cand.get("deep_check")),
        "triage_rank": cand.get("triage_rank"),
        "consecutive_days": int(cand.get("consecutive_days") or 1),
        "trend_label": trend.get("label"),
        "trend_label_zh": trend.get("label_zh"),
        "pct_below_high_before_drop": trend.get("pct_below_high_before_drop"),
        "relative_label": rel.get("label"),
        "relative_label_zh": rel.get("label_zh"),
        "relative_basis": rel.get("basis"),
        "relative_window_days": rel.get("window_days"),
        "sector_change_pct": rel.get("sector_change_pct"),
        "sector_change_1d_pct": cand.get("sector_change_1d_pct"),
        "benchmark_change_pct": rel.get("benchmark_change_pct"),
        "benchmark_change_1d_pct": market.get("benchmark_change_1d_pct"),
        "vs_sector_pct": rel.get("vs_sector_pct"),
        "vs_benchmark_pct": rel.get("vs_benchmark_pct"),
        "vix": market.get("vix"),
        "vix_label": market.get("vix_label"),
        "vix_label_zh": market.get("vix_label_zh"),
        "is_selloff_day": bool(market.get("is_selloff_day")),
        "needs_verification": bool(cand.get("needs_verification")),
        "verify_reason_zh": cand.get("verify_reason_zh", ""),
        "earnings_status": earn.get("status") or cand.get("earnings_status"),
        "earnings_year": earn.get("year"),
        "earnings_quarter": earn.get("quarter"),
        "earnings_period": earn.get("period"),
        "earnings_report_date": earn.get("report_date"),
        "within_earnings_window": earn.get("within_earnings_window"),
        "reported_symbol": earn.get("reported_symbol"),
        "eps_actual": earn.get("eps_actual"),
        "eps_estimate": earn.get("eps_estimate"),
        "eps_surprise_pct": earn.get("eps_surprise_pct"),
        "revenue_status": earn.get("revenue_status"),
        "revenue_source": earn.get("revenue_source"),
        "revenue_actual": earn.get("revenue_actual"),
        "revenue_estimate": earn.get("revenue_estimate"),
        "revenue_surprise_pct": earn.get("revenue_surprise_pct"),
        "next_earnings_date": earn.get("next_earnings_date"),
        "earnings_summary_zh": earn.get("summary_zh"),
        "analyst_status": ana.get("status") or cand.get("analyst_status"),
        "analyst_bullish": ana.get("bullish"),
        "analyst_bullish_change": ana.get("bullish_change"),
        "analyst_summary_zh": ana.get("summary_zh"),
        "recorded_at": stamp,
    }


# ---------- 排雷结论留底（T8：verdicts.jsonl 只追加留痕、按 (日期, 代码) 取最新生效） ----------

def _valid_iso_date(val: Any) -> Optional[str]:
    if not isinstance(val, str) or len(val) != 10 or val[4] != "-" or val[7] != "-":
        return None
    try:
        return date.fromisoformat(val).isoformat()
    except ValueError:
        return None


def _row_key(row: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """安全提取 (data_date, 归一化股票代码键)；字段畸形时返回 None。"""
    d = _valid_iso_date(row.get("data_date"))
    t = row.get("ticker")
    if not d or not isinstance(t, str) or not t.strip():
        return None
    return d, data.ticker_key(t)


def _resolve_choice(raw: str, mapping: Dict[str, str]) -> Optional[Tuple[str, str]]:
    """支持传英文键（大小写无关）或中文名称，命中返回 (key, label_zh)。"""
    text = (raw or "").strip()
    if not text:
        return None
    low = text.lower()
    for k, zh in mapping.items():
        if low == k.lower() or text == zh:
            return k, zh
    return None


def load_verdicts(home: Path) -> List[Dict[str, Any]]:
    """读取全部排雷结论历史（含覆盖修订留痕）；文件存在却无法读取时抛出 OSError。"""
    path = verdicts_path(home)
    if not path.is_file():
        return []
    rows: List[Dict[str, Any]] = []
    text = path.read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def latest_verdicts_map(rows: List[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """按 (data_date, 等价股票代码键) 取最新一条生效结论。"""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for r in rows:
        key = _row_key(r)
        if key is not None:
            out[key] = r
    return out


def verdict_history_counts(rows: List[Dict[str, Any]]) -> Dict[Tuple[str, str], int]:
    counts: Dict[Tuple[str, str], int] = {}
    for r in rows:
        key = _row_key(r)
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
    return counts


def _universe_ticker_map(home: Path) -> Dict[str, str]:
    path = home / "universe.json"
    if not path.is_file():
        return {}
    try:
        members = json.loads(path.read_text(encoding="utf-8")).get("members") or []
    except (OSError, ValueError, AttributeError):
        return {}
    out: Dict[str, str] = {}
    for m in members:
        t = m.get("ticker") if isinstance(m, dict) else None
        if isinstance(t, str) and t.strip():
            out[data.ticker_key(t)] = t.strip()
    return out


def _align_ticker(home: Path, ticker: str, target_date: str,
                  candidates: List[Dict[str, Any]],
                  existing_verdicts: List[Dict[str, Any]]) -> Tuple[str, bool]:
    """统一代码拼写（双向对齐 BRK-B / BRK.B）：当日候选 -> 标普名单 -> 当日已有结论 -> 原代码。"""
    tkey = data.ticker_key(ticker)
    for r in candidates:
        rk = _row_key(r)
        if rk == (target_date, tkey):
            return r["ticker"].strip(), True
    uni_map = _universe_ticker_map(home)
    if tkey in uni_map:
        return uni_map[tkey], False
    for r in existing_verdicts:
        rk = _row_key(r)
        if rk == (target_date, tkey):
            return r["ticker"].strip(), False
    return ticker, False


def record_verdict(home: Path, ticker: str, data_date: str, drop_type: str, decision: str,
                   reason: str, rules: Dict[str, Any],
                   wait_for: str = "", wait_until: str = "",
                   recorded_at: Optional[str] = None) -> Dict[str, Any]:
    """写回排雷结论到 verdicts.jsonl（只追加留痕；同股同日再写会覆盖生效结论并保留修订记录）。"""
    norm_t = data.normalize_ticker(ticker)
    if not norm_t:
        return {"ok": False, "reason": "bad_arguments", "summary_zh": "股票代码格式不对：{}。".format(ticker)}
    d_iso = _valid_iso_date(data_date)
    if not d_iso:
        return {"ok": False, "reason": "bad_arguments", "summary_zh": "日期格式不对（需 YYYY-MM-DD）：{}。".format(data_date)}

    dt_hit = _resolve_choice(drop_type, rules["drop_types"])
    if not dt_hit:
        opts = "、".join("{}（{}）".format(k, v) for k, v in rules["drop_types"].items())
        return {"ok": False, "reason": "bad_arguments",
                "summary_zh": "下跌类型不对：{}。只能填：{}。".format(drop_type, opts)}
    dec_hit = _resolve_choice(decision, rules["verdict_decisions"])
    if not dec_hit:
        opts = "、".join("{}（{}）".format(k, v) for k, v in rules["verdict_decisions"].items())
        return {"ok": False, "reason": "bad_arguments",
                "summary_zh": "排雷结论不对：{}。只能填：{}。".format(decision, opts)}
    reason_clean = (reason or "").strip()
    if not reason_clean:
        return {"ok": False, "reason": "bad_arguments", "summary_zh": "排雷理由不能为空。"}

    dec_key, dec_zh = dec_hit
    dt_key, dt_zh = dt_hit
    wf = (wait_for or "").strip()
    wu = (wait_until or "").strip()
    notes: List[str] = []
    if dec_key == "defer":
        if not wf:
            return {"ok": False, "reason": "bad_arguments",
                    "summary_zh": "选择\"{}\"时必须写明在等什么事（--wait-for）。".format(dec_zh)}
        if not wu:
            return {"ok": False, "reason": "bad_arguments",
                    "summary_zh": "选择\"{}\"时必须写明大约哪天（--wait-until）。".format(dec_zh)}
    else:
        if wf or wu:
            notes.append("非\"{}\"结论不需要等待事项，已忽略 --wait-for / --wait-until。".format(
                rules["verdict_decisions"]["defer"]))
            wf = wu = ""

    # 读候选和真实交易日历（遇 OSError 向上抛出，绝不吞异常覆写历史）
    candidates = load_candidates(home)
    bench_dates, majority_dates = data.load_trading_dates(home, rules)
    candidate_dates = {
        d for r in candidates
        if (d := _valid_iso_date(r.get("data_date"))) is not None
    }
    valid_trading_dates = bench_dates | majority_dates | candidate_dates
    if not valid_trading_dates:
        return {
            "ok": False,
            "reason": "non_trading_date",
            "summary_zh": "本地还没有行情数据或扫描记录，无法核验 {} 是否为已收盘交易日，请先运行 update。".format(d_iso),
        }
    if d_iso not in valid_trading_dates:
        latest_real = max(valid_trading_dates)
        return {
            "ok": False,
            "reason": "non_trading_date",
            "latest_trading_date": latest_real,
            "summary_zh": "{} 不是本地已收盘的美股交易日（最近已收盘交易日是 {}），请填扫描结果里的 data_date。".format(
                d_iso, latest_real),
        }

    v_path = verdicts_path(home)
    old_text = v_path.read_text(encoding="utf-8") if v_path.is_file() else ""
    existing_rows: List[Dict[str, Any]] = []
    for line in old_text.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError:
            continue
        if isinstance(obj, dict):
            existing_rows.append(obj)

    final_ticker, matched = _align_ticker(home, norm_t, d_iso, candidates, existing_rows)
    warning_zh = ""
    if not matched:
        warning_zh = (
            "提醒：{} 的扫描候选里没有 {}，本条已按单独体检排雷留底，"
            "不会关联到其他日期的扫描候选（如填错日期，请用正确的 data_date 重新写回）。"
        ).format(d_iso, final_ticker)
        notes.append(warning_zh)

    target_key = (d_iso, data.ticker_key(final_ticker))
    prev_for_key = [r for r in existing_rows if _row_key(r) == target_key]
    prev = prev_for_key[-1] if prev_for_key else None
    max_rev = max(
        (r.get("revision") for r in prev_for_key
         if isinstance(r.get("revision"), int) and not isinstance(r.get("revision"), bool) and r.get("revision") > 0),
        default=0,
    )
    revision = max(len(prev_for_key), max_rev) + 1
    stamp = recorded_at or datetime.now(timezone.utc).isoformat(timespec="seconds")

    entry: Dict[str, Any] = {
        "data_date": d_iso,
        "ticker": final_ticker,
        "drop_type": dt_key,
        "drop_type_zh": dt_zh,
        "decision": dec_key,
        "decision_zh": dec_zh,
        "reason": reason_clean,
        "wait_for": wf,
        "wait_until": wu,
        "wait_until_date": _valid_iso_date(wu) if wu else None,
        "matched_candidate": matched,
        "revision": revision,
        "recorded_at": stamp,
    }
    if prev is not None:
        entry["supersedes"] = {
            "revision": prev.get("revision"),
            "decision": prev.get("decision"),
            "decision_zh": prev.get("decision_zh"),
            "drop_type": prev.get("drop_type"),
            "drop_type_zh": prev.get("drop_type_zh"),
            "reason": prev.get("reason"),
            "wait_for": prev.get("wait_for", ""),
            "wait_until": prev.get("wait_until", ""),
            "recorded_at": prev.get("recorded_at"),
        }

    prefix = old_text
    if prefix and not prefix.endswith("\n"):
        prefix += "\n"
    _write_text_atomic(v_path, prefix + json.dumps(entry, ensure_ascii=False) + "\n")

    defer_part = "（等：{}，约 {}）".format(wf, wu) if dec_key == "defer" else ""
    override_part = "（覆盖第 {} 版「{}」，旧版已留痕）".format(
        prev.get("revision", revision - 1), prev.get("decision_zh") or prev.get("decision")) if prev else ""
    summary = "已记录 {}（{}）排雷结论：{}｜{}{}{}。理由：{}".format(
        final_ticker, d_iso, dec_zh, dt_zh, defer_part, override_part, reason_clean)
    if warning_zh:
        summary += " " + warning_zh
    return {
        "ok": True,
        "ticker": final_ticker,
        "data_date": d_iso,
        "matched_candidate": matched,
        "warning_zh": warning_zh,
        "is_override": prev is not None,
        "previous": prev,
        "verdict": entry,
        "notes_zh": notes,
        "summary_zh": summary,
    }


# ---------- 最近猎物查询（T8 / T13b：recent [--days N]，只按真实交易日计算） ----------

def _load_last_scanned_date(home: Path) -> Optional[str]:
    path = home / "scan-state.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _valid_iso_date(raw.get("last_scanned_date")) if isinstance(raw, dict) else None
    except (OSError, ValueError):
        return None


def _recent_window(home: Path, rules: Dict[str, Any], days: int,
                   candidates: List[Dict[str, Any]]) -> Tuple[List[str], str, Optional[str], List[str]]:
    """确定最近 N 个真实交易日窗口：沿用扫描的过半成分股与大盘行情交易日历，并纳入真实扫描候选日；
    绝不把 verdicts 里的日期并入交易日窗口，防止异常/错写排雷日期挤掉真实交易日或报错收盘日。"""
    bench_dates, majority_dates = data.load_trading_dates(home, rules)
    market_dates = bench_dates | majority_dates
    scan_dates = {
        d for r in candidates
        if (d := _valid_iso_date(r.get("data_date"))) is not None
    }
    last_scanned = _load_last_scanned_date(home)
    if last_scanned:
        scan_dates.add(last_scanned)

    all_dates = sorted(market_dates | scan_dates)
    if not all_dates:
        return [], "none", None, []

    window = all_dates[-days:]
    notes: List[str] = []
    if not market_dates:
        source = "ledger"
    elif bench_dates and set(window).issubset(bench_dates):
        source = "benchmark"
    elif set(window).issubset(market_dates):
        source = "market"
    elif bench_dates:
        source = "benchmark+ledger"
    else:
        source = "market+ledger"

    if len(window) < days:
        notes.append("本地只有 {} 个可用日期（少于请求的 {} 天），已返回全部。".format(len(window), days))

    if market_dates and last_scanned:
        latest_market = max(market_dates)
        if latest_market > last_scanned and not (home / "runs" / "scan-{}.json".format(latest_market)).is_file():
            notes.append("行情已更新到 {}，但全市场扫描记录只到 {}（如尚未运行今日扫描，最新交易日可能尚未入账）。".format(
                latest_market, last_scanned))
    return window, source, window[-1], notes


def get_recent(home: Path, rules: Dict[str, Any], days: int = 5) -> Dict[str, Any]:
    """合并输出最近 N 个交易日的候选与最新排雷结论（无结论显式标"未排雷"）。"""
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        return {"ok": False, "reason": "bad_arguments", "summary_zh": "天数必须是大于 0 的整数。"}

    candidates = load_candidates(home)
    verdicts = load_verdicts(home)
    window, window_source, latest_d, notes = _recent_window(home, rules, days, candidates)
    window_set = set(window)
    latest_v = latest_verdicts_map(verdicts)
    hist_cnt = verdict_history_counts(verdicts)

    seen_cand_keys = set()
    by_date: Dict[str, List[Dict[str, Any]]] = {}
    for c in candidates:
        key = _row_key(c)
        if key is None or key[0] not in window_set or key in seen_cand_keys:
            continue
        seen_cand_keys.add(key)
        v = latest_v.get(key)
        item = dict(c)
        if v is not None:
            item["verdict_status"] = "reviewed"
            item["verdict_status_zh"] = v.get("decision_zh") or v.get("decision") or "已排雷"
            item["verdict"] = v
            item["verdict_history_count"] = hist_cnt.get(key, 1)
        else:
            item["verdict_status"] = "unreviewed"
            item["verdict_status_zh"] = "未排雷"
            item["verdict"] = None
            item["verdict_history_count"] = 0
        by_date.setdefault(key[0], []).append(item)

    def _sort_key(it: Dict[str, Any]) -> Tuple[int, int, str]:
        rank = it.get("triage_rank")
        tier_ord = 0 if it.get("tier") == "focus" else 1
        rank_ord = rank if isinstance(rank, int) and not isinstance(rank, bool) else 999
        return (tier_ord, rank_ord, str(it.get("ticker") or ""))

    ordered_items: List[Dict[str, Any]] = []
    grouped_by_date: List[Dict[str, Any]] = []
    for d in sorted(by_date.keys(), reverse=True):
        day_list = sorted(by_date[d], key=_sort_key)
        ordered_items.extend(day_list)
        grouped_by_date.append({"data_date": d, "count": len(day_list), "items": day_list})

    # 窗口内不在扫描候选中的单独排雷结论：日期降序，同日代码升序
    standalone_pairs = [
        (key, v) for key, v in latest_v.items()
        if key[0] in window_set and key not in seen_cand_keys
    ]
    standalone_pairs.sort(key=lambda kv: (-date.fromisoformat(kv[0][0]).toordinal(), str(kv[1].get("ticker") or "")))
    standalone = [dict(v, verdict_history_count=hist_cnt.get(key, 1)) for key, v in standalone_pairs]

    counts = {
        "total": len(ordered_items),
        "focus": sum(1 for x in ordered_items if x.get("tier") == "focus"),
        "reference": sum(1 for x in ordered_items if x.get("tier") == "reference"),
        "keep": sum(1 for x in ordered_items if (x.get("verdict") or {}).get("decision") == "keep"),
        "defer": sum(1 for x in ordered_items if (x.get("verdict") or {}).get("decision") == "defer"),
        "exclude": sum(1 for x in ordered_items if (x.get("verdict") or {}).get("decision") == "exclude"),
        "unreviewed": sum(1 for x in ordered_items if x["verdict_status"] == "unreviewed"),
    }

    if not window:
        summary = "还没有历史候选记录（尚未运行扫描或暂无数据）。"
    else:
        span = "{} 至 {}".format(window[0], window[-1]) if len(window) > 1 else window[0]
        if window_source == "ledger":
            win_prefix = "缺少大盘日线，按台账中有记录的最近 {} 个日期（{}，最新到 {}）".format(len(window), span, latest_d)
        else:
            win_prefix = "最近 {} 个交易日（{}，数据截至 {} 收盘）".format(len(window), span, latest_d)
        if not ordered_items:
            summary = "{}没有发现猎手候选。".format(win_prefix)
        else:
            summary = (
                "{}共发现 {} 只猎手候选（重点档 {} 只、参考档 {} 只）："
                "保留 {} 只、暂缓 {} 只、排除 {} 只、未排雷 {} 只。"
            ).format(
                win_prefix, counts["total"], counts["focus"], counts["reference"],
                counts["keep"], counts["defer"], counts["exclude"], counts["unreviewed"],
            )
        if standalone:
            summary += " 另有 {} 条单独体检写回的排雷记录。".format(len(standalone))

    return {
        "ok": True,
        "days_requested": days,
        "data_date": latest_d,
        "window_dates": window,
        "window_source": window_source,
        "counts": counts,
        "items": ordered_items,
        "by_date": grouped_by_date,
        "standalone_verdicts": standalone,
        "notes_zh": notes,
        "summary_zh": summary,
    }
