"""拉数据：标普 500 名单（维基百科）、日线行情（Yahoo 为主、Massive 为备）、自检。

网络请求、等待、"今天"都可以从外面传入，测试时用模拟回应，不联网。
"""

import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import urllib.parse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import net

Fetch = Callable[..., Tuple[int, bytes]]

WIKI_URL = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
WIKI_UA = "stock-hunter/1.0 (S&P 500 list reader)"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
MASSIVE_URL = "https://api.massive.com/v2/aggs/grouped/locale/us/market/stocks/{day}?adjusted=true"
DEFAULT_HOME = "~/.stock-hunter"
TICKER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,11}$")


def normalize_ticker(raw: Any) -> Optional[str]:
    """校验并规范化股票代码；拦截非字符串、空白、路径穿越和非法字符。"""
    if not isinstance(raw, str):
        return None
    s = raw.strip().upper()
    if not s or ".." in s or not TICKER_RE.match(s):
        return None
    return s


def ticker_key(raw: Any) -> str:
    """股票代码等价归一化键（用于跨 BRK-B / BRK.B 对齐）。"""
    return raw.strip().upper().replace("-", ".") if isinstance(raw, str) else ""


class DataSourceError(RuntimeError):
    """数据来源拿不到或内容不对。"""


class UniverseError(DataSourceError):
    """标普名单文件缺失、无读取权限或损坏。"""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _valid_iso_date(val: Any) -> Optional[str]:
    if not isinstance(val, str) or len(val) != 10 or val[4] != "-" or val[7] != "-":
        return None
    try:
        return date.fromisoformat(val).isoformat()
    except ValueError:
        return None


# ---------- 状态目录与文件 ----------

