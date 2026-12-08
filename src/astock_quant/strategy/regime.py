from __future__ import annotations

import math

import numpy as np
import pandas as pd

from astock_quant.config import RiskProfile
from astock_quant.models import MarketRegime, RegimeStatus
from astock_quant.strategy.indicators import compute_indicators

_REQUIRED_BENCH_COLS = ("ma20", "ma60", "ma20_slope5", "ret_10d", "ret_20d")


def _safe_float(value: object, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _clamp(val: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, float(val)))


def compute_market_breadth_series(
    bars_by_code: dict[str, pd.DataFrame],
    regime_codes: list[str],
    ema_span: int = 3,
) -> pd.DataFrame:
    """Compute strictly causal cross-sectional market breadth (fraction above MA20 / MA60)."""
    frames: list[pd.DataFrame] = []
    for code in regime_codes:
        df = bars_by_code.get(code)
        if df is None or df.empty or "adj_close" not in df.columns:
            continue
        sub = df[["trade_date", "adj_close"]].copy()
        sub["trade_date"] = sub["trade_date"].astype(str)
        sub["code"] = code
        frames.append(sub)

    if not frames:
        return pd.DataFrame(columns=["breadth_ma20", "breadth_ma60"])

    big = pd.concat(frames, ignore_index=True).drop_duplicates(
        subset=["trade_date", "code"], keep="last"
    )
    close = big.pivot(index="trade_date", columns="code", values="adj_close").sort_index().astype(float)
    ma20 = close.rolling(window=20, min_periods=20).mean()
    ma60 = close.rolling(window=60, min_periods=60).mean()

    valid20 = close.notna() & ma20.notna()
    valid60 = close.notna() & ma60.notna()

    raw_b20 = ((close > ma20) & valid20).sum(axis=1) / valid20.sum(axis=1).replace(0, np.nan)
    raw_b60 = ((close > ma60) & valid60).sum(axis=1) / valid60.sum(axis=1).replace(0, np.nan)

    span = max(1, int(ema_span))
    b20 = raw_b20.ewm(span=span, min_periods=1, adjust=False).mean() if span > 1 else raw_b20
    b60 = raw_b60.ewm(span=span, min_periods=1, adjust=False).mean() if span > 1 else raw_b60
    return pd.DataFrame({"breadth_ma20": b20, "breadth_ma60": b60})


def compute_continuous_regime_score(
    *,
    close: float,
    ma20: float,
    ma60: float,
    ma20_slope5: float,
    ret_10d: float,
    ret_20d: float,
    breadth_ma20: float | None = None,
    breadth_ma60: float | None = None,
    vol_ratio_20_120: float = 1.0,
) -> tuple[float, float, float]:
    """Return (continuous_score, index_trend_score, breadth_score) all in [0, 1]."""
    c_vs_ma20 = ((close / ma20) - 1.0) if ma20 > 0.0 else 0.0
    ma20_vs_ma60 = ((ma20 / ma60) - 1.0) if ma60 > 0.0 else 0.0

    s_c20 = _clamp((c_vs_ma20 + 0.04) / 0.08)
    s_2060 = _clamp((ma20_vs_ma60 + 0.05) / 0.10)
    s_slope = _clamp((ma20_slope5 + 0.015) / 0.03)
    index_trend = 0.45 * s_c20 + 0.35 * s_2060 + 0.20 * s_slope

    if breadth_ma20 is not None and math.isfinite(breadth_ma20):
        b20_sc = _clamp((breadth_ma20 - 0.15) / 0.65)
        if breadth_ma60 is not None and math.isfinite(breadth_ma60):
            b60_sc = _clamp((breadth_ma60 - 0.15) / 0.65)
            breadth_sc = 0.45 * b20_sc + 0.55 * b60_sc
        else:
            breadth_sc = b20_sc
        raw_score = 0.45 * index_trend + 0.55 * breadth_sc
    else:
        breadth_sc = index_trend
        raw_score = index_trend

    # Gentle volatility damper only during volatility spikes (> 1.4x 120d median vol)
    damper = 1.0
    if vol_ratio_20_120 > 1.4:
        damper = _clamp(1.0 - 0.25 * ((vol_ratio_20_120 - 1.4) / 1.0), 0.75, 1.0)

    return _clamp(raw_score * damper), index_trend, breadth_sc


