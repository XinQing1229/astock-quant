from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, fast_rolling_cov_series, register_factor


def _tradable_mask(inputs: FactorInputs) -> pd.DataFrame:
    """Strictly causal mask identifying active (non-suspended) trading bars."""
    c_ok = inputs.close.notna() & (inputs.close > 0.0)
    a_ok = inputs.amount.notna() & (inputs.amount > 0.0)
    v_ok = inputs.volume.notna() & (inputs.volume > 0.0)
    return c_ok & a_ok & v_ok


@register_factor(
    name="neg_abn_amt20",
    source="Structure",
    family="volume_price_alpha",
    status="reserve",
    min_bars=120,
    description="20日相对120日中位数异常成交额反向（过滤短期情绪拥挤，停牌日置NaN）",
)
def calc_neg_abn_amt20(inputs: FactorInputs) -> pd.DataFrame:
    amt = inputs.amount.where(inputs.amount > 0.0, np.nan)
    mean20 = amt.rolling(window=20, min_periods=12).mean()
    med120 = amt.rolling(window=120, min_periods=60).median()
    ratio = (mean20 + 1.0) / (med120 + 1.0)
    return -np.log(ratio.where(ratio > 0.0, np.nan))


@register_factor(
    name="neg_intraday_ret20",
    source="Structure",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="20日日内累计收益反向（-sum(close/open - 1)，捕捉日内获利盘回吐）",
)
def calc_neg_intraday_ret20(inputs: FactorInputs) -> pd.DataFrame:
    ok = _tradable_mask(inputs) & inputs.open_.notna() & (inputs.open_ > 0.0)
    intraday = ((inputs.close / inputs.open_.replace(0.0, np.nan)) - 1.0).where(ok, np.nan)
    return -intraday.rolling(window=20, min_periods=12).sum()


@register_factor(
    name="overnight_ret20",
    source="Structure",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="20日隔夜累计收益（sum(open/prev_close - 1)，捕捉集合竞价知情资金方向）",
)
def calc_overnight_ret20(inputs: FactorInputs) -> pd.DataFrame:
    prev_c = inputs.close.shift(1).replace(0.0, np.nan)
    ok = _tradable_mask(inputs) & inputs.open_.notna() & (inputs.open_ > 0.0) & prev_c.notna()
    overnight = ((inputs.open_ / prev_c) - 1.0).where(ok, np.nan)
    return overnight.rolling(window=20, min_periods=12).sum()


@register_factor(
    name="overnight_intraday_diff20",
    source="Structure",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="20日隔夜-日内收益差（sum(open/prev_close - 1) - sum(close/open - 1)）",
)
def calc_overnight_intraday_diff20(inputs: FactorInputs) -> pd.DataFrame:
    return calc_overnight_ret20(inputs) + calc_neg_intraday_ret20(inputs)


@register_factor(
    name="neg_idio_vol60",
    source="Structure",
    family="tail_stability",
    status="reserve",
    min_bars=65,
    description="60日负特质波动率（向量化方差分解剔除市场Beta，停牌日保持NaN）",
)
def calc_neg_idio_vol60(inputs: FactorInputs) -> pd.DataFrame:
    ok = _tradable_mask(inputs)
    r_i = inputs.ret1.where(ok, np.nan)

    if inputs.bench_ret1 is not None and int(inputs.bench_ret1.notna().sum()) >= 30:
        r_m = inputs.bench_ret1.reindex(inputs.close.index).astype(float)
    else:
        r_m = r_i.mean(axis=1)

    var_i = r_i.rolling(window=60, min_periods=30).var()
    var_m = r_m.rolling(window=60, min_periods=30).var()
    cov_im = fast_rolling_cov_series(r_i, r_m, window=60, min_periods=30)

    explained = (cov_im**2).div(var_m + 1e-12, axis=0)
    idio_var = (var_i - explained).clip(lower=0.0)
    out = -np.sqrt(idio_var)
    return out.where(ok, np.nan)
