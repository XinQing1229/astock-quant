from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, fast_rolling_corr_df, register_factor


@register_factor(
    name="sharpe_60d",
    source="Core",
    family="trend_quality",
    status="active",
    min_bars=65,
    description="60日波动率调整收益（中期趋势夏普）",
)
def calc_sharpe_60d(inputs: FactorInputs) -> pd.DataFrame:
    c = inputs.close
    vol60 = inputs.ret1.rolling(window=60, min_periods=30).std()
    ret60 = (c / c.shift(60).replace(0.0, np.nan)) - 1.0
    return ret60 / (vol60 * np.sqrt(60.0) + 1e-9)


@register_factor(
    name="trend_er60",
    source="Core",
    family="trend_quality",
    status="active",
    min_bars=65,
    description="60日Kaufman有向趋势效率比（净位移/总路径）",
)
def calc_trend_er60(inputs: FactorInputs) -> pd.DataFrame:
    c = inputs.close
    net_move = c - c.shift(60)
    path_len = c.diff().abs().rolling(window=60, min_periods=30).sum()
    return net_move / (path_len + 1e-9)


@register_factor(
    name="high_prox_120d",
    source="Core",
    family="trend_quality",
    status="reserve",
    min_bars=65,
    description="120日新高接近度（收盘价/120日最高价，低换手进攻趋势/突破信号）",
)
def calc_high_prox_120d(inputs: FactorInputs) -> pd.DataFrame:
    c = inputs.close
    h120 = inputs.high.rolling(window=120, min_periods=60).max().replace(0.0, np.nan)
    return c / h120


@register_factor(
    name="neg_skew_60d",
    source="Core",
    family="tail_stability",
    status="active",
    min_bars=65,
    description="60日负收益率偏度（过滤暴涨暴跌尖峰妖股）",
)
def calc_neg_skew_60d(inputs: FactorInputs) -> pd.DataFrame:
    return -inputs.ret1.rolling(window=60, min_periods=30).skew()


@register_factor(
    name="downside_vol_ratio60",
    source="Core",
    family="tail_stability",
    status="reserve",
    min_bars=65,
    description="60日负向下行波动率占比反向（尾部下行风险控制）",
)
def calc_downside_vol_ratio60(inputs: FactorInputs) -> pd.DataFrame:
    neg_ret = inputs.ret1.clip(upper=0.0)
    down_vol = np.sqrt((neg_ret**2).rolling(window=60, min_periods=30).mean())
    tot_vol = inputs.ret1.rolling(window=60, min_periods=30).std()
    return -(down_vol / (tot_vol + 1e-9))


@register_factor(
    name="neg_pv_corr20",
    source="Core",
    family="volume_price_alpha",
    status="reserve",
    min_bars=30,
    description="20日收盘价与成交量负相关（识别低位蓄势、回避高位放量派发）",
)
def calc_neg_pv_corr20(inputs: FactorInputs) -> pd.DataFrame:
    return -fast_rolling_corr_df(inputs.close, inputs.volume, window=20, min_periods=12)


@register_factor(
    name="neg_rv_corr20",
    source="Core",
    family="volume_price_alpha",
    status="reserve",
    min_bars=30,
    description="20日收益率与相对放量负相关（反拥挤量价背离）",
)
def calc_neg_rv_corr20(inputs: FactorInputs) -> pd.DataFrame:
    vol_rel = inputs.volume / (inputs.volume.rolling(window=20, min_periods=12).mean() + 1e-9)
    return -fast_rolling_corr_df(inputs.ret1, vol_rel, window=20, min_periods=12)


@register_factor(
    name="rev_10d",
    source="Core",
    family="pullback_control",
    status="active",
    min_bars=20,
    description="10日温和反转（防短线追高、捕捉上升趋势健康回踩）",
)
def calc_rev_10d(inputs: FactorInputs) -> pd.DataFrame:
    c = inputs.close
    return -((c / c.shift(10).replace(0.0, np.nan)) - 1.0)


@register_factor(
    name="neg_bias20_excess",
    source="Core",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="偏离MA20正向超涨惩罚（防止买在短期加速末端）",
)
def calc_neg_bias20_excess(inputs: FactorInputs) -> pd.DataFrame:
    ma20 = inputs.close.rolling(window=20, min_periods=12).mean()
    bias20 = (inputs.close / ma20.replace(0.0, np.nan)) - 1.0
    return -bias20.clip(lower=0.0)