def evaluate_market_regime(
    benchmark_df: pd.DataFrame,
    profile: RiskProfile,
    benchmark_code: str = "SH000300",
    *,
    breadth_ma20: float | None = None,
    breadth_ma60: float | None = None,
    enable_continuous: bool = True,
) -> RegimeStatus:
    """Classify A-share market regime with continuous breadth + index trend exposure."""
    if benchmark_df is None or benchmark_df.empty:
        regime = MarketRegime.NEUTRAL
        max_exp = float(profile.regime_exposure.get(regime.value, 0.70))
        buy_th = float(profile.regime_buy_threshold.get(regime.value, 64.0))
        return RegimeStatus(
            trade_date="",
            benchmark_code=benchmark_code,
            regime=regime,
            close=0.0,
            ma20=0.0,
            ma60=0.0,
            ret_10d=0.0,
            ret_20d=0.0,
            max_total_exposure=max_exp,
            buy_threshold=buy_th,
            summary=f"基准 {benchmark_code} 暂无有效行情，默认按震荡市处理（总仓上限 {max_exp:.0%}）",
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            continuous_score=0.5,
        )

    df = benchmark_df
    needs_compute = not all(col in df.columns for col in _REQUIRED_BENCH_COLS)
    if not needs_compute and len(df) >= 60 and pd.isna(df["ma60"].iloc[-1]):
        needs_compute = True
    if needs_compute:
        df = compute_indicators(df)

    last = df.iloc[-1]
    trade_date = str(last.get("trade_date", ""))
    close = _safe_float(last.get("adj_close"), _safe_float(last.get("raw_close"), 0.0))
    raw_ma20 = last.get("ma20")
    raw_ma60 = last.get("ma60")
    raw_slope5 = last.get("ma20_slope5")

    ma20 = _safe_float(raw_ma20, close)
    ma60 = _safe_float(raw_ma60, close)
    ma20_slope5 = _safe_float(raw_slope5, 0.0)
    ret_10d = _safe_float(last.get("ret_10d"), 0.0)
    ret_20d = _safe_float(last.get("ret_20d"), 0.0)

    indicators_ready = (
        raw_ma20 is not None
        and raw_ma60 is not None
        and not pd.isna(raw_ma20)
        and not pd.isna(raw_ma60)
    )

    if not indicators_ready:
        regime = MarketRegime.NEUTRAL
        max_exp = float(profile.regime_exposure.get(regime.value, 0.70))
        buy_th = float(profile.regime_buy_threshold.get(regime.value, 64.0))
        return RegimeStatus(
            trade_date=trade_date,
            benchmark_code=benchmark_code,
            regime=regime,
            close=round(close, 4),
            ma20=round(ma20, 4),
            ma60=round(ma60, 4),
            ret_10d=round(ret_10d, 6),
            ret_20d=round(ret_20d, 6),
            max_total_exposure=max_exp,
            buy_threshold=buy_th,
            summary=(
                f"基准 {benchmark_code} 历史样本不足({len(df)}日)，"
                f"默认按震荡市处理，总仓上限 {max_exp:.0%}，买入阈值 {buy_th:.0f}"
            ),
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            continuous_score=0.5,
        )

    # Realized 20d vs 120d median vol ratio
    vol_ratio = 1.0
    if "ret_1d" in df.columns and len(df) >= 60:
        r1 = pd.to_numeric(df["ret_1d"], errors="coerce")
        v20 = r1.rolling(window=20, min_periods=15).std()
        v20_med = v20.rolling(window=120, min_periods=40).median()
        if pd.notna(v20.iloc[-1]) and pd.notna(v20_med.iloc[-1]) and float(v20_med.iloc[-1]) > 1e-9:
            vol_ratio = float(v20.iloc[-1]) / float(v20_med.iloc[-1])

    is_bear_align = (close < ma20) and (ma20 < ma60)
    breadth_crash_ok = (breadth_ma20 is None) or (breadth_ma20 < 0.16)
    is_crash = is_bear_align and (ret_10d < -0.07 or ret_20d < -0.12) and breadth_crash_ok

    if enable_continuous:
        cont_score, _, _ = compute_continuous_regime_score(
            close=close,
            ma20=ma20,
            ma60=ma60,
            ma20_slope5=ma20_slope5,
            ret_10d=ret_10d,
            ret_20d=ret_20d,
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            vol_ratio_20_120=vol_ratio,
        )
        min_exp = float(getattr(profile, "min_exposure", profile.regime_exposure.get("BEAR", 0.25)))
        max_exp_cap = float(getattr(profile, "max_exposure", profile.regime_exposure.get("BULL", 1.00)))
        if is_crash:
            regime = MarketRegime.CRASH
            max_exp = float(profile.regime_exposure.get(MarketRegime.CRASH.value, min_exp))
        else:
            max_exp = round(min_exp + cont_score * max(0.0, max_exp_cap - min_exp), 4)
            if cont_score >= 0.65:
                regime = MarketRegime.BULL
            elif cont_score >= 0.35:
                regime = MarketRegime.NEUTRAL
            else:
                regime = MarketRegime.BEAR

        bull_th = float(profile.regime_buy_threshold.get(MarketRegime.BULL.value, 60.0))
        bear_th = float(profile.regime_buy_threshold.get(MarketRegime.BEAR.value, 70.0))
        if regime == MarketRegime.CRASH:
            buy_th = float(profile.regime_buy_threshold.get(MarketRegime.CRASH.value, 999.0))
        else:
            buy_th = round(bear_th - cont_score * max(0.0, bear_th - bull_th), 1)
    else:
        cont_score = 0.5
        if is_crash:
            regime = MarketRegime.CRASH
        elif is_bear_align:
            regime = MarketRegime.BEAR
            cont_score = 0.25
        elif (close > ma20) and (ma20 > ma60) and (ma20_slope5 >= 0.0):
            regime = MarketRegime.BULL
            cont_score = 0.85
        else:
            regime = MarketRegime.NEUTRAL
            cont_score = 0.50
        max_exp = float(profile.regime_exposure.get(regime.value, 0.70))
        buy_th = float(profile.regime_buy_threshold.get(regime.value, 64.0))

    b_tag = (
        f" · MA20宽度 {breadth_ma20:.0%}"
        + (f"/MA60 {breadth_ma60:.0%}" if breadth_ma60 is not None else "")
        if breadth_ma20 is not None
        else ""
    )

    if regime == MarketRegime.BULL:
        summary = (
            f"偏多格局：{benchmark_code} 连续择时得分 {cont_score:.2f}（20日 {ret_20d:+.1%}{b_tag}），"
            f"A股仓位上限 {max_exp:.0%}，买入阈值 {buy_th:.0f}"
        )
    elif regime == MarketRegime.BEAR:
        summary = (
            f"偏空格局：{benchmark_code} 连续择时得分 {cont_score:.2f}（20日 {ret_20d:+.1%}{b_tag}），"
            f"收缩A股上限至 {max_exp:.0%}（可由避险ETF承接），买入阈值 {buy_th:.0f}"
        )
    elif regime == MarketRegime.CRASH:
        summary = (
            f"极端下跌：{benchmark_code} 空头急跌（10日 {ret_10d:+.1%} / 20日 {ret_20d:+.1%}{b_tag}），"
            f"暂停A股新开仓，A股上限 {max_exp:.0%}"
        )
    else:
        summary = (
            f"震荡轮动：{benchmark_code} 连续择时得分 {cont_score:.2f}（20日 {ret_20d:+.1%}{b_tag}），"
            f"A股仓位上限 {max_exp:.0%}，买入阈值 {buy_th:.0f}"
        )

    return RegimeStatus(
        trade_date=trade_date,
        benchmark_code=benchmark_code,
        regime=regime,
        close=round(close, 4),
        ma20=round(ma20, 4),
        ma60=round(ma60, 4),
        ret_10d=round(ret_10d, 6),
        ret_20d=round(ret_20d, 6),
        max_total_exposure=max_exp,
        buy_threshold=buy_th,
        summary=summary,
        breadth_ma20=round(breadth_ma20, 4) if breadth_ma20 is not None else None,
        breadth_ma60=round(breadth_ma60, 4) if breadth_ma60 is not None else None,
        continuous_score=round(cont_score, 4),
    )


