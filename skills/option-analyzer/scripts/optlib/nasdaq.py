"""Nasdaq 官方公开行情与期权链抓取和健壮解析（纯标准库，无密钥）。

原则：
1. 严格区分 primaryData（实时/盘前/盘后/夜盘）与 secondaryData（正规收盘价），绝不混用。
2. 仅在数据为空或 HTTP 400/404 时由 stocks 自动回退 etf；网络超时不盲目翻倍等待。
3. 严格区分双边有效盘口（two_sided）、单边缺价（one_sided）与买卖倒挂（crossed），绝不用 0 Bid 算出虚高中价。
4. 严格处理 Nasdaq Greeks 同行权价双行怪癖，数据符号与非零性权重高于 URL，且强制符号域校验。
5. 期权链与 Greeks 支持 totalrecords 自动翻页（设安全页数上限），避免高活跃标的截断。
"""

import datetime
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from . import bs

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
DEFAULT_TIMEOUT = 15
PAGE_LIMIT = 300
MAX_PAGES = 5

_NUM_CLEAN_RE = re.compile(r"[,$\s]")
_LAST_TRADE_PRICE_RE = re.compile(r"\$([0-9][0-9,]*(?:\.[0-9]+)?)")
_LAST_TRADE_DATE_RE = re.compile(r"AS OF\s+([A-Z]{3}\s+\d{1,2},\s+\d{4})", re.I)
_CONTRACT_CODE_RE = re.compile(r"(\d{6})([cp])(\d{8})(?:$|[/?#])", re.I)


class DataFetchError(RuntimeError):
    """远端数据获取或解析失败。"""

    def __init__(self, message: str, retryable_asset_class: bool = False):
        super().__init__(message)
        self.retryable_asset_class = retryable_asset_class


