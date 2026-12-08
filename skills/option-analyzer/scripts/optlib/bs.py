"""Black-Scholes-Merton（含连续股息率）定价、希腊字母、IV 反推与目标价反解。

所有计算均采用纯 Python 标准库 math，无第三方依赖。
希腊字母口径对齐美股主流市场/Nasdaq 习惯：
- delta: 正股变动 1 美元对应的期权理论价变动
- gamma: 正股变动 1 美元对应的 delta 变动
- theta_per_day: 每经过 1 个自然日（1/365 年）的时间价值衰减
- vega_per_1pct: 隐含波动率每上升 1 个百分点（+0.01）对应的期权价变动
- rho_per_1pct: 无风险利率每上升 1 个百分点（+0.01）对应的期权价变动
"""

import math
from typing import Dict, Optional, Tuple

SQRT_2 = math.sqrt(2.0)
SQRT_2PI = math.sqrt(2.0 * math.pi)


def _ensure_finite(name: str, value: float) -> None:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("{} 必须是有限实数，收到: {!r}".format(name, value))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT_2))


def normalize_option_type(option_type: str) -> str:
    t = (option_type or "").strip().lower()
    if t in ("c", "call", "calls"):
        return "call"
    if t in ("p", "put", "puts"):
        return "put"
    raise ValueError("期权类型只支持 call 或 put，收到: {!r}".format(option_type))


def intrinsic_value(option_type: str, spot: float, strike: float) -> float:
    opt = normalize_option_type(option_type)
    if opt == "call":
        return max(0.0, spot - strike)
    return max(0.0, strike - spot)


def bsm_price(
    option_type: str,
    spot: float,
    strike: float,
    years: float,
    rate: float,
    sigma: float,
    div_yield: float = 0.0,
) -> float:
    """计算欧式 BSM 期权理论价。"""
    opt = normalize_option_type(option_type)
    for nm, val in (("spot", spot), ("strike", strike), ("years", years), ("rate", rate), ("sigma", sigma), ("div_yield", div_yield)):
        _ensure_finite(nm, val)
    if spot <= 0 or strike <= 0:
        raise ValueError("正股价与行权价必须大于 0")
    if years < 0:
        raise ValueError("剩余到期时间不能为负数")
    if sigma < 0:
        raise ValueError("波动率不能为负数")
    if years == 0:
        return intrinsic_value(opt, spot, strike)
    if sigma == 0:
        disc_s = spot * math.exp(-div_yield * years)
        disc_k = strike * math.exp(-rate * years)
        return max(0.0, disc_s - disc_k) if opt == "call" else max(0.0, disc_k - disc_s)

    sqrt_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate - div_yield + 0.5 * sigma * sigma) * years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    disc_q = math.exp(-div_yield * years)
    disc_r = math.exp(-rate * years)
    if opt == "call":
        return max(0.0, spot * disc_q * norm_cdf(d1) - strike * disc_r * norm_cdf(d2))
    return max(0.0, strike * disc_r * norm_cdf(-d2) - spot * disc_q * norm_cdf(-d1))


def bsm_greeks(
    option_type: str,
    spot: float,
    strike: float,
    years: float,
    rate: float,
    sigma: float,
    div_yield: float = 0.0,
) -> Dict[str, float]:
    """计算期权理论价与全套希腊字母（按市场常用日/百分点量纲）。"""
    opt = normalize_option_type(option_type)
    price = bsm_price(opt, spot, strike, years, rate, sigma, div_yield)
    if years == 0 or sigma == 0:
        disc_q = math.exp(-div_yield * years)
        disc_s = spot * disc_q
        disc_k = strike * math.exp(-rate * years)
        if opt == "call":
            delta = disc_q if disc_s > disc_k else (0.5 * disc_q if disc_s == disc_k else 0.0)
        else:
            delta = -disc_q if disc_s < disc_k else (-0.5 * disc_q if disc_s == disc_k else 0.0)
        return {
            "price": price,
            "delta": delta,
            "gamma": 0.0,
            "theta_per_day": 0.0,
            "vega_per_1pct": 0.0,
            "rho_per_1pct": 0.0,
        }

    sqrt_t = math.sqrt(years)
    d1 = (math.log(spot / strike) + (rate - div_yield + 0.5 * sigma * sigma) * years) / (sigma * sqrt_t)
    d2 = d1 - sigma * sqrt_t
    pdf_d1 = norm_pdf(d1)
    disc_q = math.exp(-div_yield * years)
    disc_r = math.exp(-rate * years)

    gamma = (disc_q * pdf_d1) / (spot * sigma * sqrt_t)
    vega_annual = spot * disc_q * pdf_d1 * sqrt_t
    first_theta = -(spot * disc_q * pdf_d1 * sigma) / (2.0 * sqrt_t)

    if opt == "call":
        delta = disc_q * norm_cdf(d1)
        theta_annual = (
            first_theta
            - rate * strike * disc_r * norm_cdf(d2)
            + div_yield * spot * disc_q * norm_cdf(d1)
        )
        rho_annual = strike * years * disc_r * norm_cdf(d2)
    else:
        delta = -disc_q * norm_cdf(-d1)
        theta_annual = (
            first_theta
            + rate * strike * disc_r * norm_cdf(-d2)
            - div_yield * spot * disc_q * norm_cdf(-d1)
        )
        rho_annual = -strike * years * disc_r * norm_cdf(-d2)

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta_per_day": theta_annual / 365.0,
        "vega_per_1pct": vega_annual / 100.0,
        "rho_per_1pct": rho_annual / 100.0,
    }