def evaluate_style_regimes(
    benchmark_dfs: dict[str, pd.DataFrame],
    profile: RiskProfile,
    primary_benchmark: str = "SH000300",
    style_weights: dict[str, float] | None = None,
    *,
    breadth_ma20: float | None = None,
    breadth_ma60: float | None = None,
    enable_continuous: bool = True,
) -> tuple[RegimeStatus, dict[str, RegimeStatus]]:
    """Evaluate multi-style benchmark regimes and blend continuous exposure."""
    style_regimes: dict[str, RegimeStatus] = {}
    for code, df in (benchmark_dfs or {}).items():
        if code != primary_benchmark and (df is None or df.empty):
            continue
        style_regimes[code] = evaluate_market_regime(
            benchmark_df=df,
            profile=profile,
            benchmark_code=code,
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            enable_continuous=enable_continuous,
        )

    if primary_benchmark not in style_regimes:
        style_regimes[primary_benchmark] = evaluate_market_regime(
            benchmark_df=pd.DataFrame(),
            profile=profile,
            benchmark_code=primary_benchmark,
            breadth_ma20=breadth_ma20,
            breadth_ma60=breadth_ma60,
            enable_continuous=enable_continuous,
        )

    primary_regime = style_regimes[primary_benchmark]

    blended_exp = primary_regime.max_total_exposure
    blended_cont = primary_regime.continuous_score if primary_regime.continuous_score is not None else 0.5
    if style_weights:
        weighted_pairs = [
            (style_regimes[k].max_total_exposure, style_regimes[k].continuous_score or 0.5, float(w))
            for k, w in style_weights.items()
            if k in style_regimes and _safe_float(w, 0.0) > 0.0
        ]
        w_sum = sum(w for _, _, w in weighted_pairs)
        if w_sum > 0.0:
            blended_exp = sum(exp * w for exp, _, w in weighted_pairs) / w_sum
            blended_cont = sum(cs * w for _, cs, w in weighted_pairs) / w_sum
        elif style_regimes:
            blended_exp = sum(r.max_total_exposure for r in style_regimes.values()) / len(style_regimes)
    elif style_regimes:
        blended_exp = sum(r.max_total_exposure for r in style_regimes.values()) / len(style_regimes)

    style_tags = " | ".join(
        f"{code}: {status.regime.value}" for code, status in style_regimes.items()
    )
    composite_summary = (
        f"{primary_regime.summary} [{style_tags}]" if style_tags else primary_regime.summary
    )
    composite_regime = primary_regime.model_copy(
        update={
            "max_total_exposure": round(blended_exp, 4),
            "continuous_score": round(blended_cont, 4),
            "summary": composite_summary,
        }
    )
    return composite_regime, style_regimes
