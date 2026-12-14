from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.strategy.factors.registry import FactorInputs, fast_rolling_corr_df, register_factor


def _rolling_log_slope_r2(close: pd.DataFrame, win: int = 60) -> tuple[pd.DataFrame, pd.DataFrame]:
    log_c = np.log(close.clip(lower=1e-6))
    arr = log_c.to_numpy(dtype=float)
    T, N = arr.shape
    slope_out = np.full((T, N), np.nan, dtype=float)
    r2_out = np.full((T, N), np.nan, dtype=float)
    tc = np.arange(win, dtype=float)
    tc = tc - tc.mean()
    tv = float(np.sum(tc**2))
    min_valid = int(win * 0.75)

    for i in range(win - 1, T):
        sub = arr[i - win + 1 : i + 1]
        cnt = np.sum(np.isfinite(sub), axis=0)
        valid = cnt >= min_valid
        if not np.any(valid):
            continue
        sub_v = sub[:, valid]
        y_mean = np.nanmean(sub_v, axis=0)
        yc = sub_v - y_mean
        cov = np.nansum(tc[:, None] * yc, axis=0)
        y_var = np.nansum(yc**2, axis=0)
        sl = cov / tv
        r2 = np.where(y_var > 1e-12, (cov**2) / (tv * y_var), 0.0)
        slope_out[i, valid] = sl
        r2_out[i, valid] = np.clip(r2, 0.0, 1.0)

    return (
        pd.DataFrame(slope_out, index=close.index, columns=close.columns),
        pd.DataFrame(r2_out, index=close.index, columns=close.columns),
    )


@register_factor(
    name="qlib_neg_cord20",
    source="Qlib158",
    family="volume_price_alpha",
    status="active",
    min_bars=30,
    description="Qlib158 CORD20反向：收益率与对数放量变化率负相关",
)
def calc_qlib_neg_cord20(inputs: FactorInputs) -> pd.DataFrame:
    v_ratio = (inputs.volume / inputs.volume.shift(1).replace(0.0, np.nan)).clip(lower=1e-4)
    vol_chg = np.log(v_ratio + 1.0)
    return -fast_rolling_corr_df(inputs.ret1, vol_chg, window=20, min_periods=12)


@register_factor(
    name="qlib_neg_wvma60",
    source="Qlib158",
    family="tail_stability",
    status="active",
    min_bars=65,
    description="Qlib158 WVMA60反向：60日成交量加权波动稳定性",
)
def calc_qlib_neg_wvma60(inputs: FactorInputs) -> pd.DataFrame:
    wv = inputs.ret1.abs() * inputs.volume
    wv_mean = wv.rolling(window=60, min_periods=30).mean()
    wv_std = wv.rolling(window=60, min_periods=30).std()
    return -(wv_std / (wv_mean + 1e-9))


@register_factor(
    name="qlib_vsumd20",
    source="Qlib158",
    family="volume_price_alpha",
    status="reserve",
    min_bars=30,
    description="Qlib158 VSUMD20：20日成交量增减净强度差",
)
def calc_qlib_vsumd20(inputs: FactorInputs) -> pd.DataFrame:
    dv = inputs.volume.diff()
    up_v = dv.clip(lower=0.0).rolling(window=20, min_periods=12).sum()
    dn_v = (-dv).clip(lower=0.0).rolling(window=20, min_periods=12).sum()
    tot_v = dv.abs().rolling(window=20, min_periods=12).sum()
    return (up_v - dn_v) / (tot_v + 1e-9)


@register_factor(
    name="qlib_rsqr60_signed",
    source="Qlib158",
    family="trend_quality",
    status="reserve",
    min_bars=65,
    description="Qlib158 RSQR60有向拟合优度：60日对数趋势线性度 R² × sign(slope)",
)
def calc_qlib_rsqr60_signed(inputs: FactorInputs) -> pd.DataFrame:
    slope60, r2_60 = _rolling_log_slope_r2(inputs.close, win=60)
    return r2_60 * np.sign(slope60)


@register_factor(
    name="qlib_slope60",
    source="Qlib158",
    family="trend_quality",
    status="reserve",
    min_bars=65,
    description="Qlib158 SLOPE60：60日对数价格线性回归斜率",
)
def calc_qlib_slope60(inputs: FactorInputs) -> pd.DataFrame:
    slope60, _ = _rolling_log_slope_r2(inputs.close, win=60)
    return slope60


@register_factor(
    name="qlib_imxd60",
    source="Qlib158",
    family="trend_quality",
    status="reserve",
    min_bars=65,
    description="Qlib158 IMXD60：60日最高点与最低点相对位置差（Aroon振荡）",
)
def calc_qlib_imxd60(inputs: FactorInputs) -> pd.DataFrame:
    win = 60
    ha = inputs.high.to_numpy(dtype=float)
    la = inputs.low.to_numpy(dtype=float)
    T, N = ha.shape
    out = np.full((T, N), np.nan, dtype=float)
    min_valid = int(win * 0.75)
    for i in range(win - 1, T):
        hs = ha[i - win + 1 : i + 1]
        ls = la[i - win + 1 : i + 1]
        valid = np.sum(np.isfinite(hs), axis=0) >= min_valid
        if not np.any(valid):
            continue
        hs_v = np.where(np.isfinite(hs[:, valid]), hs[:, valid], -1e18)
        ls_v = np.where(np.isfinite(ls[:, valid]), ls[:, valid], 1e18)
        ih = np.argmax(hs_v, axis=0)
        il = np.argmin(ls_v, axis=0)
        out[i, valid] = (ih - il) / float(win)
    return pd.DataFrame(out, index=inputs.high.index, columns=inputs.high.columns)


@register_factor(
    name="qlib_neg_kbar20",
    source="Qlib158",
    family="pullback_control",
    status="reserve",
    min_bars=25,
    description="Qlib158 KBAR20反向：20日K线实体方向均值反转",
)
def calc_qlib_neg_kbar20(inputs: FactorInputs) -> pd.DataFrame:
    kbar = (inputs.close - inputs.open_) / ((inputs.high - inputs.low) + 1e-9)
    return -kbar.rolling(window=20, min_periods=12).mean()
