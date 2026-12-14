from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, fast_rolling_corr_df, register_factor


@register_factor(
    name="gtja_neg_tp_ma20",
    source="GTJA191",
    family="pullback_control",
    status="active",
    min_bars=25,
    description="GTJA191 均价锚定回踩：-(close / MA20(TP) - 1)（贴合均线成本防追高）",
)
def calc_gtja_neg_tp_ma20(inputs: FactorInputs) -> pd.DataFrame:
    tp_ma20 = inputs.typical_price.rolling(window=20, min_periods=12).mean()
    return -((inputs.close / (tp_ma20 + 1e-9)) - 1.0)


@register_factor(
    name="gtja_neg_hl_vol20",
    source="GTJA191",
    family="volume_price_alpha",
    status="active",
    min_bars=25,
    description="GTJA191 振幅量能弹性反向：-corr(H/L, log(vol), 20)（防高振幅放量派发）",
)
def calc_gtja_neg_hl_vol20(inputs: FactorInputs) -> pd.DataFrame:
    hl_ratio = inputs.high / inputs.low.replace(0.0, np.nan)
    log_vol = np.log(inputs.volume.clip(lower=1.0))
    return -fast_rolling_corr_df(hl_ratio, log_vol, window=20, min_periods=12)


@register_factor(
    name="gtja_tp_open20",
    source="GTJA191",
    family="trend_quality",
    status="reserve",
    min_bars=25,
    description="GTJA191 日内均价推升强度：(TP - open) / (high - low) 20日均值",
)
def calc_gtja_tp_open20(inputs: FactorInputs) -> pd.DataFrame:
    raw = (inputs.typical_price - inputs.open_) / ((inputs.high - inputs.low) + 1e-9)
    return raw.rolling(window=20, min_periods=12).mean()


@register_factor(
    name="gtja_shadow_asym20",
    source="GTJA191",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="GTJA191 上下影线承接不对称：(lower_shadow - upper_shadow) / (H - L) 20日均值",
)
def calc_gtja_shadow_asym20(inputs: FactorInputs) -> pd.DataFrame:
    body_top = np.maximum(inputs.open_, inputs.close)
    body_bot = np.minimum(inputs.open_, inputs.close)
    upper_sh = inputs.high - body_top
    lower_sh = body_bot - inputs.low
    raw = (lower_sh - upper_sh) / ((inputs.high - inputs.low) + 1e-9)
    return raw.rolling(window=20, min_periods=12).mean()