def parse_number(raw: Any) -> Optional[float]:
    """解析普通数字/货币字符串，严格拒绝 bool、NaN、Inf、百分号串与双重负号错判。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    s = str(raw).strip()
    if not s or s in ("--", "N/A", "null", "None", "-") or "%" in s:
        return None

    neg = False
    if s.startswith("(") and s.endswith(")"):
        neg = True
        s = s[1:-1].strip()
    cleaned = _NUM_CLEAN_RE.sub("", s)
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    elif cleaned.startswith("-"):
        neg = True
        cleaned = cleaned[1:]
    if not cleaned or cleaned[0] in "+-":
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    return -val if neg and val != 0.0 else val


def parse_percent_string(raw: Any) -> Optional[float]:
    """解析可能带 '%' 的百分比字符串（如 '45.2%' -> 0.452，或小数 0.452 -> 0.452）。"""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    s = str(raw).strip()
    if not s or s in ("--", "N/A", "null", "None", "-"):
        return None
    if s.endswith("%"):
        base = parse_number(s[:-1])
        return (base / 100.0) if base is not None else None
    return parse_number(s)


def parse_int(raw: Any) -> Optional[int]:
    val = parse_number(raw)
    if val is None:
        return None
    return int(round(val))


def parse_expiry_group_date(group_str: Optional[str]) -> Optional[str]:
    if not group_str:
        return None
    s = str(group_str).strip()
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_last_trade_banner(text: Optional[str]) -> Tuple[Optional[float], Optional[str]]:
    """解析 option-chain 返回的 lastTrade 横幅，如 'LAST TRADE: $340.75 (AS OF DEC 8, 2026)'。"""
    if not text:
        return None, None
    price = None
    m_p = _LAST_TRADE_PRICE_RE.search(text)
    if m_p:
        price = parse_number(m_p.group(1))
    as_of = None
    m_d = _LAST_TRADE_DATE_RE.search(text)
    if m_d:
        try:
            dt = datetime.datetime.strptime(m_d.group(1).title(), "%b %d, %Y")
            as_of = dt.strftime("%Y-%m-%d")
        except ValueError:
            as_of = m_d.group(1)
    return price, as_of


def _http_get_json(url: str, timeout: int = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        retryable = exc.code in (400, 404)
        raise DataFetchError(
            "Nasdaq 接口返回 HTTP {}: {}".format(exc.code, url),
            retryable_asset_class=retryable,
        ) from exc
    except Exception as exc:
        raise DataFetchError(
            "请求 Nasdaq 接口失败: {} ({})".format(exc, url),
            retryable_asset_class=False,
        ) from exc

    try:
        obj = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise DataFetchError("Nasdaq 返回内容不是合法 JSON: {}".format(url)) from exc
    if not isinstance(obj, dict):
        raise DataFetchError("Nasdaq 返回顶层不是 JSON 对象: {}".format(url))
    return obj


def _try_asset_classes(asset_class: Optional[str]) -> List[str]:
    if asset_class:
        return [asset_class.strip().lower()]
    return ["stocks", "etf"]


def _parse_quote_block(block: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not isinstance(block, dict):
        return None
    price = parse_number(block.get("lastSalePrice"))
    if price is None or price <= 0:
        return None
    return {
        "price": price,
        "net_change": parse_number(block.get("netChange")),
        "pct_change": block.get("percentageChange") or None,
        "timestamp": block.get("lastTradeTimestamp") or None,
        "is_real_time": bool(block.get("isRealTime")),
        "bid": parse_number(block.get("bidPrice")),
        "ask": parse_number(block.get("askPrice")),
        "volume": parse_number(block.get("volume")),
    }


def parse_stock_info_payload(
    payload: Dict[str, Any], ticker: str, asset_class: str
) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    primary = _parse_quote_block(data.get("primaryData"))
    secondary = _parse_quote_block(data.get("secondaryData"))
    if primary is None and secondary is None:
        return None
    market_status = str(data.get("marketStatus") or "Unknown")
    regular_close = None
    regular_close_ts = None
    if secondary is not None:
        regular_close = secondary["price"]
        regular_close_ts = secondary["timestamp"]
    elif primary is not None and "closed" in market_status.lower():
        regular_close = primary["price"]
        regular_close_ts = primary["timestamp"]

    return {
        "ticker": ticker.upper(),
        "asset_class": asset_class,
        "company_name": data.get("companyName"),
        "market_status": market_status,
        "primary": primary,
        "secondary": secondary,
        "regular_close": regular_close,
        "regular_close_timestamp": regular_close_ts,
    }


def fetch_stock_info(
    ticker: str, asset_class: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT
) -> Dict[str, Any]:
    sym = ticker.strip().upper()
    last_err = None
    for ac in _try_asset_classes(asset_class):
        url = "https://api.nasdaq.com/api/quote/{}/info?assetclass={}".format(
            urllib.parse.quote(sym), urllib.parse.quote(ac)
        )
        try:
            payload = _http_get_json(url, timeout=timeout)
            parsed = parse_stock_info_payload(payload, sym, ac)
            if parsed is not None:
                return parsed
        except DataFetchError as exc:
            last_err = exc
            if not exc.retryable_asset_class:
                raise
    if last_err is not None:
        raise last_err
    raise DataFetchError("在 Nasdaq 未查到 {} 的正股行情信息".format(sym))


def classify_quote(bid: Optional[float], ask: Optional[float]) -> Tuple[str, Optional[float], Optional[float]]:
    """严格分类双边/单边/倒挂盘口，仅双边正常挂单才计算 mid 与 spread_pct。"""
    if bid is not None and ask is not None:
        if bid > 0 and ask > 0:
            if ask >= bid:
                mid = round((bid + ask) / 2.0, 4)
                spread_pct = round((ask - bid) / mid, 4) if mid > 0 else None
                return "two_sided", mid, spread_pct
            return "crossed", None, None
        if (bid == 0 and ask > 0) or (bid > 0 and ask == 0):
            return "one_sided", None, None
        return "empty", None, None
    if (bid is not None and bid > 0) or (ask is not None and ask > 0):
        return "one_sided", None, None
    return "empty", None, None


def parse_option_chain_payload(
    payload: Dict[str, Any], ticker: str, asset_class: str
) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    table = data.get("table")
    if not isinstance(table, dict):
        return None
    rows = table.get("rows")
    if not isinstance(rows, list):
        return None

    chain_spot, chain_as_of = parse_last_trade_banner(data.get("lastTrade"))
    total_records = (
        parse_int(data.get("totalRecord"))
        or parse_int(data.get("totalrecords"))
        or parse_int(data.get("totalRecords"))
        or parse_int(table.get("totalRecords"))
    )

    expiry_ranges = []
    fl = data.get("filterlist")
    if isinstance(fl, dict):
        fromdate_block = fl.get("fromdate")
        if isinstance(fromdate_block, dict):
            for item in fromdate_block.get("filter") or []:
                if isinstance(item, dict):
                    val = item.get("value")
                    if val and val != "all":
                        expiry_ranges.append({"label": item.get("label"), "range": val})

    contracts = []
    current_group = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        if row.get("expirygroup"):
            current_group = row.get("expirygroup")
        strike = parse_number(row.get("strike"))
        if strike is None or strike <= 0:
            continue
        drill = str(row.get("drillDownURL") or "")
        expiry_iso = None
        m_code = _CONTRACT_CODE_RE.search(drill)
        if m_code:
            yymmdd = m_code.group(1)
            expiry_iso = "20{}-{}-{}".format(yymmdd[0:2], yymmdd[2:4], yymmdd[4:6])
        if expiry_iso is None:
            expiry_iso = parse_expiry_group_date(current_group)

        for side, prefix in (("call", "c_"), ("put", "p_")):
            bid = parse_number(row.get(prefix + "Bid"))
            ask = parse_number(row.get(prefix + "Ask"))
            last = parse_number(row.get(prefix + "Last"))
            quote_status, mid, spread_pct = classify_quote(bid, ask)
            contracts.append(
                {
                    "ticker": ticker.upper(),
                    "option_type": side,
                    "expiry": expiry_iso,
                    "expiry_label": row.get("expiryDate") or current_group,
                    "strike": strike,
                    "bid": bid,
                    "ask": ask,
                    "mid": mid,
                    "last": last,
                    "quote_status": quote_status,
                    "change": parse_number(row.get(prefix + "Change")),
                    "volume": parse_int(row.get(prefix + "Volume")),
                    "open_interest": parse_int(row.get(prefix + "Openinterest")),
                    "spread_pct": spread_pct,
                }
            )

    return {
        "ticker": ticker.upper(),
        "asset_class": asset_class,
        "chain_spot": chain_spot,
        "chain_as_of": chain_as_of,
        "total_records": total_records,
        "last_trade_banner": data.get("lastTrade"),
        "expiry_ranges": expiry_ranges,
        "contracts": contracts,
    }


def fetch_option_chain(
    ticker: str,
    expiry: Optional[str] = None,
    asset_class: Optional[str] = None,
    money: str = "all",
    limit: int = PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    sym = ticker.strip().upper()
    last_err = None
    for ac in _try_asset_classes(asset_class):
        merged = None
        seen_keys = set()
        try:
            for page in range(max(1, max_pages)):
                params = {
                    "assetclass": ac,
                    "limit": str(limit),
                    "offset": str(page * limit),
                    "money": money,
                }
                if expiry:
                    params["fromdate"] = expiry
                    params["todate"] = expiry
                url = "https://api.nasdaq.com/api/quote/{}/option-chain?{}".format(
                    urllib.parse.quote(sym), urllib.parse.urlencode(params)
                )
                payload = _http_get_json(url, timeout=timeout)
                parsed = parse_option_chain_payload(payload, sym, ac)
                if parsed is None:
                    break
                if merged is None:
                    merged = parsed
                    for c in merged["contracts"]:
                        seen_keys.add((c["expiry"], c["strike"], c["option_type"]))
                else:
                    added = 0
                    for c in parsed["contracts"]:
                        key = (c["expiry"], c["strike"], c["option_type"])
                        if key not in seen_keys:
                            seen_keys.add(key)
                            merged["contracts"].append(c)
                            added += 1
                    if added == 0:
                        break
                total = parsed.get("total_records")
                raw_rows = len(((payload.get("data") or {}).get("table") or {}).get("rows") or [])
                if total is None or (page + 1) * limit >= total or raw_rows < limit:
                    break
            if merged is not None and (merged["contracts"] or merged["expiry_ranges"]):
                return merged
        except DataFetchError as exc:
            last_err = exc
            if not exc.retryable_asset_class:
                raise
    if last_err is not None:
        raise last_err
    raise DataFetchError("在 Nasdaq 未查到 {} 的期权链数据（到期日: {}）".format(sym, expiry or "默认"))


def _extract_greeks_side(row: Dict[str, Any], prefix: str) -> Dict[str, Optional[float]]:
    iv_raw = parse_percent_string(row.get(prefix + "IV"))
    if iv_raw is not None and iv_raw <= 0:
        iv_raw = None
    return {
        "delta": parse_number(row.get(prefix + "Delta")),
        "gamma": parse_number(row.get(prefix + "Gamma")),
        "theta_per_day": parse_number(row.get(prefix + "Theta")),
        "vega_per_1pct": parse_number(row.get(prefix + "Vega")),
        "rho_per_1pct": parse_number(row.get(prefix + "Rho")),
        "reported_iv": iv_raw,
    }


def _is_valid_greeks_for_side(g: Dict[str, Optional[float]], opt: str) -> bool:
    d = g.get("delta")
    if d is None:
        return False
    if opt == "call":
        if not (0.0 <= d <= 1.0):
            return False
    else:
        if not (-1.0 <= d <= 0.0):
            return False
    # 全零行视为无数据
    has_signal = (
        abs(d) > 0.0
        or (g.get("gamma") is not None and g["gamma"] > 0.0)
        or (g.get("vega_per_1pct") is not None and g["vega_per_1pct"] > 0.0)
    )
    return has_signal


def parse_option_greeks_payload(
    payload: Dict[str, Any], strike: float, option_type: str
) -> Optional[Dict[str, Optional[float]]]:
    """从 Nasdaq Greeks 表中精确提取指定行权价与方向的希腊字母。

    防坑原则：
    1. 入口严格归一化 option_type；
    2. 数据合法性（符号域正确且非零 Delta、正 Gamma/Vega）权重远大于 URL 后缀；
    3. 严禁串台：Call 绝不返回负 Delta，Put 绝不返回正 Delta，全零行直接剔除并返回 None。
    """
    if not isinstance(payload, dict):
        return None
    opt = bs.normalize_option_type(option_type)
    data = payload.get("data")
    if not isinstance(data, dict):
        return None
    table = data.get("table")
    if not isinstance(table, dict):
        return None
    rows = table.get("rows")
    if not isinstance(rows, list):
        return None

    matched = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        row_strike = parse_number(row.get("strike"))
        if row_strike is not None and abs(row_strike - strike) < 1e-4:
            matched.append(row)
    if not matched:
        return None

    prefix = "c" if opt == "call" else "p"
    candidates = []
    for r in matched:
        url = str(r.get("url") or "")
        m = _CONTRACT_CODE_RE.search(url)
        url_side = m.group(2).lower() if m else None

        g = _extract_greeks_side(r, prefix)
        if _is_valid_greeks_for_side(g, opt):
            score = 0
            if g["delta"] is not None and abs(g["delta"]) > 0.0:
                score += 20
            if g["gamma"] is not None and g["gamma"] > 0.0:
                score += 5
            if g["vega_per_1pct"] is not None and g["vega_per_1pct"] > 0.0:
                score += 5
            if g["theta_per_day"] is not None and g["theta_per_day"] != 0.0:
                score += 2
            # URL 仅作小幅 tie-breaker，不压倒有效数据
            if url_side == "c":
                score += 1
            candidates.append((score, g))

        # 兼容 Nasdaq 奇异 Put 行：url 明确指向 put，但把 Put 的负值填在了 c* 列
        if opt == "put" and url_side == "p":
            alt = _extract_greeks_side(r, "c")
            if _is_valid_greeks_for_side(alt, "put"):
                score = 15  # 略低于规范 p* 列（20+），高于无数据
                if alt["gamma"] is not None and alt["gamma"] > 0.0:
                    score += 4
                if alt["vega_per_1pct"] is not None and alt["vega_per_1pct"] > 0.0:
                    score += 4
                candidates.append((score, alt))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def fetch_option_greeks(
    ticker: str,
    expiry: str,
    strike: float,
    option_type: str,
    asset_class: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> Optional[Dict[str, Optional[float]]]:
    sym = ticker.strip().upper()
    opt = bs.normalize_option_type(option_type)
    for ac in _try_asset_classes(asset_class):
        try:
            for page in range(MAX_PAGES):
                params = urllib.parse.urlencode(
                    {"assetclass": ac, "date": expiry, "limit": str(PAGE_LIMIT), "offset": str(page * PAGE_LIMIT)}
                )
                url = "https://api.nasdaq.com/api/quote/{}/option-chain/greeks?{}".format(
                    urllib.parse.quote(sym), params
                )
                payload = _http_get_json(url, timeout=timeout)
                parsed = parse_option_greeks_payload(payload, strike, opt)
                if parsed is not None:
                    return parsed
                data = payload.get("data") if isinstance(payload, dict) else None
                table = data.get("table") if isinstance(data, dict) else None
                rows = table.get("rows") if isinstance(table, dict) else None
                total = parse_int(data.get("totalRecord") if isinstance(data, dict) else None) or parse_int(
                    data.get("totalrecords") if isinstance(data, dict) else None
                )
                if not isinstance(rows, list) or len(rows) < PAGE_LIMIT:
                    break
                if total is not None and (page + 1) * PAGE_LIMIT >= total:
                    break
        except DataFetchError as exc:
            if not exc.retryable_asset_class:
                return None
            continue
    return None
