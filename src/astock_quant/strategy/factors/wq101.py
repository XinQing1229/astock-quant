from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, fast_rolling_corr_df, register_factor


@register_factor(
    name="wq012_s20",
    source="WQ101",
    family="volume_price_alpha",
    status="active",
    min_bars=25,
    description="WQ Alpha#012平滑版：sign(Δvol) × (-ret_1d) 20日均值（A股量价背离强显著因子）",
)
def calc_wq012_s20(inputs: FactorInputs) -> pd.DataFrame:
    raw = np.sign(inputs.volume.diff()) * (-inputs.ret1)
    return raw.rolling(window=20, min_periods=12).mean()


@register_factor(
    name="wq006_open_vol20",
    source="WQ101",
    family="volume_price_alpha",
    status="reserve",
    min_bars=25,
    description="WQ Alpha#006平滑版：-corr(open, volume, 20)",
)
def calc_wq006_open_vol20(inputs: FactorInputs) -> pd.DataFrame:
    return -fast_rolling_corr_df(inputs.open_, inputs.volume, window=20, min_periods=12)


@register_factor(
    name="wq041_tp_mid20",
    source="WQ101",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="WQ Alpha#041典型价代理版：(sqrt(H×L) - TP) / TP 20日均值",
)
def calc_wq041_tp_mid20(inputs: FactorInputs) -> pd.DataFrame:
    tp = inputs.typical_price
    geom_mid = np.sqrt((inputs.high * inputs.low).clip(lower=1e-9))
    raw = (geom_mid - tp) / tp.replace(0.0, np.nan)
    return raw.rolling(window=20, min_periods=12).mean()


@register_factor(
    name="wq_tp_bias20",
    source="WQ101",
    family="pullback_control",
    status="active",
    min_bars=25,
    description="WQ典型价偏离反转：-(close - TP) / TP 20日均值（识别日内冲高回落与承接）",
)
def calc_wq_tp_bias20(inputs: FactorInputs) -> pd.DataFrame:
    tp = inputs.typical_price
    raw = -((inputs.close - tp) / tp.replace(0.0, np.nan))
    return raw.rolling(window=20, min_periods=12).mean()


@register_factor(
    name="wq053_s20",
    source="WQ101",
    family="pullback_control",
    status="reserve",
    min_bars=30,
    description="WQ Alpha#053平滑版：收盘相对高低点位置5日变化反向",
)
def calc_wq053_s20(inputs: FactorInputs) -> pd.DataFrame:
    clv = ((inputs.close - inputs.low) - (inputs.high - inputs.close)) / (
        (inputs.high - inputs.low) + 1e-9
    )
    return -clv.diff(5).rolling(window=20, min_periods=12).mean()
