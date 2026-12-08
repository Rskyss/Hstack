"""读取、校验、讲解 rules.json —— 所有阈值的唯一来源。"""

import json
import math
from pathlib import Path
from typing import Any, Dict, Optional

from .engine import PATTERN_LOOKBACK

RULES_PATH = Path(__file__).resolve().parent.parent.parent / "rules.json"

REQUIRED_SECTIONS = (
    "universe", "min_history_days", "quality", "patterns", "trend", "relative",
    "market_selloff", "triage", "split_suspect", "scan", "vix", "benchmark", "sector_etfs",
    "analyst", "earnings", "enrich", "single_check", "drop_types", "verdict_decisions",
    "exclusion_criteria", "track", "backtest", "data", "red_lines_zh", "disclaimer_zh",
)
REQUIRED_PATTERNS = ("sharp_drop", "v2")
ALL_PATTERN_KEYS = ("sharp_drop", "v2", "sharp_drop+v2")


class RulesError(ValueError):
    """规则文件缺项或取值不合理。"""


def load_rules(path: Optional[Path] = None) -> Dict[str, Any]:
    target = Path(path) if path else RULES_PATH
    try:
        with target.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise RulesError("读不了规则文件 {}：{}".format(target, exc))
    validate_rules(data)
    return data


def validate_rules(data: Dict[str, Any]) -> None:
    missing = [k for k in REQUIRED_SECTIONS if k not in data]
    if missing:
        raise RulesError("规则文件缺少：{}".format("、".join(missing)))
    for name in REQUIRED_PATTERNS:
        if name not in data["patterns"]:
            raise RulesError("规则文件缺少形态：{}".format(name))
    rel = data["relative"]
    if not 0 < rel["own_max_share"] < rel["dragged_min_share"] <= 1:
        raise RulesError("相对跌幅分档必须满足 0 < 自己跌上限 < 被拖累下限 <= 1")
    v2 = data["patterns"]["v2"]
    if not v2["rsi_min"] < v2["rsi_max"]:
        raise RulesError("v2 型的 RSI 下限必须小于上限")
    if len(data["sector_etfs"]) != 11:
        raise RulesError("行业对照表应正好有 11 个行业")
    tk = data["track"]
    if not isinstance(tk.get("horizons_days"), list) or not tk["horizons_days"] or any(
            isinstance(h, bool) or not isinstance(h, int) or h < 1 for h in tk["horizons_days"]):
        raise RulesError("战绩持有天数列表必须是正整数列表")
    if len(set(tk["horizons_days"])) != len(tk["horizons_days"]):
        raise RulesError("战绩持有天数列表不能有重复项")
    if tk["primary_horizon_days"] not in tk["horizons_days"]:
        raise RulesError("战绩的主要持有天数必须在持有天数列表里")
    dd = tk.get("dedupe_days")
    if isinstance(dd, bool) or not isinstance(dd, int) or dd < 0:
        raise RulesError("战绩去重交易日数必须是不小于 0 的整数")
    if not data["vix"]["tense_at_or_above"] < data["vix"]["panic_at_or_above"]:
        raise RulesError("恐慌指数分档必须满足 紧张线 < 恐慌线")
    bt = data["backtest"]
    if not 0 < bt["regime_correction_pct"] < bt["regime_bear_pct"]:
        raise RulesError("大盘处境分档必须满足 0 < 回调线 < 熊市线")
    tri = data["triage"]
    if not isinstance(tri.get("max_deep_checks"), int) or isinstance(tri.get("max_deep_checks"), bool) or tri["max_deep_checks"] < 0:
        raise RulesError("细查上限必须是不小于 0 的整数")
    ew = tri.get("earnings_window_days")
    if not isinstance(ew, int) or isinstance(ew, bool) or ew < 0:
        raise RulesError("财报关注窗口天数必须是不小于 0 的整数")
    prio = tri.get("priority")
    if not isinstance(prio, list) or not prio or not all(isinstance(x, str) and x for x in prio):
        raise RulesError("细查相对跌幅优先级必须是非空字符串列表")
    tiers = tri.get("tiers")
    if not isinstance(tiers, dict) or not {"focus", "reference"}.issubset(tiers.keys()):
        raise RulesError("推送分档必须包含 focus（重点档）和 reference（参考档）")
    seen_keys = []
    for tname, cfg in tiers.items():
        if not isinstance(cfg, dict) or not cfg.get("name_zh") or not isinstance(cfg.get("pattern_order"), list) or not isinstance(cfg.get("deep_check"), bool):
            raise RulesError("推送分档 {} 配置不完整".format(tname))
        seen_keys.extend(cfg["pattern_order"])
    if len(seen_keys) != len(set(seen_keys)) or set(seen_keys) != set(ALL_PATTERN_KEYS):
        raise RulesError("推送分档必须恰好且不重复地覆盖全部形态组合（sharp_drop、v2、sharp_drop+v2）")
    sp = data["split_suspect"]
    tol = sp.get("tolerance_pct")
    if not isinstance(tol, (int, float)) or isinstance(tol, bool) or not math.isfinite(tol) or tol <= 0:
        raise RulesError("疑似拆股容差必须是大于 0 的有限数字")
    ratios = sp.get("ratios")
    if not isinstance(ratios, list) or not ratios or any(
            not isinstance(x, dict) or not x.get("label_zh")
            or not isinstance(x.get("drop_pct"), (int, float)) or isinstance(x.get("drop_pct"), bool)
            or not math.isfinite(x["drop_pct"]) or not 0 < x["drop_pct"] < 100 for x in ratios):
        raise RulesError("疑似拆股比例表格式不对")
    scn = data["scan"]
    if not isinstance(scn.get("max_catchup_days"), int) or isinstance(scn.get("max_catchup_days"), bool) or scn["max_catchup_days"] < 1:
        raise RulesError("扫描补扫天数上限必须是不小于 1 的整数")
    enr = data["enrich"]
    if not isinstance(enr, dict):
        raise RulesError("enrich 配置必须是对象")
    gap = enr.get("finnhub_min_interval_seconds")
    if not isinstance(gap, (int, float)) or isinstance(gap, bool) or not math.isfinite(gap) or gap < 0:
        raise RulesError("Finnhub 请求间隔必须是不小于 0 的有限数字")
    la = enr.get("calendar_lookahead_days")
    if not isinstance(la, int) or isinstance(la, bool) or la < 0:
        raise RulesError("财报日历前瞻天数必须是不小于 0 的整数")
    sc = data["single_check"]
    if not isinstance(sc, dict):
        raise RulesError("single_check 配置必须是对象")
    if not isinstance(sc.get("allow_outside_universe"), bool):
        raise RulesError("single_check.allow_outside_universe 必须是布尔值")
    if not isinstance(sc.get("count_in_track"), bool):
        raise RulesError("single_check.count_in_track 必须是布尔值")
    if not isinstance(sc.get("outside_label_zh"), str) or not sc["outside_label_zh"].strip():
        raise RulesError("single_check.outside_label_zh 必须是非空字符串")
    dt = data["drop_types"]
    if not isinstance(dt, dict) or not dt or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            for k, v in dt.items()):
        raise RulesError("下跌类型配置（drop_types）不能为空且须为非空字符串映射")
    if len({k.strip().lower() for k in dt}) != len(dt) or len({v.strip() for v in dt.values()}) != len(dt):
        raise RulesError("下跌类型配置（drop_types）的键或中文名称不能重复")
    vd = data["verdict_decisions"]
    if not isinstance(vd, dict) or set(vd.keys()) != {"keep", "defer", "exclude"} or any(
            not isinstance(k, str) or not k.strip() or not isinstance(v, str) or not v.strip()
            for k, v in vd.items()):
        raise RulesError("排雷结论配置（verdict_decisions）必须恰好包含 keep、defer、exclude 且名称非空")
    if len({v.strip() for v in vd.values()}) != len(vd):
        raise RulesError("排雷结论配置（verdict_decisions）的中文名称不能重复")


