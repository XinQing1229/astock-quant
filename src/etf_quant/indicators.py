"""低波、动量与风险平价定权纯函数库（严格因果，无前视）。"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
from sklearn.covariance import LedoitWolf

TRADING_DAYS_PER_YEAR = 252.0
_SQRT_252 = math.sqrt(TRADING_DAYS_PER_YEAR)
_REG_X_CACHE: dict[int, tuple[np.ndarray, float]] = {}


def _reg_dx_varx(window: int) -> tuple[np.ndarray, float]:
    cached = _REG_X_CACHE.get(window)
    if cached is not None:
        return cached
    x = np.arange(window, dtype=np.float64)
    dx = x - float(np.mean(x))
    var_x = float(np.dot(dx, dx))
    _REG_X_CACHE[window] = (dx, var_x)
    return dx, var_x


def annualized_volatility_arr(clean_arr: np.ndarray, window: int) -> float | None:
    """Pure-NumPy annualized volatility on a pre-cleaned (no-NaN) 1D price array."""
    if len(clean_arr) < window + 1:
        return None
    tail = clean_arr[-(window + 1) :]
    prev = tail[:-1]
    if np.any(prev == 0.0):
        return None
    rets = tail[1:] / prev - 1.0
    std = float(np.std(rets, ddof=1))
    if not math.isfinite(std) or std <= 0.0:
        return None
    return std * _SQRT_252


def downside_volatility_arr(clean_arr: np.ndarray, window: int) -> float | None:
    if len(clean_arr) < window + 1:
        return None
    tail = clean_arr[-(window + 1) :]
    prev = tail[:-1]
    if np.any(prev == 0.0):
        return None
    rets = tail[1:] / prev - 1.0
    down = np.minimum(rets, 0.0)
    semivar = float(np.mean(down * down))
    if not math.isfinite(semivar):
        return None
    return math.sqrt(max(semivar, 1e-12)) * _SQRT_252


def ewma_volatility_arr(
    clean_arr: np.ndarray,
    halflife: float = 60.0,
    min_window: int = 60,
) -> float | None:
    """Strictly causal exponentially weighted annualized close-to-close volatility."""
    if halflife <= 0.0 or len(clean_arr) < min_window + 1:
        return None
    use_len = min(len(clean_arr), max(min_window * 3, 180) + 1)
    tail = clean_arr[-use_len:]
    prev = tail[:-1]
    if np.any(prev <= 0.0):
        return None
    rets = tail[1:] / prev - 1.0
    n = len(rets)
    lam = math.exp(-math.log(2.0) / float(halflife))
    ages = np.arange(n - 1, -1, -1, dtype=np.float64)
    w = lam**ages
    w_sum = float(np.sum(w))
    if w_sum <= 0.0:
        return None
    w /= w_sum
    mu = float(np.sum(w * rets))
    var = float(np.sum(w * (rets - mu) ** 2))
    if not math.isfinite(var) or var <= 1e-12:
        return None
    return math.sqrt(var) * _SQRT_252


def ewma_yang_zhang_volatility_arr(
    clean_o: np.ndarray,
    clean_h: np.ndarray,
    clean_l: np.ndarray,
    clean_c: np.ndarray,
    halflife: float = 60.0,
    min_window: int = 60,
) -> float | None:
    """Strictly causal EWMA Yang-Zhang OHLC annualized volatility estimator.

    Combines exponentially weighted overnight jump variance, open-to-close variance,
    and Rogers-Satchell intraday range variance for higher efficiency on cross-market ETFs.
    """
    n_tot = min(len(clean_o), len(clean_h), len(clean_l), len(clean_c))
    if halflife <= 0.0 or n_tot < min_window + 1:
        return None
    use_len = min(n_tot - 1, max(min_window * 3, 180))
    o_w = clean_o[-use_len:]
    h_w = clean_h[-use_len:]
    l_w = clean_l[-use_len:]
    c_w = clean_c[-use_len:]
    c_prev = clean_c[-(use_len + 1) : -1]
    if (
        np.any(o_w <= 0.0)
        or np.any(h_w <= 0.0)
        or np.any(l_w <= 0.0)
        or np.any(c_w <= 0.0)
        or np.any(c_prev <= 0.0)
    ):
        return None

    log_oc = np.log(o_w / c_prev)
    log_co = np.log(c_w / o_w)
    log_ho = np.log(h_w / o_w)
    log_lo = np.log(l_w / o_w)
    log_hc = np.log(h_w / c_w)
    log_lc = np.log(l_w / c_w)

    lam = math.exp(-math.log(2.0) / float(halflife))
    ages = np.arange(use_len - 1, -1, -1, dtype=np.float64)
    w = lam**ages
    w_sum = float(np.sum(w))
    if w_sum <= 0.0:
        return None
    w /= w_sum

    mu_oc = float(np.sum(w * log_oc))
    mu_co = float(np.sum(w * log_co))
    var_oc = float(np.sum(w * (log_oc - mu_oc) ** 2))
    var_co = float(np.sum(w * (log_co - mu_co) ** 2))
    rs = float(np.sum(w * (log_ho * log_hc + log_lo * log_lc)))
    k = 0.34 / (1.34 + (float(min_window) + 1.0) / max(float(min_window) - 1.0, 1.0))
    yz_var = var_oc + k * var_co + (1.0 - k) * max(rs, 0.0)
    if not math.isfinite(yz_var) or yz_var <= 1e-12:
        return None
    return math.sqrt(yz_var) * _SQRT_252


def regression_slope_r2_arr(
    clean_arr: np.ndarray,
    window: int,
    linear_decay_weights: bool = False,
) -> tuple[float, float] | None:
    """Pure-NumPy log-linear regression slope & R^2 on a pre-cleaned 1D price array."""
    if len(clean_arr) < window:
        return None
    arr = clean_arr[-window:]
    if np.any(arr <= 0.0) or not np.all(np.isfinite(arr)):
        return None

    y = np.log(arr)
    if linear_decay_weights:
        x = np.arange(window, dtype=np.float64)
        w = np.linspace(1.0, 2.0, window, dtype=np.float64)
        w = w / np.sum(w)
        x_mean = float(np.sum(w * x))
        y_mean = float(np.sum(w * y))
        dx_w = x - x_mean
        dy_w = y - y_mean
        var_x = float(np.sum(w * dx_w * dx_w))
        if var_x <= 0.0:
            return None
        slope = float(np.sum(w * dx_w * dy_w)) / var_x
        y_hat = y_mean + slope * dx_w
        ss_res = float(np.sum(w * (y - y_hat) ** 2))
        ss_tot = float(np.sum(w * dy_w * dy_w))
    else:
        dx, var_x = _reg_dx_varx(window)
        if var_x <= 0.0:
            return None
        y_mean = float(np.mean(y))
        dy = y - y_mean
        slope = float(np.dot(dx, dy) / var_x)
        resid = dy - slope * dx
        ss_res = float(np.dot(resid, resid))
        ss_tot = float(np.dot(dy, dy))

    r2 = 0.0 if ss_tot <= 1e-15 else max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    ann_slope = math.exp(slope * TRADING_DAYS_PER_YEAR) - 1.0
    if not (math.isfinite(ann_slope) and math.isfinite(r2)):
        return None
    return ann_slope, r2


def momentum_score_arr(
    clean_arr: np.ndarray,
    method: str,
    lookback_days: int = 25,
) -> float | None:
    """Pure-NumPy momentum score on a pre-cleaned (no-NaN) 1D price array."""
    if method == "slope_r2":
        res = regression_slope_r2_arr(clean_arr, window=lookback_days)
        if res is None:
            return None
        return res[0] * res[1]

    if method == "raw_momentum":
        if len(clean_arr) < lookback_days + 1:
            return None
        p0 = float(clean_arr[-(lookback_days + 1)])
        p1 = float(clean_arr[-1])
        return ((p1 / p0) - 1.0) if p0 > 0.0 else None

    if method == "sharpe":
        if len(clean_arr) < lookback_days + 1:
            return None
        p0 = float(clean_arr[-(lookback_days + 1)])
        p1 = float(clean_arr[-1])
        vol = annualized_volatility_arr(clean_arr, window=lookback_days)
        if p0 <= 0.0 or vol is None or vol <= 1e-8:
            return None
        ann_ret = (p1 / p0) ** (TRADING_DAYS_PER_YEAR / lookback_days) - 1.0
        return ann_ret / vol

    if method == "sortino":
        if len(clean_arr) < lookback_days + 1:
            return None
        p0 = float(clean_arr[-(lookback_days + 1)])
        p1 = float(clean_arr[-1])
        dvol = downside_volatility_arr(clean_arr, window=lookback_days)
        if p0 <= 0.0 or dvol is None or dvol <= 1e-8:
            return None
        ann_ret = (p1 / p0) ** (TRADING_DAYS_PER_YEAR / lookback_days) - 1.0
        return ann_ret / dvol

    if method == "composite_20_60":
        if len(clean_arr) < 61:
            return None
        r20 = float(clean_arr[-1]) / float(clean_arr[-21]) - 1.0
        r60 = float(clean_arr[-1]) / float(clean_arr[-61]) - 1.0
        v20 = annualized_volatility_arr(clean_arr, 20)
        v60 = annualized_volatility_arr(clean_arr, 60)
        if v20 is None or v60 is None or v20 <= 1e-8 or v60 <= 1e-8:
            return None
        return 0.5 * (r20 / v20) + 0.5 * (r60 / v60)

    raise ValueError(f"Unsupported momentum score method: {method}")


def volatility_percentile_from_rvol(
    rvol_valid: np.ndarray | None,
    n_clean_prices: int,
    vol_window: int = 20,
    history_window: int = 252,
) -> float | None:
    """O(1)-slice volatility percentile from precomputed rolling std array."""
    if n_clean_prices < vol_window + 40 or rvol_valid is None or len(rvol_valid) < 20:
        return None
    hist = rvol_valid[-history_window:]
    current = float(hist[-1])
    if not math.isfinite(current):
        return None
    return float(np.mean(hist <= current))


def volume_price_flow_arr(
    clean_close: np.ndarray,
    clean_amount: np.ndarray,
    window: int = 20,
    mode: str = "vol_weighted_ret",
) -> float | None:
    """Pure-NumPy volume-price flow factor on pre-cleaned aligned (close, amount) arrays."""
    if len(clean_close) < window + 2:
        return None
    c_tail = clean_close[-(window + 1) :]
    a_tail = clean_amount[-window:]
    tot_amt = float(np.sum(a_tail))
    if tot_amt <= 0.0 or np.any(c_tail[:-1] == 0.0):
        return None
    rets = c_tail[1:] / c_tail[:-1] - 1.0

    if mode == "vol_weighted_ret":
        vw_ret = float(np.dot(rets, a_tail)) / tot_amt
        ew_ret = float(np.mean(rets))
        return (vw_ret - ew_ret) * TRADING_DAYS_PER_YEAR

    if mode == "ud_ratio":
        up_amt = float(np.sum(a_tail[rets > 0.0]))
        dn_amt = float(np.sum(a_tail[rets < 0.0]))
        tot = up_amt + dn_amt
        return ((up_amt - dn_amt) / tot) if tot > 0.0 else 0.0

    if mode == "amt_ratio_dir":
        a5 = float(np.mean(a_tail[-5:]))
        a20 = tot_amt / float(window)
        if a20 <= 0.0:
            return 0.0
        ratio = min(2.0, a5 / a20) - 1.0
        tot_ret = float(c_tail[-1] / c_tail[0] - 1.0)
        return ratio if tot_ret > 0.0 else -abs(ratio)

    raise ValueError(f"Unsupported volume-price factor mode: {mode}")


def annualized_volatility(prices: pd.Series, window: int) -> float | None:
    """计算过去 window 个日收益率的年化波动率。"""
    arr = prices.to_numpy(dtype=np.float64, copy=False)
    clean = arr[~np.isnan(arr)]
    return annualized_volatility_arr(clean, window)


def downside_volatility(prices: pd.Series, window: int) -> float | None:
    """计算过去 window 个交易日的年化下行波动率（只惩罚下跌日）。"""
    clean = prices.dropna()
    if len(clean) < window + 1:
        return None
    rets = clean.iloc[-(window + 1) :].pct_change().dropna().to_numpy(dtype=float)
    if len(rets) < window:
        return None
    down = np.minimum(rets, 0.0)
    semivar = float(np.mean(down * down))
    if not math.isfinite(semivar):
        return None
    return math.sqrt(max(semivar, 1e-12)) * math.sqrt(TRADING_DAYS_PER_YEAR)


def regression_slope_r2(
    prices: pd.Series,
    window: int,
    linear_decay_weights: bool = False,
) -> tuple[float, float] | None:
    """对过去 window 日对数收盘价做线性回归，返回 (年化斜率, R^2)。"""
    clean = prices.dropna()
    if len(clean) < window:
        return None
    arr = clean.iloc[-window:].to_numpy(dtype=float)
    if np.any(arr <= 0.0) or not np.all(np.isfinite(arr)):
        return None

    y = np.log(arr)
    x = np.arange(window, dtype=float)

    if linear_decay_weights:
        w = np.linspace(1.0, 2.0, window, dtype=float)
        w = w / np.sum(w)
        x_mean = float(np.sum(w * x))
        y_mean = float(np.sum(w * y))
        cov_xy = float(np.sum(w * (x - x_mean) * (y - y_mean)))
        var_x = float(np.sum(w * (x - x_mean) ** 2))
        if var_x <= 0.0:
            return None
        slope = cov_xy / var_x
        intercept = y_mean - slope * x_mean
        y_hat = intercept + slope * x
        ss_res = float(np.sum(w * (y - y_hat) ** 2))
        ss_tot = float(np.sum(w * (y - y_mean) ** 2))
    else:
        x_mean = float(np.mean(x))
        y_mean = float(np.mean(y))
        dx = x - x_mean
        dy = y - y_mean
        var_x = float(np.dot(dx, dx))
        if var_x <= 0.0:
            return None
        slope = float(np.dot(dx, dy) / var_x)
        y_hat = y_mean + slope * dx
        ss_res = float(np.sum((y - y_hat) ** 2))
        ss_tot = float(np.sum(dy * dy))

    r2 = 0.0 if ss_tot <= 1e-15 else max(0.0, min(1.0, 1.0 - ss_res / ss_tot))
    ann_slope = math.exp(slope * TRADING_DAYS_PER_YEAR) - 1.0
    if not (math.isfinite(ann_slope) and math.isfinite(r2)):
        return None
    return ann_slope, r2


def atr_pct(
    high: pd.Series,
    low: pd.Series,
    close: pd.Series,
    window: int = 20,
) -> float | None:
    """计算真实波幅占比 ATR(window) / Close。"""
    df = pd.concat([high, low, close], axis=1, keys=["h", "l", "c"]).dropna()
    if len(df) < window + 1:
        return None
    sub = df.iloc[-(window + 1) :]
    prev_c = sub["c"].shift(1)
    tr = pd.concat(
        [
            sub["h"] - sub["l"],
            (sub["h"] - prev_c).abs(),
            (sub["l"] - prev_c).abs(),
        ],
        axis=1,
    ).max(axis=1).dropna()
    if len(tr) < window:
        return None
    last_close = float(sub["c"].iloc[-1])
    if last_close <= 0.0:
        return None
    return float(tr.iloc[-window:].mean()) / last_close


def volatility_percentile(
    prices: pd.Series,
    vol_window: int = 20,
    history_window: int = 252,
) -> float | None:
    """计算当前 vol_window 日波动率在自身过去 history_window 日中的历史分位数 [0, 1]。"""
    clean = prices.dropna()
    min_needed = vol_window + 40
    if len(clean) < min_needed:
        return None
    rets = clean.pct_change().dropna()
    rolling_vol = rets.rolling(vol_window).std(ddof=1).dropna()
    if len(rolling_vol) < 20:
        return None
    hist = rolling_vol.iloc[-history_window:]
    current = float(hist.iloc[-1])
    if not math.isfinite(current):
        return None
    return float((hist <= current).mean())


def momentum_score(
    prices: pd.Series,
    method: str,
    lookback_days: int = 25,
) -> float | None:
    """统一动量打分接口，覆盖 E-07 全部候选公式。"""
    clean = prices.dropna()
    if method == "slope_r2":
        res = regression_slope_r2(clean, window=lookback_days)
        if res is None:
            return None
        ann_slope, r2 = res
        return ann_slope * r2

    if method == "raw_momentum":
        if len(clean) < lookback_days + 1:
            return None
        p0 = float(clean.iloc[-(lookback_days + 1)])
        p1 = float(clean.iloc[-1])
        if p0 <= 0.0:
            return None
        return (p1 / p0) - 1.0

    if method == "sharpe":
        if len(clean) < lookback_days + 1:
            return None
        p0 = float(clean.iloc[-(lookback_days + 1)])
        p1 = float(clean.iloc[-1])
        vol = annualized_volatility(clean, window=lookback_days)
        if p0 <= 0.0 or vol is None or vol <= 1e-8:
            return None
        ann_ret = (p1 / p0) ** (TRADING_DAYS_PER_YEAR / lookback_days) - 1.0
        return ann_ret / vol

    if method == "sortino":
        if len(clean) < lookback_days + 1:
            return None
        p0 = float(clean.iloc[-(lookback_days + 1)])
        p1 = float(clean.iloc[-1])
        dvol = downside_volatility(clean, window=lookback_days)
        if p0 <= 0.0 or dvol is None or dvol <= 1e-8:
            return None
        ann_ret = (p1 / p0) ** (TRADING_DAYS_PER_YEAR / lookback_days) - 1.0
        return ann_ret / dvol

    if method == "composite_20_60":
        if len(clean) < 61:
            return None
        r20 = float(clean.iloc[-1]) / float(clean.iloc[-21]) - 1.0
        r60 = float(clean.iloc[-1]) / float(clean.iloc[-61]) - 1.0
        v20 = annualized_volatility(clean, 20)
        v60 = annualized_volatility(clean, 60)
        if v20 is None or v60 is None or v20 <= 1e-8 or v60 <= 1e-8:
            return None
        return 0.5 * (r20 / v20) + 0.5 * (r60 / v60)

    raise ValueError(f"Unsupported momentum score method: {method}")


def volume_price_flow_factor(
    close: pd.Series,
    amount: pd.Series,
    window: int = 20,
    mode: str = "vol_weighted_ret",
) -> float | None:
    """ETF 量价协同 / 资金流因子（严格因果，仅使用 <= T 日数据）。"""
    df = pd.concat([close, amount], axis=1, keys=["c", "a"]).dropna()
    if len(df) < window + 2:
        return None
    sub = df.iloc[-(window + 1) :]
    rets = sub["c"].pct_change().dropna()
    amt = sub["a"].iloc[1:]
    if len(rets) < window or float(amt.sum()) <= 0.0:
        return None

    if mode == "vol_weighted_ret":
        # 成交额加权收益 - 等权收益（正值 = 放量上涨/缩量回调）
        w = amt / float(amt.sum())
        vw_ret = float((rets * w).sum())
        ew_ret = float(rets.mean())
        return (vw_ret - ew_ret) * TRADING_DAYS_PER_YEAR

    if mode == "ud_ratio":
        # 上涨日资金占比 - 下跌日资金占比，值域 [-1, +1]
        up_amt = float(amt[rets > 0].sum())
        dn_amt = float(amt[rets < 0].sum())
        tot = up_amt + dn_amt
        return ((up_amt - dn_amt) / tot) if tot > 0.0 else 0.0

    if mode == "amt_ratio_dir":
        a5 = float(amt.iloc[-5:].mean())
        a20 = float(amt.mean())
        if a20 <= 0.0:
            return 0.0
        ratio = min(2.0, a5 / a20) - 1.0
        tot_ret = float(sub["c"].iloc[-1] / sub["c"].iloc[0] - 1.0)
        return ratio if tot_ret > 0 else -abs(ratio)

    raise ValueError(f"Unsupported volume-price factor mode: {mode}")


def apply_weight_caps(
    raw_weights: dict[str, float],
    caps: dict[str, float] | None = None,
) -> dict[str, float]:
    """将权重归一化并投影到给定单标上限 caps 内（迭代重分配超限权重）。"""
    weights = {k: max(0.0, float(v)) for k, v in raw_weights.items() if float(v) > 0.0}
    if not weights:
        return {}
    total = sum(weights.values())
    weights = {k: v / total for k, v in weights.items()}
    if not caps:
        return weights

    fixed: dict[str, float] = {}
    free = dict(weights)

    for _ in range(len(weights) + 2):
        breached = [k for k, v in free.items() if k in caps and v > caps[k] + 1e-12]
        if not breached:
            break
        for k in breached:
            fixed[k] = float(caps[k])
            free.pop(k, None)
        remaining = max(0.0, 1.0 - sum(fixed.values()))
        if not free or remaining <= 1e-12:
            free = {}
            break
        free_sum = sum(free.values())
        if free_sum <= 1e-12:
            eq = remaining / len(free)
            free = {k: eq for k in free}
        else:
            free = {k: v / free_sum * remaining for k, v in free.items()}

    merged = {**fixed, **free}
    merged_sum = sum(merged.values())
    if merged_sum > 0:
        merged = {k: v / merged_sum for k, v in merged.items()}
    return merged


def solve_ivw_weights(
    vols: dict[str, float],
    caps: dict[str, float] | None = None,
    risk_budgets: dict[str, float] | None = None,
) -> dict[str, float]:
    """波动率倒数定权 (IVW)，支持可选风险预算与单资产上限约束。"""
    inv = {}
    for code, vol in vols.items():
        if vol is not None and math.isfinite(vol) and vol > 1e-8:
            budget = float(risk_budgets.get(code, 1.0)) if risk_budgets else 1.0
            inv[code] = max(0.0, budget) / vol
    if not inv:
        return {}
    return apply_weight_caps(inv, caps=caps)


def solve_inv_var_weights(
    vols: dict[str, float],
    caps: dict[str, float] | None = None,
    risk_budgets: dict[str, float] | None = None,
) -> dict[str, float]:
    """方差倒数定权 (Inverse Variance: w_i ∝ budget_i / vol_i^2)，支持单资产上限约束。"""
    inv = {}
    for code, vol in vols.items():
        if vol is not None and math.isfinite(vol) and vol > 1e-8:
            budget = float(risk_budgets.get(code, 1.0)) if risk_budgets else 1.0
            inv[code] = max(0.0, budget) / (vol * vol)
    if not inv:
        return {}
    return apply_weight_caps(inv, caps=caps)


def solve_erc_weights(
    returns_df: pd.DataFrame,
    caps: dict[str, float] | None = None,
    risk_budgets: dict[str, float] | None = None,
    max_iter: int = 300,
    tol: float = 1e-8,
) -> dict[str, float]:
    """基于 Ledoit-Wolf 收缩协方差求解等风险贡献 (ERC) 权重。"""
    clean = returns_df.dropna(how="any")
    cols = list(clean.columns)
    n = len(cols)
    if n == 0:
        return {}
    if n == 1:
        return {cols[0]: 1.0}
    if len(clean) < max(15, n + 2):
        # Fallback safely to IVW when sample size is too small for covariance estimation
        vols = {c: float(clean[c].std(ddof=1)) for c in cols if clean[c].std(ddof=1) > 1e-8}
        return solve_ivw_weights(vols, caps=caps, risk_budgets=risk_budgets)

    lw = LedoitWolf().fit(clean.to_numpy(dtype=float))
    cov = lw.covariance_ * TRADING_DAYS_PER_YEAR
    # Ensure strict positive definiteness
    cov = 0.5 * (cov + cov.T) + np.eye(n) * 1e-8

    b = np.array(
        [float(risk_budgets.get(c, 1.0)) if risk_budgets else 1.0 for c in cols],
        dtype=float,
    )
    b = b / np.sum(b)

    # Spinu (2013) cyclical coordinate descent in unnormalized y-space:
    # Solve a_ii * y_i^2 + c_i * y_i - b_i = 0, then normalize w = y / sum(y).
    diag_vol = np.sqrt(np.maximum(np.diag(cov), 1e-10))
    y = np.sqrt(b) / diag_vol

    for _ in range(max_iter):
        y_prev = y.copy()
        for i in range(n):
            sigma_y = cov @ y
            a_ii = float(cov[i, i])
            c_i = float(sigma_y[i] - a_ii * y[i])
            disc = max(0.0, c_i * c_i + 4.0 * a_ii * b[i])
            y[i] = max(1e-10, (-c_i + math.sqrt(disc)) / (2.0 * a_ii))
        w_cur = y / np.sum(y)
        w_prev = y_prev / np.sum(y_prev)
        if float(np.max(np.abs(w_cur - w_prev))) < tol:
            break

    w = y / np.sum(y)
    raw = {c: float(w[i]) for i, c in enumerate(cols)}
    return apply_weight_caps(raw, caps=caps)
