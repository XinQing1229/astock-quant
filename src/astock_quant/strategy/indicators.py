from __future__ import annotations

import numpy as np
import pandas as pd

INDICATOR_COLUMNS: tuple[str, ...] = (
    "ma5",
    "ma10",
    "ma20",
    "ma60",
    "ma120",
    "ma250",
    "ma20_slope5",
    "bias20",
    "ema12",
    "ema26",
    "macd_dif",
    "macd_dea",
    "macd_hist",
    "rsi14",
    "tr",
    "atr14",
    "atr_pct",
    "atr_raw",
    "vol_ma20",
    "vol_ratio",
    "obv",
    "obv_slope20",
    "hhv20",
    "llv20",
    "channel_pos20",
    "ret_1d",
    "ret_5d",
    "ret_10d",
    "ret_20d",
    "ret_60d",
    "vol_60d",
    "sharpe_60d",
    "trend_er60",
    "skew_60d",
    "upper_shadow_ratio",
    "lower_shadow_ratio",
    "body_pos",
    "atr_pct_rank60",
    "vol_rank60",
    "bias20_atr",
    "ret_1d_atr",
    "ret_20d_atr",
)


def compute_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Compute strictly causal technical indicators on back-adjusted OHLC and volume.

    Zero lookahead guarantee: every indicator at row t depends exclusively on rows <= t.
    Returns a new DataFrame copy with all indicator columns appended.
    """
    out = df.copy()
    if out.empty:
        for col in INDICATOR_COLUMNS:
            out[col] = pd.Series(dtype=float, index=out.index)
        return out

    open_ = out["adj_open"].astype(float)
    high = out["adj_high"].astype(float)
    low = out["adj_low"].astype(float)
    close = out["adj_close"].astype(float)
    vol = out["volume"].astype(float)

    if "adj_factor" in out.columns:
        adj_factor = out["adj_factor"].astype(float)
    elif "raw_close" in out.columns:
        adj_factor = close / out["raw_close"].astype(float).replace(0.0, np.nan)
    else:
        adj_factor = pd.Series(1.0, index=out.index, dtype=float)

    # Moving averages, slope and bias
    ma5 = close.rolling(window=5, min_periods=5).mean()
    ma10 = close.rolling(window=10, min_periods=10).mean()
    ma20 = close.rolling(window=20, min_periods=20).mean()
    ma60 = close.rolling(window=60, min_periods=60).mean()
    ma120 = close.rolling(window=120, min_periods=120).mean()
    ma250 = close.rolling(window=250, min_periods=250).mean()
    ma20_slope5 = (ma20 / ma20.shift(5).replace(0.0, np.nan)) - 1.0
    bias20 = (close / ma20.replace(0.0, np.nan)) - 1.0

    # MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_dif = ema12 - ema26
    macd_dea = macd_dif.ewm(span=9, adjust=False).mean()
    macd_hist = 2.0 * (macd_dif - macd_dea)

    # RSI14 with Wilder smoothing (alpha = 1/14)
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    rsi14 = pd.Series(np.nan, index=out.index, dtype=float)
    valid_rsi = avg_gain.notna() & avg_loss.notna()
    both_zero = valid_rsi & (avg_gain == 0.0) & (avg_loss == 0.0)
    zero_loss = valid_rsi & (avg_gain > 0.0) & (avg_loss == 0.0)
    normal_rsi = valid_rsi & (avg_loss > 0.0)
    rsi14.loc[both_zero] = 50.0
    rsi14.loc[zero_loss] = 100.0
    rsi14.loc[normal_rsi] = 100.0 - (100.0 / (1.0 + rs.loc[normal_rsi]))

    # True Range & Wilder ATR14
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    atr14 = tr.ewm(alpha=1.0 / 14.0, min_periods=14, adjust=False).mean()
    atr_pct = atr14 / close.replace(0.0, np.nan)
    atr_raw = atr14 / adj_factor.replace(0.0, np.nan)

    # Volume, OBV and normalized 20d OBV slope in [-1, 1]
    vol_ma20 = vol.rolling(window=20, min_periods=20).mean()
    vol_ratio = vol / vol_ma20.replace(0.0, np.nan)
    price_sign = np.sign(delta.fillna(0.0))
    obv = (price_sign * vol).cumsum()
    vol_sum20 = vol.rolling(window=20, min_periods=20).sum().replace(0.0, np.nan)
    obv_slope20 = (obv - obv.shift(20)) / vol_sum20

    # 20-day price channel
    hhv20 = high.rolling(window=20, min_periods=20).max()
    llv20 = low.rolling(window=20, min_periods=20).min()
    channel_span = hhv20 - llv20
    channel_pos20 = pd.Series(np.nan, index=out.index, dtype=float)
    valid_ch = hhv20.notna() & llv20.notna()
    flat_ch = valid_ch & (channel_span <= 0.0)
    norm_ch = valid_ch & (channel_span > 0.0)
    channel_pos20.loc[flat_ch] = 0.5
    channel_pos20.loc[norm_ch] = (
        (close.loc[norm_ch] - llv20.loc[norm_ch]) / channel_span.loc[norm_ch]
    ).clip(0.0, 1.0)

    # Multi-horizon returns
    ret_1d = (close / close.shift(1).replace(0.0, np.nan)) - 1.0
    ret_5d = (close / close.shift(5).replace(0.0, np.nan)) - 1.0
    ret_10d = (close / close.shift(10).replace(0.0, np.nan)) - 1.0
    ret_20d = (close / close.shift(20).replace(0.0, np.nan)) - 1.0
    ret_60d = (close / close.shift(60).replace(0.0, np.nan)) - 1.0
    vol_60d = ret_1d.rolling(window=60, min_periods=30).std()
    sharpe_60d = ret_60d / (vol_60d * np.sqrt(60.0) + 1e-9)
    path_60d = close.diff().abs().rolling(window=60, min_periods=30).sum()
    trend_er60 = (close - close.shift(60)) / (path_60d + 1e-9)
    skew_60d = ret_1d.rolling(window=60, min_periods=30).skew()

    # Candle anatomy
    candle_span = (high - low).replace(0.0, np.nan)
    body_top = np.maximum(open_, close)
    body_bottom = np.minimum(open_, close)
    upper_shadow_ratio = ((high - body_top) / candle_span).fillna(0.0).clip(0.0, 1.0)
    lower_shadow_ratio = ((body_bottom - low) / candle_span).fillna(0.0).clip(0.0, 1.0)
    body_pos = ((close - low) / candle_span).fillna(0.5).clip(0.0, 1.0)

    # Strictly causal volatility-normalized & 60-day percentile rank indicators (D1-1: unified on volume)
    atr_pct_rank60 = atr_pct.rolling(window=60, min_periods=20).rank(pct=True)
    vol_rank60 = vol.rolling(window=60, min_periods=20).rank(pct=True)

    bias20_atr = (close - ma20) / atr14.replace(0.0, np.nan)
    ret_1d_atr = ret_1d / atr_pct.replace(0.0, np.nan)
    ret_20d_atr = ret_20d / (atr_pct * np.sqrt(20.0)).replace(0.0, np.nan)

    out["ma5"] = ma5
    out["ma10"] = ma10
    out["ma20"] = ma20
    out["ma60"] = ma60
    out["ma120"] = ma120
    out["ma250"] = ma250
    out["ma20_slope5"] = ma20_slope5
    out["bias20"] = bias20
    out["ema12"] = ema12
    out["ema26"] = ema26
    out["macd_dif"] = macd_dif
    out["macd_dea"] = macd_dea
    out["macd_hist"] = macd_hist
    out["rsi14"] = rsi14
    out["tr"] = tr
    out["atr14"] = atr14
    out["atr_pct"] = atr_pct
    out["atr_raw"] = atr_raw
    out["vol_ma20"] = vol_ma20
    out["vol_ratio"] = vol_ratio
    out["obv"] = obv
    out["obv_slope20"] = obv_slope20
    out["hhv20"] = hhv20
    out["llv20"] = llv20
    out["channel_pos20"] = channel_pos20
    out["ret_1d"] = ret_1d
    out["ret_5d"] = ret_5d
    out["ret_10d"] = ret_10d
    out["ret_20d"] = ret_20d
    out["ret_60d"] = ret_60d
    out["vol_60d"] = vol_60d
    out["sharpe_60d"] = sharpe_60d
    out["trend_er60"] = trend_er60
    out["skew_60d"] = skew_60d
    out["upper_shadow_ratio"] = upper_shadow_ratio
    out["lower_shadow_ratio"] = lower_shadow_ratio
    out["body_pos"] = body_pos
    out["atr_pct_rank60"] = atr_pct_rank60
    out["vol_rank60"] = vol_rank60
    out["bias20_atr"] = bias20_atr
    out["ret_1d_atr"] = ret_1d_atr
    out["ret_20d_atr"] = ret_20d_atr

    return out