def _num(x: float) -> str:
    """数字转成讲解用的字符串：去掉多余的 .0。"""
    text = "{:g}".format(abs(x))
    return text


def regime_label_zh(key: str, r: Dict[str, Any]) -> str:
    bt = r["backtest"]
    return {"normal": "正常（大盘离一年高点跌不到 {}%）".format(_num(bt["regime_correction_pct"])),
            "correction": "回调中（大盘离一年高点跌了 {}%–{}%）".format(
                _num(bt["regime_correction_pct"]), _num(bt["regime_bear_pct"])),
            "bear": "熊市中（大盘离一年高点跌了 {}% 以上）".format(_num(bt["regime_bear_pct"]))}.get(key, "大盘数据缺失")


def horizons_text(r: Dict[str, Any]) -> str:
    return "、".join(str(h) for h in r["track"]["horizons_days"])


def _pattern_key_zh(key: str, r: Dict[str, Any]) -> str:
    if key == "sharp_drop+v2":
        return "{}与{}同时命中".format(r["patterns"]["sharp_drop"]["name_zh"], r["patterns"]["v2"]["name_zh"])
    return r["patterns"].get(key, {}).get("name_zh", key)


def explain_rules(r: Dict[str, Any]) -> str:
    """把当前规则讲成中文。说明书和 README 只引用这段输出，不复述数字。"""
    q, sd, v2 = r["quality"], r["patterns"]["sharp_drop"], r["patterns"]["v2"]
    tr, rel, ms, tri, vix, tk, bt = (r["trend"], r["relative"], r["market_selloff"], r["triage"],
                                     r["vix"], r["track"], r["backtest"])
    sp = r["split_suspect"]
    sectors = "、".join("{}（{}）".format(v["name_zh"], v["etf"]) for v in r["sector_etfs"].values())
    sc = r["single_check"]
    deep_tiers = [cfg for cfg in tri["tiers"].values() if cfg["deep_check"]]
    other_tiers = [cfg for cfg in tri["tiers"].values() if not cfg["deep_check"]]
    tier_desc_parts = []
    for cfg in deep_tiers:
        pats = "、".join(_pattern_key_zh(k, r) for k in cfg["pattern_order"])
        tier_desc_parts.append("{}（{}）排在前面、逐只排雷细查".format(cfg["name_zh"], pats))
    for cfg in other_tiers:
        pats = "、".join(_pattern_key_zh(k, r) for k in cfg["pattern_order"])
        tier_desc_parts.append("{}（{}）每只一行带过、不默认细查".format(cfg["name_zh"], pats))
    deep_tier_names = "、".join(cfg["name_zh"] for cfg in deep_tiers) or "细查档"
    deep_pattern_order = [k for cfg in deep_tiers for k in cfg["pattern_order"]]
    split_list = "、".join("{}（约跌 {:g}%）".format(x["label_zh"], x["drop_pct"]) for x in sp["ratios"])
    lines = [
        "股票猎手 · 当前规则（规则文件第 {} 版，{}）".format(r["version"], r["updated"]),
        "",
        "【范围】{} 当前成分股，名单来自{}，每月第一次运行时更新一次，名单变动写进记录。".format(
            r["universe"]["index_name"], r["universe"]["source"]),
        "【数据要求】至少有 {} 个交易日的历史，否则不评估。".format(r["min_history_days"]),
        "【质量门槛】收盘价不低于 {} 美元；最近 {} 个交易日平均每天成交额不低于 {} 万美元。".format(
            _num(q["min_close"]), q["avg_dollar_volume_days"], _num(q["min_avg_dollar_volume"] / 10000)),
        "",
        "【{}】1 天跌 {}% 或以上，或 3 天累计跌 {}% 或以上；同时当天成交量至少是之前 {} 天平均的 {} 倍。".format(
            sd["name_zh"], _num(sd["drop_1d_pct"]), _num(sd["drop_3d_pct"]),
            sd["volume_avg_days"], _num(sd["min_volume_ratio"])),
        "【{}】10 天累计跌超 {}%（正好 {}% 不算）；同时 {} 日 RSI 在 {} 到 {} 之间（含两端）。"
        "RSI 衡量最近涨跌的冷热，越低说明跌得越狠。".format(
            v2["name_zh"], _num(v2["drop_10d_pct"]), _num(v2["drop_10d_pct"]),
            v2["rsi_period"], _num(v2["rsi_min"]), _num(v2["rsi_max"])),
        "",
        "【{} / {}】看下跌开始前那天（急跌型看 {} 个交易日前，v2 型看 {} 个交易日前）：股价在过去 {} 天平均价之上算"
        "\"{}\"，否则算\"{}\"；历史不够 {} 天时写\"{}\"。另附下跌前离 {} 个交易日内最高点有多远。".format(
            tr["labels_zh"]["sudden"], tr["labels_zh"]["long_term"],
            PATTERN_LOOKBACK["sharp_drop"], PATTERN_LOOKBACK["v2"], tr["ma_days"],
            tr["labels_zh"]["sudden"], tr["labels_zh"]["long_term"], tr["ma_days"],
            tr["labels_zh"]["unknown"], tr["high_window_days"]),
        "【相对跌幅】在同一时间段里（急跌型看触发的那 1 天或 3 天，两者都触发时看 1 天；v2 型看 10 天），拿行业基金的跌幅和个股跌幅比：行业跌幅达到个股跌幅的 {}% 或以上算\"{}\"；"
        "不到 {}% 算\"{}\"；介于两者之间（含 {}%）算\"{}\"。缺行业数据时改用大盘（{}）对比。同时给出个股比行业、比大盘多跌了多少。".format(
            _num(rel["dragged_min_share"] * 100), rel["labels_zh"]["dragged"],
            _num(rel["own_max_share"] * 100), rel["labels_zh"]["own"],
            _num(rel["own_max_share"] * 100), rel["labels_zh"]["mixed"], r["benchmark"]["symbol"]),
        "【两种形态同时命中】相对跌幅看急跌型触发的那 1 天或 3 天；突然跌 / 长期走弱往前看 {} 个交易日（取较长的那个）。".format(
            PATTERN_LOOKBACK["v2"]),
        "【行业对照】{}。".format(sectors),
        "【恐慌指数】VIX 低于 {} 为\"{}\"，{} 到 {}（不含 {}）为\"{}\"，{} 或以上为\"{}\"。".format(
            _num(vix["tense_at_or_above"]), vix["labels_zh"]["calm"], _num(vix["tense_at_or_above"]),
            _num(vix["panic_at_or_above"]), _num(vix["panic_at_or_above"]), vix["labels_zh"]["tense"],
            _num(vix["panic_at_or_above"]), vix["labels_zh"]["panic"]),
        "【情绪④分析师】{}。".format(r["analyst"]["description_zh"]),
        "【财报数字】{}。".format(r["earnings"]["description_zh"]),
        "【普跌日】大盘（{}）当天跌 {}% 或以上，或候选达到 {} 只。".format(
            r["benchmark"]["symbol"], _num(ms["benchmark_drop_1d_pct"]), ms["min_candidates"]),
        "",
        "【推送分档】{}。".format("；".join(tier_desc_parts)),
        "【细查】每天最多逐只细查 {} 只，只在{}里挑：形态顺序 {}，同形态内按 {}；看最近 {} 天新闻，最近一次财报如在 {} 天内也要看。".format(
            tri["max_deep_checks"], deep_tier_names,
            " → ".join(_pattern_key_zh(k, r) for k in deep_pattern_order),
            " → ".join(rel["labels_zh"].get(k, k) for k in tri["priority"]),
            tri["news_days"], tri["earnings_window_days"]),
        "【拆股待核实】触发窗口内若有单日或隔夜跌幅接近常见拆股比例（{}，容差 ±{:g} 个百分点），会标\"待核实\"，提醒先确认是否刚发生拆股、数据尚未调整。".format(
            split_list, sp["tolerance_pct"]),
        "【下跌类型】{}。".format("、".join(r["drop_types"].values())),
        "【排雷结论】{}（\"{}\"用于不算干净也不算硬伤、要等某件事落地的情况，必须写明在等什么事、大约哪天）。".format(
            " / ".join(r["verdict_decisions"].values()), r["verdict_decisions"]["defer"]),
        "【排除条件】{}。".format("、".join(r["exclusion_criteria"])),
        "【单只体检】任意股票代码都能查当前每条规则的值、门槛和离触发还差多少；{}。".format(
            "标普 500 以外的股票也能查，会标明\"{}\"，{}".format(
                sc["outside_label_zh"], "不计入战绩" if not sc["count_in_track"] else "计入战绩")
            if sc["allow_outside_universe"] else "标普 500 以外的股票不能查"),
        "【战绩】所有形态命中的都记，不论{}（三组分开统计）；{}"
        "按下一个交易日（次日）开盘买入计算，买入当天算第 1 天，看第 {} 个交易日收盘，以 {} 天为主，和同期 {} 对比；"
        "每月初汇总按到期结算月份统计（上个月内刚满 {} 个交易日到期的一批，并标明实际发现日期范围）。".format(
            "、".join(r["verdict_decisions"].values()),
            "同一只股票命中后 {} 个交易日内不重复计入（只算第一次，每天推送照常显示）；".format(tk["dedupe_days"])
            if tk["dedupe_days"] > 0 else "同一只股票重复命中不做去重；",
            horizons_text(r), tk["primary_horizon_days"], r["benchmark"]["symbol"], tk["primary_horizon_days"]),
        "【历史验证】口径同战绩；同一只股票触发后 {} 个交易日内不重复计入；大盘处境按离 {} 个交易日内最高点跌了多少划分：{}、{}、{}。".format(
            bt["dedupe_days"], bt["regime_window_days"], regime_label_zh("normal", r),
            regime_label_zh("correction", r), regime_label_zh("bear", r)),
        "【红线】{}。".format("；".join(r["red_lines_zh"])),
        "",
        r["disclaimer_zh"],
    ]
    return "\n".join(lines)