def implied_volatility(
    option_type: str,
    market_price: float,
    spot: float,
    strike: float,
    years: float,
    rate: float,
    div_yield: float = 0.0,
    tol: Optional[float] = None,
    max_iter: int = 100,
) -> Tuple[Optional[float], Optional[str]]:
    """根据市场权利金反推精确隐含波动率（混合容差 + 无套利边界校验 + 区间保护牛顿法）。

    返回 (iv, error_reason)。成功时 error_reason 为 None。
    """
    opt = normalize_option_type(option_type)
    for nm, val in (("market_price", market_price), ("spot", spot), ("strike", strike), ("years", years), ("rate", rate), ("div_yield", div_yield)):
        _ensure_finite(nm, val)
    if market_price <= 0 or spot <= 0 or strike <= 0:
        return None, "期权价格、正股价或行权价非正数，无法反推波动率"
    if years <= 0:
        return None, "合约已到期或剩余时间为 0，无法反推波动率"

    # 静态内在价值仅用于参考，无套利严格下界遵循折现后的欧式下界
    disc_s = spot * math.exp(-div_yield * years)
    disc_k = strike * math.exp(-rate * years)
    lower = max(0.0, disc_s - disc_k) if opt == "call" else max(0.0, disc_k - disc_s)
    upper = disc_s if opt == "call" else disc_k

    if market_price <= lower + 1e-12:
        return None, "权利金低于或等于欧式理论下界（常见于深度实值或过期/失真报价），无法反推有效 IV"
    if market_price >= upper - 1e-12:
        return None, "权利金达到或超过理论上限，报价异常，无法反推有效 IV"

    eff_tol = tol if tol is not None else max(1e-10, 1e-7 * market_price)
    low = 1e-6
    high = 5.0
    f_low = bsm_price(opt, spot, strike, years, rate, low, div_yield) - market_price
    f_high = bsm_price(opt, spot, strike, years, rate, high, div_yield) - market_price
    if f_low > 0:
        return None, "所需隐含波动率低于 0.0001%，疑似异常报价"
    if f_high < 0:
        return None, "所需隐含波动率超过 500%，疑似异常报价"

    sigma = 0.35
    if not (low < sigma < high):
        sigma = 0.5 * (low + high)

    for _ in range(max_iter):
        g = bsm_greeks(opt, spot, strike, years, rate, sigma, div_yield)
        diff = g["price"] - market_price
        if abs(diff) <= eff_tol:
            return sigma, None
        if diff > 0:
            high = sigma
        else:
            low = sigma

        vega_annual = g["vega_per_1pct"] * 100.0
        if vega_annual > 1e-10:
            cand = sigma - diff / vega_annual
            if low < cand < high:
                sigma = cand
                continue
        sigma = 0.5 * (low + high)
        if high - low < 1e-9:
            return sigma, None

    return 0.5 * (low + high), None


def solve_spot_for_price(
    option_type: str,
    target_price: float,
    strike: float,
    years: float,
    rate: float,
    sigma: float,
    div_yield: float = 0.0,
    ref_spot: Optional[float] = None,
    tol: float = 1e-5,
) -> Optional[float]:
    """已知目标权利金、剩余时间与假设波动率，反解所需的正股价格。"""
    opt = normalize_option_type(option_type)
    for nm, val in (("target_price", target_price), ("strike", strike), ("years", years), ("rate", rate), ("sigma", sigma), ("div_yield", div_yield)):
        _ensure_finite(nm, val)
    if target_price <= 0 or strike <= 0 or years < 0 or sigma <= 0:
        return None

    if years == 0:
        if opt == "call":
            return strike + target_price
        spot_at_exp = strike - target_price
        return spot_at_exp if spot_at_exp > 0 else None

    if opt == "put":
        max_put = strike * math.exp(-rate * years)
        if target_price >= max_put - 1e-9:
            return None
        low = 1e-8
        est_upper = strike * math.exp(min(25.0, 6.0 * sigma * math.sqrt(years) + abs(rate - div_yield) * years))
        high = max(strike * 4.0, (ref_spot or strike) * 3.0, est_upper)
        limit_high = max(strike, ref_spot or strike) * 1e12
        while bsm_price("put", high, strike, years, rate, sigma, div_yield) > target_price:
            high *= 2.0
            if high > limit_high:
                return None
        for _ in range(120):
            mid = 0.5 * (low + high)
            p = bsm_price("put", mid, strike, years, rate, sigma, div_yield)
            if abs(p - target_price) <= tol or (high - low) < 1e-6:
                return mid
            if p > target_price:
                low = mid
            else:
                high = mid
        return 0.5 * (low + high)

    low = 1e-8
    high = max(strike + target_price * 2.0, (ref_spot or strike) * 2.0)
    limit_high = max(strike, target_price, ref_spot or strike) * 1e6
    while bsm_price("call", high, strike, years, rate, sigma, div_yield) < target_price:
        high *= 2.0
        if high > limit_high:
            return None
    for _ in range(100):
        mid = 0.5 * (low + high)
        p = bsm_price("call", mid, strike, years, rate, sigma, div_yield)
        if abs(p - target_price) <= tol or (high - low) < 1e-6:
            return mid
        if p < target_price:
            low = mid
        else:
            high = mid
    return 0.5 * (low + high)