def resolve_home(arg: Optional[str] = None, env: Optional[Dict[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    raw = arg or env.get("STOCK_HUNTER_HOME") or DEFAULT_HOME
    return Path(raw).expanduser().resolve()


def _write_json_atomic(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def price_file_name(ticker: str) -> str:
    return ticker.replace("^", "_").replace("/", "_") + ".json"


def load_prices(home: Path, ticker: str, folder: str = "prices") -> List[Dict[str, Any]]:
    """folder：prices 是每天扫描用的 2 年数据；history 是历史验证用的 10 年数据。"""
    if not isinstance(ticker, str) or not ticker.strip():
        return []
    path = home / folder / price_file_name(ticker)
    try:
        if not path.is_file():
            return []
        bars = _read_json(path)
    except (OSError, ValueError):
        return []
    return bars if isinstance(bars, list) else []


def save_prices(home: Path, ticker: str, bars: List[Dict[str, Any]], folder: str = "prices") -> None:
    _write_json_atomic(home / folder / price_file_name(ticker), bars)


def load_meta(home: Path) -> Dict[str, Any]:
    """prices-meta.json：massive_stale = 在备用来源里暂时接不上（缺天、坏数据、可疑跳变）的股票。"""
    path = home / "prices-meta.json"
    try:
        meta = _read_json(path) if path.is_file() else {}
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    raw_stale = meta.get("massive_stale")
    return {"massive_stale": list(raw_stale) if isinstance(raw_stale, list) else []}


def load_universe(home: Path) -> Dict[str, Any]:
    """读取并校验 universe.json；缺失、无权限或损坏时抛出 UniverseError。"""
    path = home / "universe.json"
    try:
        exists = path.is_file()
    except OSError as exc:
        raise UniverseError("universe_unreadable",
                            "无法读取标普名单文件（{}），请检查状态目录与文件权限。".format(exc))
    if not exists:
        raise UniverseError("no_universe", "还没有标普名单，先运行 update。")
    try:
        raw = _read_json(path)
    except OSError as exc:
        raise UniverseError("universe_unreadable",
                            "无法读取标普名单文件（{}），请检查状态目录与文件权限。".format(exc))
    except ValueError:
        raise UniverseError("universe_corrupt",
                            "标普名单文件已损坏（JSON 格式错误），请运行 update --universe 重新拉取名单。")
    if not isinstance(raw, dict):
        raise UniverseError("universe_corrupt",
                            "标普名单文件结构不对，请运行 update --universe 重新拉取名单。")
    members = raw.get("members")
    if not isinstance(members, list) or not members:
        raise UniverseError("universe_corrupt",
                            "标普名单文件缺少有效的成分股列表，请运行 update --universe 重新拉取名单。")
    for m in members:
        if not isinstance(m, dict) or not normalize_ticker(m.get("ticker")):
            raise UniverseError("universe_corrupt",
                                "标普名单文件包含无效股票条目，请运行 update --universe 重新拉取名单。")
    return raw


def save_meta(home: Path, meta: Dict[str, Any]) -> None:
    _write_json_atomic(home / "prices-meta.json", {"massive_stale": sorted(set(meta.get("massive_stale") or []))})


def extra_symbols(rules: Dict[str, Any]) -> List[str]:
    """名单之外还要拉的：大盘基金、11 只行业基金、恐慌指数。"""
    return ([rules["benchmark"]["symbol"]] + [v["etf"] for v in rules["sector_etfs"].values()]
            + [rules["vix"]["symbol"]])


# ---------- 标普 500 名单 ----------

class _TableParser(HTMLParser):
    def __init__(self, table_id: str):
        super().__init__(convert_charrefs=True)
        self.table_id = table_id
        self.depth = 0          # 进入目标表格后的表格嵌套深度
        self.rows: List[List[str]] = []
        self.cell: Optional[List[str]] = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            if self.depth:
                self.depth += 1
            elif dict(attrs).get("id") == self.table_id:
                self.depth = 1
        elif self.depth == 1 and tag == "tr":
            self.rows.append([])
        elif self.depth == 1 and tag in ("td", "th"):
            self.cell = []

    def handle_endtag(self, tag):
        if tag == "table" and self.depth:
            self.depth -= 1
        elif self.depth == 1 and tag in ("td", "th") and self.cell is not None:
            if self.rows:
                self.rows[-1].append(" ".join("".join(self.cell).split()))
            self.cell = None

    def handle_data(self, text):
        if self.cell is not None:
            self.cell.append(text)


def parse_sp500_html(html: str) -> List[Dict[str, str]]:
    parser = _TableParser("constituents")
    parser.feed(html)
    rows = [r for r in parser.rows if r]
    if len(rows) < 2:
        raise DataSourceError("维基百科页面里找不到标普 500 成分股表格")
    header = rows[0]
    try:
        i_sym, i_name, i_sector = header.index("Symbol"), header.index("Security"), header.index("GICS Sector")
    except ValueError:
        raise DataSourceError("维基百科成分股表格的表头变了：{}".format(header))
    members = []
    for r in rows[1:]:
        if len(r) <= max(i_sym, i_name, i_sector) or not r[i_sym]:
            continue
        members.append({"ticker": r[i_sym].strip(), "name": r[i_name], "sector": r[i_sector]})
    if not members:
        raise DataSourceError("维基百科成分股表格是空的")
    return members


def ensure_universe(home: Path, rules: Dict[str, Any], fetch: Fetch = net.http_get,
                    today: Optional[date] = None, force: bool = False) -> Dict[str, Any]:
    """每月第一次运行（或强制）时刷新名单；拉不到就沿用旧名单；旧名单损坏时自动重新拉取恢复。"""
    today = today or datetime.now(timezone.utc).date()
    path = home / "universe.json"
    existing: Optional[Dict[str, Any]] = None
    try:
        existing = load_universe(home)
    except UniverseError as exc:
        if exc.reason == "universe_unreadable":
            raise DataSourceError(str(exc))
        existing = None
    updated_str = existing.get("updated") if existing and isinstance(existing.get("updated"), str) else ""
    if existing and not force and updated_str[:7] == today.isoformat()[:7]:
        return dict(existing, refreshed=False, changes=None, note_zh="")

    status, body = fetch(WIKI_URL, headers={"User-Agent": WIKI_UA})
    members, problem = None, None
    if status != 200:
        problem = "维基百科返回状态 {}".format(status)
    else:
        try:
            members = parse_sp500_html(body.decode("utf-8", "replace"))
        except DataSourceError as exc:
            problem = str(exc)
    if members and existing and len(members) < 0.8 * len(existing["members"]):
        problem, members = "新名单只有 {} 只，比旧名单少太多，疑似页面结构变化".format(len(members)), None

    if members is None:
        if not existing:
            raise DataSourceError("拿不到标普 500 名单（{}），本机也没有旧名单".format(problem))
        return dict(existing, refreshed=False, changes=None,
                    note_zh="名单刷新失败（{}），沿用 {} 的名单".format(problem, existing["updated"]))

    old = {m["ticker"] for m in existing["members"]} if existing else set()
    new = {m["ticker"] for m in members}
    changes = {"added": sorted(new - old), "removed": sorted(old - new)} if existing else None
    record = {"updated": today.isoformat(), "source": "wikipedia", "members": members}
    _write_json_atomic(path, record)
    if changes is None or changes["added"] or changes["removed"]:
        (home / "logs").mkdir(parents=True, exist_ok=True)
        entry = {"date": today.isoformat(), "count": len(members)}
        entry.update(changes or {"event": "created"})
        with (home / "logs" / "universe-changes.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return dict(record, refreshed=True, changes=changes, note_zh="")


# ---------- Yahoo ----------

def yahoo_symbol(ticker: str) -> str:
    return ticker.replace(".", "-").replace("^", "%5E")


def _utc_date(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, tz=timezone.utc).date().isoformat()


# 美股收盘后再等这么久才把当天算作"已收盘"（Yahoo 收盘后几分钟内还会修正最终价）
CLOSE_BUFFER_SECONDS = 15 * 60


def _us_dst_bounds_utc(year: int) -> Tuple[datetime, datetime]:
    """美国现行夏令时（2007 年起）的 UTC 起止边界：3 月第 2 个周日 07:00 UTC 至 11 月第 1 个周日 06:00 UTC。"""
    mar1 = date(year, 3, 1)
    mar_2nd_sun = 8 + (6 - mar1.weekday()) % 7
    nov1 = date(year, 11, 1)
    nov_1st_sun = 1 + (6 - nov1.weekday()) % 7
    return (
        datetime(year, 3, mar_2nd_sun, 7, 0, tzinfo=timezone.utc),
        datetime(year, 11, nov_1st_sun, 6, 0, tzinfo=timezone.utc),
    )


def _et_offset_hours(day: date) -> int:
    """美东时间相对 UTC 的小时数（夏令时 -4，冬令时 -5）；无系统时区库时按美国法定夏令时规则推算。"""
    try:
        from zoneinfo import ZoneInfo
        noon = datetime(day.year, day.month, day.day, 12, tzinfo=ZoneInfo("America/New_York"))
        return int(noon.utcoffset().total_seconds() // 3600)
    except Exception:
        noon_utc = datetime(day.year, day.month, day.day, 17, 0, tzinfo=timezone.utc)
        dst_start, dst_end = _us_dst_bounds_utc(day.year)
        return -4 if dst_start <= noon_utc < dst_end else -5


def _et_date(seconds: float) -> str:
    """将 Unix 时间戳（秒）转为美东自然日（YYYY-MM-DD）；兼容无系统 tzdata 容器。"""
    dt_utc = datetime.fromtimestamp(seconds, tz=timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return dt_utc.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:
        dst_start, dst_end = _us_dst_bounds_utc(dt_utc.year)
        offset_h = -4 if dst_start <= dt_utc < dst_end else -5
        return (dt_utc + timedelta(hours=offset_h)).date().isoformat()


def session_closed(day_iso: str, now: float) -> bool:
    """那一天的美股常规交易是否已经收盘（含缓冲）。"""
    d = date.fromisoformat(day_iso)
    close_utc = datetime(d.year, d.month, d.day, 16, 0, tzinfo=timezone.utc).timestamp() \
        - _et_offset_hours(d) * 3600
    return now >= close_utc + CLOSE_BUFFER_SECONDS


def _last_bar_unfinished(res: Dict[str, Any], last_stamp: float, last_date: str, now: float) -> bool:
    reg = ((res.get("meta") or {}).get("currentTradingPeriod") or {}).get("regular") or {}
    start, end = reg.get("start"), reg.get("end")
    clock_says_open = not session_closed(last_date, now)
    if isinstance(start, (int, float)) and isinstance(end, (int, float)):
        same_session = last_stamp >= start - 6 * 3600
        return clock_says_open or (same_session and now < end + CLOSE_BUFFER_SECONDS)
    return clock_says_open


def parse_yahoo_chart(payload: Dict[str, Any], now: Optional[float] = None) -> List[Dict[str, Any]]:
    """按复权口径整理：收盘取复权收盘价，开高低同比例缩放，成交量用原始值，日期取 UTC 日期。
    给了 now（当前时刻）时，丢掉还没收盘的当天数据，只保留完整交易日。"""
    try:
        res = payload["chart"]["result"][0]
        stamps = res.get("timestamp") or []
        q = res["indicators"]["quote"][0]
        adj_list = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    except (KeyError, IndexError, TypeError, AttributeError):
        raise DataSourceError("Yahoo 返回的内容格式不对")
    by_date: Dict[str, Dict[str, Any]] = {}
    for i, stamp in enumerate(stamps):
        try:
            o, h, l, c, v = q["open"][i], q["high"][i], q["low"][i], q["close"][i], q["volume"][i]
            a = adj_list[i] if adj_list else c
            if None in (o, h, l, c, a) or min(o, h, l, c, a) <= 0:
                continue
            ratio = a / c
            day = _utc_date(stamp)
        except (KeyError, IndexError, TypeError, ValueError, OverflowError, OSError, AttributeError):
            continue
        by_date[day] = {"date": day, "open": o * ratio, "high": h * ratio,
                        "low": l * ratio, "close": a, "volume": v or 0, "_ts": stamp}
    bars = [by_date[d] for d in sorted(by_date)]
    if now is not None and bars and _last_bar_unfinished(res, bars[-1]["_ts"], bars[-1]["date"], now):
        bars.pop()
    for b in bars:
        del b["_ts"]
    return bars


def fetch_yahoo_bars(ticker: str, rng: str, fetch: Fetch,
                     now: Optional[float] = None) -> Tuple[int, List[Dict[str, Any]]]:
    status, body = fetch(YAHOO_URL.format(sym=yahoo_symbol(ticker), rng=rng),
                         headers={"User-Agent": net.BROWSER_UA})
    if status != 200:
        return status, []
    try:
        bars = parse_yahoo_chart(json.loads(body), now=now)
    except (ValueError, TypeError, KeyError, AttributeError, DataSourceError):
        return -1, []
    return (status, bars) if bars else (-1, [])


YAHOO_REFUSED = {0, 403, 429}


STAGING_MAX_AGE_SECONDS = 6 * 3600     # 比任何一次正常更新都长得多


def clean_stale_staging(home: Path, now: Optional[float] = None) -> None:
    """进程被强制结束时 .staging-* 临时目录来不及删，下次运行时清掉。
    只清理放了 6 小时以上的：新的可能是另一个正在跑的任务在用。"""
    import time
    now = time.time() if now is None else now
    if home.is_dir():
        for d in home.glob(".staging-*"):
            try:
                if now - d.stat().st_mtime > STAGING_MAX_AGE_SECONDS:
                    shutil.rmtree(str(d), ignore_errors=True)
            except OSError:
                continue


def _update_yahoo(home, rules, members, extras, fetch, sleep, now,
                  rng: Optional[str] = None, folder: str = "prices") -> Dict[str, Any]:
    cfg = rules["data"]
    lo, hi = cfg["request_interval_seconds"]
    detect = cfg["yahoo_block_detect_requests"]
    member_set = set(members)
    home.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=str(home), prefix=".staging-"))
    fails: List[str] = []
    refused = 0                       # 被拒类失败（限流、拒绝、网络不通）的次数
    streak = 0                        # 连续失败次数
    last_dates: Dict[str, str] = {}
    try:
        for idx, sym in enumerate(members + extras):
            if idx:
                sleep(random.uniform(lo, hi))
            status, bars = fetch_yahoo_bars(sym, rng or cfg["daily_range"], fetch, now=now)
            if status == 200 and len(bars) >= rules["min_history_days"]:
                _write_json_atomic(staging / price_file_name(sym), bars)
                last_dates[sym] = bars[-1]["date"]
                streak = 0
            else:
                fails.append(sym)
                streak += 1
                refused += status in YAHOO_REFUSED
            if (idx + 1 == detect and len(fails) == detect) or streak >= cfg["yahoo_block_consecutive_failures"]:
                return {"ok": False, "reason": "yahoo_blocked", "source": "yahoo"}
        member_fails = sorted(f for f in fails if f in member_set)
        if len(member_fails) > cfg["max_failures"]:
            reason = "yahoo_blocked" if refused >= 0.8 * len(fails) else "too_many_failures"
            return {"ok": False, "reason": reason, "source": "yahoo",
                    "failed": len(member_fails), "failed_tickers": member_fails[:50]}
        (home / folder).mkdir(parents=True, exist_ok=True)
        for f in staging.iterdir():
            os.replace(str(f), str(home / folder / f.name))
        if folder == "prices":
            meta = load_meta(home)
            meta["massive_stale"] = [x for x in meta["massive_stale"] if x not in last_dates]
            save_meta(home, meta)
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)
    for sym in member_fails:
        old = load_prices(home, sym, folder)
        if old:
            last_dates[sym] = old[-1]["date"]
    member_dates = [d for s, d in last_dates.items() if s in member_set]
    return {"ok": True, "source": "yahoo", "succeeded": len(members) - len(member_fails),
            "failed": len(member_fails), "failed_tickers": member_fails,
            "extra_failed": sorted(f for f in fails if f not in member_set),
            "latest_date": max(member_dates) if member_dates else None, "notes_zh": []}


# ---------- Massive（备用） ----------

def _weekdays_after(last: date, today: date) -> List[date]:
    out, d = [], last + timedelta(days=1)
    while d <= today:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


# 每补这么多天就把进度存一次：全新安装要补约 300 天（近一小时），任务超时被打断时已补的不能丢
MASSIVE_CHECKPOINT_DAYS = 20
MASSIVE_SPLITS_URL = ("https://api.massive.com/v3/reference/splits"
                      "?execution_date.gte={start}&execution_date.lte={end}&limit=1000")
MASSIVE_TICKER_URL = ("https://api.massive.com/v2/aggs/ticker/{ticker}/range/1/day/{start}/{end}"
                      "?adjusted=true&sort=asc&limit=50000")
# 按天往后接时：一晚涨到 1.8 倍以上或跌到 0.55 倍以下，先冻结（可能是拆股记录还没出来、代码换手，
# 也可能是真实暴涨暴跌）。留出余量：2 拆 1 查不到记录时比例在 0.5 附近，不能刚好落在范围内被接上。
SUSPECT_JUMP_LOW, SUSPECT_JUMP_HIGH = 0.55, 1.8
# 整段重拉的数据来自同一时刻、口径一致，只拦"代码换手"这类极端跳变（实测 BNY 13.4 倍）。
# 所以真实暴跌只会冻结一天：下一轮整段重拉确认是真跌，就恢复。
WHOLE_SERIES_JUMP_LOW, WHOLE_SERIES_JUMP_HIGH = 1 / 3.0, 3.0
# 某天（最近 3 天内）返回的股票不到应有的这个比例，当作"数据还没出全"，这次先停，不冻结任何股票
MIN_DAY_COVERAGE = 0.9
# 每轮最多整段重拉几只"被冻结或本地没数据"的股票（每只一次请求，受免费额度限制），按日期轮换
MAX_RECOVERY_PER_RUN = 5
# 整段重拉的结果最后一天不早于最近收盘日往前这么多个交易日，就算拉到了（休市、接口晚一天都能容忍，缺的天按天补）
RECOVERY_LAG_DAYS = 5
# 拆股查询往回多看这么多天：拆股记录可能晚于拆股当天才出现
SPLIT_LOOKBACK_DAYS = 30
# 本地拆股当天的价格比和拆股比例相差不到这个比例，说明本地还是拆股前的价位，要整段重拉
SPLIT_RATIO_TOLERANCE = 0.15
# 免费版只有约 2 年历史
MASSIVE_FREE_YEARS = 2


def _range_years(rng: str) -> int:
    try:
        return max(1, int(rng.rstrip("y")))
    except ValueError:
        return 2


def _bad_bar(r: Dict[str, Any]) -> bool:
    vals = [r.get(k) for k in ("o", "h", "l", "c")]
    t_val = r.get("t")
    vol = r.get("v")
    if None in vals or t_val is None or isinstance(t_val, bool) or not isinstance(t_val, (int, float)):
        return True
    if vol is not None and (isinstance(vol, bool) or not isinstance(vol, (int, float))):
        return True
    try:
        if not math.isfinite(t_val):
            return True
        if vol is not None and (not math.isfinite(vol) or vol < 0):
            return True
        for v in vals:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                return True
        _utc_date(t_val / 1000.0)
        _et_date(t_val / 1000.0)
    except (ValueError, OverflowError, OSError):
        return True
    return False


def _grouped_bar_date(r: Dict[str, Any]) -> str:
    """Massive 全市场按日接口（/grouped/.../{day}）返回当日收盘/盘后结束时间戳（美东 16:00 或 20:00，
    23/5 盘后扩展后对应 UTC 次日 00:00/01:00），必须按美东日期归属美股交易日。"""
    return _et_date(r["t"] / 1000.0)


def _to_bar(r: Dict[str, Any], bar_date: Optional[str] = None) -> Dict[str, Any]:
    """将 Massive 原始 K 线转为标准 bar。
    - Grouped 按日接口显式传入经校验的 bar_date（美股交易日）；
    - 单只整段接口（/ticker/{T}/range/1/day/...）返回交易日聚合窗口起点（旧日美东 00:00 = UTC 04:00/05:00，
      23/5 夜盘后美东前晚 21:00 = UTC 01:00/02:00），UTC 日期稳定落在对应美股交易日当天。"""
    d_str = bar_date if bar_date is not None else _utc_date(r["t"] / 1000.0)
    return {"date": d_str, "open": r["o"], "high": r["h"],
            "low": r["l"], "close": r["c"], "volume": r.get("v") or 0}


def _suspect(prev_close: float, open_price: float) -> bool:
    return not SUSPECT_JUMP_LOW <= open_price / prev_close <= SUSPECT_JUMP_HIGH


def _fetch_splits(call, start: date, end: date) -> Optional[List[Dict[str, Any]]]:
    """一段时间里全市场的拆股记录（跟着 next_url 翻页）。查不到返回 None。"""
    url = MASSIVE_SPLITS_URL.format(start=start.isoformat(), end=end.isoformat())
    out: List[Dict[str, Any]] = []
    while url:
        status, body = call(url)
        if status != 200:
            return None
        try:
            payload = json.loads(body)
            out.extend(payload.get("results") or [])
            url = payload.get("next_url")
        except (ValueError, AttributeError):
            return None
    return out


def _fetch_whole_series(call, ticker: str, start: date, end: date) -> Optional[List[Dict[str, Any]]]:
    """单只股票一整段日线（按"现在"的拆股口径调整，前后一致）。拿不到、有坏数据或可疑跳变时返回 None。"""
    q_sym = urllib.parse.quote(ticker, safe="")
    status, body = call(MASSIVE_TICKER_URL.format(ticker=q_sym, start=start.isoformat(), end=end.isoformat()))
    if status != 200:
        return None
    try:
        rows = json.loads(body).get("results") or []
    except (ValueError, AttributeError):
        return None
    if not rows or any(not isinstance(r, dict) or _bad_bar(r) for r in rows):
        return None
    bars = [_to_bar(r) for r in rows]
    bars = [b for b in bars if b["date"] <= end.isoformat()]
    if not bars:
        return None
    if any(a["date"] >= b["date"] for a, b in zip(bars, bars[1:])):
        return None
    if any(not WHOLE_SERIES_JUMP_LOW <= b["open"] / a["close"] <= WHOLE_SERIES_JUMP_HIGH
           for a, b in zip(bars, bars[1:])):
        return None
    return bars


def _needs_split_refetch(series: List[Dict[str, Any]], rec: Dict[str, Any]) -> bool:
    """这条拆股记录有没有反映在本地数据里：拆股日在本地最后一天之后，或者本地拆股当天的价格比
    还接近拆股比例（说明当天按拆股前的价位接上了），都要整段重拉。"""
    ed = rec.get("execution_date", "")
    if not series or ed > series[-1]["date"]:
        return True
    ratio = rec["split_from"] / rec["split_to"]
    if abs(ratio - 1.0) < 0.05:
        return False
    for k in range(1, len(series)):
        if series[k]["date"] >= ed:
            jump = series[k]["open"] / series[k - 1]["close"]
            return abs(jump / ratio - 1.0) < SPLIT_RATIO_TOLERANCE
    return False


def _update_massive(home, rules, members, key, fetch, sleep, today, now) -> Dict[str, Any]:
    """备用来源：一次一天、全市场一起补。

    Massive 的价格按"查询那一刻"之前发生过的所有拆股调整，不同时间拉的数据价位可能不同。做法：
    1. 每轮开始查一次"本地最后一天之后"全市场的拆股；发生拆股的股票，用单只股票接口把整段重拉一遍。
       整段重拉的数据都是同一时刻的口径，天然一致；重复执行结果也一样。拆股查询失败时，本轮什么都不接。
    2. 被冻结的股票（massive_stale）每轮试着整段重拉几只，拉到连贯的数据就解冻。
    3. 再一天一天往后接。某只股票缺了某天、数据坏了或一晚可疑跳变，就冻结（不再往后接，免得留下缺口
       或拼出假涨跌）。某天返回的股票明显不全，当作"还没出全"，这次先停。
    日期一律用"最近一个已收盘的美股交易日"，不用 UTC 日期，免得提前算进还没生效的拆股。"""
    cfg = rules["data"]
    cap = cfg["massive_backfill_trading_days"]
    gap = cfg["massive_min_interval_seconds"]
    auth = {"Authorization": "Bearer " + key}
    wanted = members + [s for s in extra_symbols(rules) if s != rules["vix"]["symbol"]]
    store = {s: load_prices(home, s) for s in wanted}
    meta = load_meta(home)
    stale = set(meta["massive_stale"])
    window = [d for d in _weekdays_after(today - timedelta(days=int(cap * 7 / 5) + 10), today)
              if session_closed(d.isoformat(), now)][-cap:]
    last_closed = window[-1] if window else today
    # 整段重拉往回拉多久：比"每天扫描用的年数"少 30 天，给免费版"只有 2 年历史"留余量
    # （实测 2026-12-07 从 730 天前拉仍可用，但边界怎么算不确定）；700 天约 480 个交易日，够算 200 天均线和一年高点
    series_start = last_closed - timedelta(
        days=min(_range_years(cfg["daily_range"]), MASSIVE_FREE_YEARS) * 365 - 30)
    notes = ["这一轮用的是备用来源 Massive：价格按拆股调整、不含分红调整；它没有恐慌指数，恐慌指数沿用旧数据或写\"查不到\""]
    calls = 0
    changed = set()

    def call(url):
        nonlocal calls
        if calls:
            sleep(gap)
        calls += 1
        return net.get_with_retry(fetch, url, auth, sleep)

    def freeze(sym, why):
        if sym not in stale:
            stale.add(sym)
            notes.append("{} {}，暂停往后接（下次运行会试着整段重拉）".format(sym, why))

    def checkpoint():
        keep = _range_years(cfg["daily_range"]) * 262          # 每年约 252 个交易日，多留一点
        for sym in changed:
            save_prices(home, sym, store[sym][-keep:])
        changed.clear()
        save_meta(home, {"massive_stale": sorted(stale)})

    def finish(error, fetched, days, pending=None):
        checkpoint()
        member_dates = [store[s][-1]["date"] for s in members if store[s]]
        missing = sorted(s for s in members if len(store[s]) < rules["min_history_days"] or s in stale)
        ok = error is None and len(missing) <= cfg["max_failures"]
        res = {"ok": ok, "source": "massive", "succeeded": len(members) - len(missing),
               "failed": len(missing), "failed_tickers": missing,
               "extra_failed": sorted(s for s in wanted if s not in members and s in stale),
               "latest_date": max(member_dates) if member_dates else None,
               "days_planned": len(days), "days_fetched": fetched, "notes_zh": notes}
        if pending:
            res["pending_day"] = pending
        if error:
            res["reason"] = "massive_error"
            notes.append(error + "（已自动重试 3 次）；已补的照常保存，下次运行会接着补")
        elif not ok:
            res["reason"] = "too_many_failures"
            notes.append("还有 {} 只数据不够或暂时接不上（全新安装时要攒够 {} 个交易日才能评估），已补的照常保存".format(
                len(missing), rules["min_history_days"]))
        return res

    # 落后太多、超出补数范围的：冻结，交给下面的整段重拉去恢复
    if window:
        for sym, bars in store.items():
            if bars and _weekdays_after(date.fromisoformat(bars[-1]["date"]), window[0] - timedelta(days=1)):
                freeze(sym, "数据落后太多、超出补数范围")

    # 1) 拆股：发生拆股的股票整段重拉
    live = [s for s in wanted if store[s] and s not in stale]
    if live:
        since = date.fromisoformat(min(store[s][-1]["date"] for s in live)) - timedelta(days=SPLIT_LOOKBACK_DAYS)
        if since < last_closed:
            splits = _fetch_splits(call, since + timedelta(days=1), last_closed)
            if splits is None:
                return finish("拆股记录查不到，为免拼出假涨跌，本轮一天都不接", 0, [])
            live_set = set(live)
            affected = sorted({r["ticker"] for r in splits
                               if isinstance(r, dict) and r.get("ticker") in live_set
                               and r.get("split_from") and r.get("split_to")
                               and _needs_split_refetch(store[r["ticker"]], r)})
            for sym in affected:
                bars = _fetch_whole_series(call, sym, series_start, last_closed)
                if bars is None:
                    freeze(sym, "发生了拆股，但整段重拉没拿到连贯的数据")
                    continue
                store[sym] = bars
                changed.add(sym)
                notes.append("检测到拆股：{}，已整段重拉（{} 至 {}）".format(sym, bars[0]["date"], bars[-1]["date"]))

    # 2) 恢复：被冻结的股票，以及（不是全新安装时）本地还没数据的新股票，试着整段重拉；名额按日期轮换
    candidates = sorted(s for s in store if s in stale or (live and not store[s]))
    if candidates:
        k = (last_closed.toordinal() * MAX_RECOVERY_PER_RUN) % len(candidates)   # 每个交易日往后挪一整批
        recent = window[-RECOVERY_LAG_DAYS].isoformat() if len(window) >= RECOVERY_LAG_DAYS else ""
        for sym in (candidates[k:] + candidates[:k])[:MAX_RECOVERY_PER_RUN]:
            bars = _fetch_whole_series(call, sym, series_start, last_closed)
            if bars and bars[-1]["date"] >= recent:
                store[sym] = bars
                changed.add(sym)
                notes.append("{} 已整段重拉（{} 至 {}）{}".format(
                    sym, bars[0]["date"], bars[-1]["date"], "，恢复正常" if sym in stale else ""))
                stale.discard(sym)

    # 3) 一天一天往后接
    live = [s for s in wanted if store[s] and s not in stale]
    lasts = [store[s][-1]["date"] for s in live]
    days = [d for d in window if not lasts or d.isoformat() > min(lasts)]
    fetched = 0
    for i, day in enumerate(days):
        status, body = call(MASSIVE_URL.format(day=day.isoformat()))
        recent_day = day in window[-3:]                    # 最近 3 个交易日（按交易日算，跨周末也对）
        if status == 403 and recent_day:
            notes.append("{} 的数据还没开放（免费版收盘后要等一段时间），下次运行再补".format(day.isoformat()))
            return finish(None, fetched, days, pending=day.isoformat())
        if status != 200:
            return finish("Massive 在 {} 返回状态 {}".format(day.isoformat(), status), fetched, days)
        try:
            results = json.loads(body).get("results") or []
        except (ValueError, AttributeError):
            return finish("Massive 在 {} 返回的内容格式不对".format(day.isoformat()), fetched, days)
        if not results:
            fetched += 1
            continue                                       # 休市日
        d_iso = day.isoformat()
        got = {r["T"]: r for r in results if isinstance(r, dict) and r.get("T") in store}
        valid_got = {s: r for s, r in got.items() if not _bad_bar(r) and _grouped_bar_date(r) == d_iso}
        expected = [s for s in wanted if s not in stale and store[s] and store[s][-1]["date"] < d_iso]
        # 大面积错日或坏数据熔断（覆盖所有日期，防止绕过覆盖率检查一次性把全市场冻结进 massive_stale）
        if expected:
            bad_returned = sum(1 for s in expected if s in got and s not in valid_got)
            if bad_returned > (1.0 - MIN_DAY_COVERAGE) * len(expected):
                return finish(
                    "Massive 在 {} 返回的大批数据日期与请求交易日不一致或存在损坏（{}/{} 只异常），本轮先停、不冻结股票".format(
                        d_iso, bad_returned, len(expected)),
                    fetched, days,
                )
        elif len(got) >= 5 and len(valid_got) < MIN_DAY_COVERAGE * len(got):
            return finish(
                "Massive 在 {} 返回的大批数据日期与请求交易日不一致或存在损坏（{}/{} 只异常），本轮先停".format(
                    d_iso, len(got) - len(valid_got), len(got)),
                fetched, days,
            )
        if expected and recent_day and sum(1 for s in expected if s in valid_got) < MIN_DAY_COVERAGE * len(expected):
            notes.append("{} 的数据还没出全（只返回了应有股票的一部分），这次先停，下次运行再补".format(d_iso))
            return finish(None, fetched, days, pending=d_iso)
        fetched += 1
        for sym in wanted:
            series = store[sym]
            if sym in stale or (series and series[-1]["date"] >= d_iso):
                continue
            r = got.get(sym)
            if r is None or _bad_bar(r):
                if series:                                 # 有旧数据却缺了这天：再往后接会留下缺口
                    freeze(sym, "在 {} {}".format(d_iso, "备用来源没有它的数据" if r is None else "的数据有问题"))
                continue
            g_date = _grouped_bar_date(r)
            if g_date != d_iso:
                if series:
                    freeze(sym, "在 {} 返回的数据日期为 {}，与请求交易日不一致".format(d_iso, g_date))
                continue
            if series and _suspect(series[-1]["close"], r["o"]):
                freeze(sym, "在 {} 开盘价是前一天收盘的 {:.2f} 倍（可能是拆股记录还没出来、代码换手，或真实暴涨暴跌）".format(
                    d_iso, r["o"] / series[-1]["close"]))
                continue
            series.append(_to_bar(r, bar_date=d_iso))
            changed.add(sym)
        if (i + 1) % MASSIVE_CHECKPOINT_DAYS == 0:
            checkpoint()
    return finish(None, fetched, days)


# ---------- 对外：更新 ----------

def update(home: Path, rules: Dict[str, Any], fetch: Fetch = net.http_get,
           sleep: Callable[[float], None] = None, today: Optional[date] = None,
           env: Optional[Dict[str, str]] = None, source: str = "auto",
           force_universe: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
    import time
    sleep = sleep or time.sleep
    now = time.time() if now is None else now
    env = os.environ if env is None else env
    today = today or datetime.now(timezone.utc).date()
    clean_stale_staging(home, now)
    uni = ensure_universe(home, rules, fetch=fetch, today=today, force=force_universe)
    members = [m["ticker"] for m in uni["members"]]
    key = env.get("MASSIVE_API_KEY", "").strip()
    notes = [uni["note_zh"]] if uni.get("note_zh") else []

    if source in ("auto", "yahoo"):
        res = _update_yahoo(home, rules, members, extra_symbols(rules), fetch, sleep, now)
        if res["ok"] or res["reason"] != "yahoo_blocked" or source == "yahoo" or not key:
            return _finish_with_track(home, rules, res, uni, members, notes, key_missing=not key)
        notes.append("Yahoo 连续拒绝请求，自动改用备用来源 Massive")
    if not key:
        return _finish({"ok": False, "reason": "massive_key_missing", "source": "massive"},
                       uni, members, notes, key_missing=True)
    res = _update_massive(home, rules, members, key, fetch, sleep, today, now)
    return _finish_with_track(home, rules, res, uni, members, notes, key_missing=False)


def _finish_with_track(home: Path, rules: Dict[str, Any], res, uni, members, notes, key_missing) -> Dict[str, Any]:
    out = _finish(res, uni, members, notes, key_missing=key_missing)
    if out.get("ok") and (home / "ledger" / "candidates.jsonl").is_file():
        try:
            from . import tracker
            out["track_refresh"] = tracker.refresh_snapshots(home, rules)
        except Exception as exc:
            out["notes_zh"].append("战绩快照刷新失败（不影响本次行情更新）：{}".format(exc))
    return out


def update_history(home: Path, rules: Dict[str, Any], fetch: Fetch = net.http_get,
                   sleep: Callable[[float], None] = None, today: Optional[date] = None,
                   now: Optional[float] = None) -> Dict[str, Any]:
    """历史验证用的长历史（默认 10 年），单独存在 history/，不影响每天扫描用的 prices/。
    只能走 Yahoo：备用来源 Massive 免费版只有 2 年历史。"""
    import time
    sleep = sleep or time.sleep
    now = time.time() if now is None else now
    today = today or datetime.now(timezone.utc).date()
    clean_stale_staging(home, now)
    uni = ensure_universe(home, rules, fetch=fetch, today=today)
    members = [m["ticker"] for m in uni["members"]]
    res = _update_yahoo(home, rules, members, extra_symbols(rules), fetch, sleep, now,
                        rng=rules["data"]["history_range"], folder="history")
    return _finish(res, uni, members, [], key_missing=False)


def _finish(res, uni, members, notes, key_missing) -> Dict[str, Any]:
    res.setdefault("notes_zh", [])
    res["notes_zh"] = notes + res["notes_zh"]
    res.update({"universe_total": len(members), "universe_updated": uni["updated"],
                "universe_refreshed": uni["refreshed"], "universe_changes": uni["changes"]})
    res.setdefault("latest_date", None)
    if res["ok"]:
        res["summary_zh"] = "行情已更新（来源：{}）：名单 {} 只，成功 {} 只，失败 {} 只，数据最新到 {}。".format(
            res["source"], len(members), res["succeeded"], res["failed"], res["latest_date"])
        if res.get("pending_day"):
            res["summary_zh"] += "{} 的数据还没开放，下次运行再补。".format(res["pending_day"])
    elif res["reason"] == "yahoo_blocked":
        res["summary_zh"] = "Yahoo 拒绝请求，本轮行情数据一只都没改。" + (
            "可以配置备用来源：去 massive.com 免费注册，把钥匙设成环境变量 MASSIVE_API_KEY 后重试。"
            if key_missing else "")
    elif res["reason"] == "too_many_failures":
        if res["source"] == "massive":
            res["summary_zh"] = "备用来源 Massive：还有 {} 只数据不够或没接上，暂时不能用于扫描；已补的数据已保存，下次运行接着补。".format(
                res["failed"])
        else:
            res["summary_zh"] = "拉取失败 {} 只，超过上限，本轮作废，行情数据一只都没改（标普名单照常按月刷新）。".format(res["failed"])
    elif res["reason"] == "massive_key_missing":
        res["summary_zh"] = "指定了备用来源 Massive，但没有配置环境变量 MASSIVE_API_KEY。"
    else:
        res["summary_zh"] = "备用来源 Massive 出错，只更新到 {}。".format(res.get("latest_date"))
    return res


def _bar_latest_date(bars: List[Any]) -> Optional[str]:
    """安全提取行情序列里最后一个合法 YYYY-MM-DD 日期，忽略非字典或畸形条目。"""
    for item in reversed(bars):
        if isinstance(item, dict):
            d = _valid_iso_date(item.get("date"))
            if d:
                return d
    return None


def latest_date(home: Path, tickers: List[str], folder: str = "prices") -> Optional[str]:
    dates = []
    for t in tickers:
        if not isinstance(t, str) or not t.strip():
            continue
        d = _bar_latest_date(load_prices(home, t, folder))
        if d:
            dates.append(d)
    return max(dates) if dates else None


def resolve_majority_market_dates(
    member_bars: Dict[str, List[Dict[str, Any]]], total_members: int
) -> Tuple[Optional[str], List[str]]:
    """按标普全名单统计：确定严格过半成分股到达的最新交易日，以及过半成分股覆盖的全部交易日序列。
    不单靠大盘（SPY）决定交易日历，避免 SPY 个别天缺数据或滞后导致全市场漏扫、吞候选或误拒排雷。"""
    if total_members <= 0:
        return None, []
    last_dates: List[str] = []
    for bars in member_bars.values():
        d = _bar_latest_date(bars) if bars else None
        if d:
            last_dates.append(d)
    if len(last_dates) * 2 <= total_members:
        return None, []
    unique_desc = sorted(set(last_dates), reverse=True)
    majority_latest = None
    for d in unique_desc:
        if sum(1 for x in last_dates if x >= d) * 2 > total_members:
            majority_latest = d
            break
    if majority_latest is None:
        return None, []

    counts: Counter = Counter()
    for bars in member_bars.values():
        seen_for_member = set()
        for b in bars:
            if not isinstance(b, dict):
                continue
            d = _valid_iso_date(b.get("date"))
            if d and d <= majority_latest and d not in seen_for_member:
                seen_for_member.add(d)
                counts[d] += 1
    trading_dates = sorted(d for d, cnt in counts.items() if cnt * 2 > total_members)
    if majority_latest not in trading_dates:
        trading_dates.append(majority_latest)
        trading_dates.sort()
    return majority_latest, trading_dates


def load_trading_dates(home: Path, rules: Dict[str, Any]) -> Tuple[set, set]:
    """加载本地真实已收盘交易日历，返回 (大盘 SPY 日期集合, 过半标普成分股日期集合)。
    沿用扫描时的过半成分股判断，避免大盘滞后一天或偶发缺日时误判真实交易日。"""
    bench_bars = load_prices(home, rules["benchmark"]["symbol"])
    bench_dates = {
        d for b in bench_bars
        if isinstance(b, dict) and (d := _valid_iso_date(b.get("date"))) is not None
    }
    majority_dates: set = set()
    try:
        members = load_universe(home)["members"]
    except UniverseError:
        members = []
    if members:
        member_bars = {m["ticker"]: load_prices(home, m["ticker"]) for m in members}
        _, m_dates = resolve_majority_market_dates(member_bars, len(members))
        majority_dates = set(m_dates)
    return bench_dates, majority_dates


# ---------- 自检 ----------

def selfcheck(home: Path, rules: Dict[str, Any], fetch: Fetch = net.http_get,
              env: Optional[Dict[str, str]] = None,
              today: Optional[date] = None) -> Dict[str, Any]:
    env = os.environ if env is None else env
    today = today or datetime.now(timezone.utc).date()
    items = []

    def add(item, status, detail, fix=""):
        items.append({"item": item, "status": status, "detail_zh": detail, "fix_zh": fix})

    py_ok = sys.version_info >= (3, 9)
    add("python", "ok" if py_ok else "fail", "Python {}.{}".format(*sys.version_info[:2]),
        "" if py_ok else "需要 Python 3.9 或更高版本")
    try:
        home.mkdir(parents=True, exist_ok=True)
        fd, probe_path = tempfile.mkstemp(prefix=".write-test-", dir=str(home))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("ok")
        finally:
            try:
                os.unlink(probe_path)
            except OSError:
                pass
        add("home", "ok", "状态目录可写：{}".format(home))
    except OSError as exc:
        add("home", "fail", "状态目录不可写：{}（{}）".format(home, exc),
            "把环境变量 STOCK_HUNTER_HOME 设成一个可写的目录，或用 --home 指定")
    add("rules", "ok", "规则文件第 {} 版".format(rules["version"]))

    import time
    status, bars = fetch_yahoo_bars(rules["benchmark"]["symbol"], "5d", fetch, now=time.time())
    if status == 200 and bars:
        add("yahoo", "ok", "Yahoo 可以访问，{} 最新到 {}".format(rules["benchmark"]["symbol"], bars[-1]["date"]))
    else:
        add("yahoo", "fail", "Yahoo 拒绝或无法访问（状态 {}）".format(status),
            "稍后再试；或配置备用来源：去 massive.com 免费注册，设置环境变量 MASSIVE_API_KEY")
    if env.get("MASSIVE_API_KEY", "").strip():
        add("massive_key", "ok", "已配置备用来源 Massive 的钥匙（自检不消耗额度实测钥匙有效性）")
    else:
        add("massive_key", "warn", "没有配置备用来源 Massive 的钥匙",
            "去 massive.com 免费注册，把钥匙设成环境变量 MASSIVE_API_KEY（不要写进任何文件）")
    if env.get("FINNHUB_API_KEY", "").strip():
        add("finnhub_key", "ok", "已配置财报与分析师来源 Finnhub 的钥匙")
    else:
        add("finnhub_key", "warn", "没有配置财报与分析师来源 Finnhub 的钥匙",
            "去 finnhub.io 免费注册，把钥匙设成环境变量 FINNHUB_API_KEY（不要写进任何文件；不配也能扫描，但财报和分析师会写未配置）")

    tickers: List[str] = []
    try:
        uni = load_universe(home)
        tickers = [m["ticker"] for m in uni["members"]]
        updated_txt = uni.get("updated") if isinstance(uni.get("updated"), str) and uni.get("updated") else "未知"
        add("universe", "ok", "标普名单 {} 只，更新于 {}".format(len(tickers), updated_txt))
    except UniverseError as exc:
        if exc.reason == "no_universe":
            add("universe", "warn", "还没有标普名单", "运行 update")
        elif exc.reason == "universe_unreadable":
            add("universe", "warn", "无法读取标普名单（权限不足或 I/O 错误）", "检查状态目录与 universe.json 的读取权限")
        else:
            add("universe", "warn", "标普名单文件损坏或格式不对", "运行 update --universe 重新拉取名单")

    latest: Optional[str] = None
    prices_dir = home / "prices"
    try:
        has_prices_dir = prices_dir.is_dir()
        files = [p for p in prices_dir.iterdir() if p.suffix == ".json"] if has_prices_dir else []
        prices_readable = True
    except OSError:
        files = []
        prices_readable = False

    if not prices_readable:
        add("prices", "warn", "无法读取行情目录（权限不足或 I/O 错误）", "检查 prices 目录的读取与进入权限")
    elif files and tickers:
        valid_dates = []
        for t in tickers:
            d = _bar_latest_date(load_prices(home, t))
            if d:
                valid_dates.append(d)
        covered = len(valid_dates)
        latest = max(valid_dates) if valid_dates else None
        if not latest:
            add("prices", "warn", "行情目录有 {} 个文件，但没有有效的标普成分股行情数据".format(len(files)),
                "运行 update 重新拉取行情")
        else:
            stale_days = (today - date.fromisoformat(latest)).days
            if stale_days < -1:
                add("prices", "warn",
                    "行情最新日期 {} 晚于当前日期 {}（可能数据异常或系统时钟不对）".format(latest, today.isoformat()),
                    "检查系统时间，或运行 update 重新拉取行情")
            elif covered * 2 <= len(tickers):
                add("prices", "warn",
                    "行情目录仅有 {}/{} 只标普成分股有效数据（最新到 {}），覆盖不足".format(covered, len(tickers), latest),
                    "运行 update 补齐行情")
            elif stale_days > 7:
                add("prices", "warn",
                    "已有 {} 个行情文件（覆盖名单 {}/{} 只），但数据停在 {}（已落后 {} 天）".format(
                        len(files), covered, len(tickers), latest, stale_days),
                    "运行 update 更新到最新收盘日")
            else:
                add("prices", "ok", "已有 {} 个行情文件，数据最新到 {}".format(len(files), latest))
    elif files and not tickers:
        add("prices", "warn", "已有 {} 个行情文件，但缺少有效标普名单，无法核对覆盖率".format(len(files)),
            "运行 update 或 update --universe 补齐名单")
    else:
        add("prices", "warn", "还没有行情数据", "运行 update（第一次大约需要几分钟到 10 分钟）")

    fatal = any(i["status"] == "fail" for i in items if i["item"] in ("python", "home"))
    can_fetch = any(i["status"] == "ok" for i in items if i["item"] in ("yahoo", "massive_key"))
    ready = not fatal and can_fetch
    bad = [i["detail_zh"] for i in items if i["status"] != "ok"]
    summary = "可以使用。" if ready and not bad else ("可以使用，但有提醒：" if ready else "暂时不能使用：")
    return {"ready": ready, "data_date": latest, "items": items, "summary_zh": summary + "；".join(bad)}
