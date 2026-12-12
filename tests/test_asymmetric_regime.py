from __future__ import annotations

import math

import numpy as np
import pandas as pd

from astock_quant.backtest.engine import _build_bench_arrays, _prepare_indicator_df
from astock_quant.config import RiskProfile
from astock_quant.models import MarketRegime
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.regime import (
    compute_continuous_regime_score,
    compute_market_breadth_series,
    evaluate_market_regime,
    resolve_continuous_regime_state,
)


def _make_profile(min_exposure: float = 0.45) -> RiskProfile:
    return RiskProfile(
        label="激进型",
        max_single_weight=0.25,
        min_exposure=min_exposure,
        max_exposure=1.0,
        target_annual_vol=0.24,
        hard_stop_pct=0.28,
        hard_stop_min_pct=0.22,
        hard_stop_atr_mult=6.5,
        trailing_activate_pct=0.35,
        trailing_drawdown_pct=0.18,
        trailing_min_pct=0.12,
        trailing_atr_mult=4.5,
        regime_exposure={"BULL": 1.0, "NEUTRAL": 0.80, "BEAR": min_exposure, "CRASH": 0.15},
        regime_buy_threshold={"BULL": 60.0, "NEUTRAL": 64.0, "BEAR": 70.0, "CRASH": 999.0},
    )


def _make_bars(closes: list[float]) -> pd.DataFrame:
    dates = pd.bdate_range("2022-01-03", periods=len(closes)).strftime("%Y-%m-%d").tolist()
    arr = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": arr,
            "raw_high": arr * 1.01,
            "raw_low": arr * 0.99,
            "raw_close": arr,
            "adj_open": arr,
            "adj_high": arr * 1.01,
            "adj_low": arr * 0.99,
            "adj_close": arr,
            "volume": np.full(len(closes), 1_000_000.0),
            "amount": arr * 1_000_000.0,
        }
    )


def test_downside_only_vol_damper_does_not_penalize_upside_surge() -> None:
    sym_score, _, _ = compute_continuous_regime_score(
        close=110.0,
        ma20=102.0,
        ma60=98.0,
        ma20_slope5=0.02,
        ret_10d=0.08,
        ret_20d=0.12,
        breadth_ma20=0.80,
        breadth_ma60=0.70,
        vol_ratio_20_120=2.4,
        downside_vol_damper_only=False,
    )
    asym_score, _, _ = compute_continuous_regime_score(
        close=110.0,
        ma20=102.0,
        ma60=98.0,
        ma20_slope5=0.02,
        ret_10d=0.08,
        ret_20d=0.12,
        breadth_ma20=0.80,
        breadth_ma60=0.70,
        vol_ratio_20_120=2.4,
        downside_vol_damper_only=True,
    )
    assert asym_score > sym_score
    assert asym_score > 0.90

    # Downside high volatility must still be dampened identically
    down_sym, _, _ = compute_continuous_regime_score(
        close=90.0,
        ma20=98.0,
        ma60=102.0,
        ma20_slope5=-0.01,
        ret_10d=-0.05,
        ret_20d=-0.08,
        breadth_ma20=0.25,
        breadth_ma60=0.30,
        vol_ratio_20_120=2.2,
        downside_vol_damper_only=False,
    )
    down_asym, _, _ = compute_continuous_regime_score(
        close=90.0,
        ma20=98.0,
        ma60=102.0,
        ma20_slope5=-0.01,
        ret_10d=-0.05,
        ret_20d=-0.08,
        breadth_ma20=0.25,
        breadth_ma60=0.30,
        vol_ratio_20_120=2.2,
        downside_vol_damper_only=True,
    )
    assert math.isclose(down_sym, down_asym, rel_tol=1e-9, abs_tol=1e-9)


def test_deep_bear_unlocks_lower_exposure_and_fast_recovery_releases_it() -> None:
    # Deep bear: close < ma120, ma60 < ma120 < ma250, breadth_ma60 < 0.30, ret_20d < 0, ma20_slope5 <= 0
    reg_base, exp_base, _, _, deep_base, _ = resolve_continuous_regime_state(
        close=80.0,
        ma20=84.0,
        ma60=90.0,
        ma120=100.0,
        ma250=110.0,
        ma20_slope5=-0.01,
        ret_5d=-0.02,
        ret_10d=-0.04,
        ret_20d=-0.06,
        min_exposure=0.45,
        max_exposure=1.0,
        bull_buy_threshold=60.0,
        bear_buy_threshold=70.0,
        crash_exposure=0.15,
        crash_buy_threshold=999.0,
        breadth_ma20=0.20,
        breadth_ma60=0.20,
        enable_asymmetric=False,
    )
    reg_asym, exp_asym, _, _, deep_asym, fast_asym = resolve_continuous_regime_state(
        close=80.0,
        ma20=84.0,
        ma60=90.0,
        ma120=100.0,
        ma250=110.0,
        ma20_slope5=-0.01,
        ret_5d=-0.02,
        ret_10d=-0.04,
        ret_20d=-0.06,
        min_exposure=0.45,
        max_exposure=1.0,
        bull_buy_threshold=60.0,
        bear_buy_threshold=70.0,
        crash_exposure=0.15,
        crash_buy_threshold=999.0,
        breadth_ma20=0.20,
        breadth_ma60=0.20,
        enable_asymmetric=True,
        deep_bear_min_exposure=0.25,
    )
    assert not deep_base
    assert deep_asym
    assert not fast_asym
    assert reg_base == MarketRegime.BEAR
    assert reg_asym == MarketRegime.BEAR
    assert exp_asym < exp_base
    assert exp_asym < 0.35

    # Fast right-side V-rebound: close > ma20 and ret_5d > +4% unlocks immediately even if ma60 < ma120 < ma250
    reg_fast, exp_fast, _, sc_fast, deep_fast, is_fast = resolve_continuous_regime_state(
        close=86.0,
        ma20=83.0,
        ma60=90.0,
        ma120=100.0,
        ma250=110.0,
        ma20_slope5=-0.005,
        ret_5d=0.06,
        ret_10d=0.04,
        ret_20d=-0.02,
        min_exposure=0.45,
        max_exposure=1.0,
        bull_buy_threshold=60.0,
        bear_buy_threshold=70.0,
        crash_exposure=0.15,
        crash_buy_threshold=999.0,
        breadth_ma20=0.55,
        breadth_ma60=0.25,
        breadth_ma20_chg5=0.28,
        enable_asymmetric=True,
        deep_bear_min_exposure=0.25,
    )
    assert not deep_fast
    assert is_fast
    assert sc_fast >= 0.50
    assert reg_fast in (MarketRegime.NEUTRAL, MarketRegime.BULL)
    assert exp_fast >= 0.72


def test_long_mas_and_breadth_chg5_zero_lookahead_and_live_backtest_parity() -> None:
    # 300-day series: 240 days bear downtrend, then 60 days sharp rebound
    down = np.linspace(120.0, 75.0, 240).tolist()
    up = np.linspace(75.5, 105.0, 60).tolist()
    full_df = _make_bars(down + up)
    trunc_df = full_df.iloc[:240].copy()

    ind_full = compute_indicators(full_df)
    ind_trunc = compute_indicators(trunc_df)
    assert math.isclose(float(ind_full["ma120"].iloc[239]), float(ind_trunc["ma120"].iloc[239]), rel_tol=1e-12)
    assert pd.isna(ind_full["ma250"].iloc[239])
    assert pd.notna(ind_full["ma250"].iloc[249])

    # Breadth zero lookahead
    b_full = compute_market_breadth_series({"SH600000": full_df}, ["SH600000"], ema_span=3)
    b_trunc = compute_market_breadth_series({"SH600000": trunc_df}, ["SH600000"], ema_span=3)
    dt_check = full_df["trade_date"].iloc[239]
    assert math.isclose(
        float(b_full.loc[dt_check, "breadth_ma20_chg5"]),
        float(b_trunc.loc[dt_check, "breadth_ma20_chg5"]),
        rel_tol=1e-12,
        abs_tol=1e-12,
    )

    # Exact live vs backtest parity on day 260 (deep bear or rebound)
    profile = _make_profile(min_exposure=0.45)
    for idx in (239, 255, 290):
        sub = full_df.iloc[: idx + 1].copy()
        live = evaluate_market_regime(
            sub,
            profile,
            benchmark_code="SH000300",
            breadth_ma20=0.22 if idx < 250 else 0.72,
            breadth_ma60=0.20 if idx < 250 else 0.55,
            breadth_ma20_chg5=-0.05 if idx < 250 else 0.25,
            enable_continuous=True,
            enable_asymmetric=True,
            deep_bear_min_exposure=0.25,
        )
        bench_ind = _prepare_indicator_df(full_df)
        bm_arr = _build_bench_arrays(bench_ind, bench_ind["trade_date"].tolist())
        m120_raw = float(bm_arr.ma120[idx])
        m250_raw = float(bm_arr.ma250[idx])
        bt_reg, bt_exp, bt_buy, bt_sc, _, _ = resolve_continuous_regime_state(
            close=float(bm_arr.close[idx]),
            ma20=float(bm_arr.ma20[idx]),
            ma60=float(bm_arr.ma60[idx]),
            ma20_slope5=float(bm_arr.ma20_slope5[idx]),
            ret_10d=float(bm_arr.ret_10d[idx]),
            ret_20d=float(bm_arr.ret_20d[idx]),
            min_exposure=profile.min_exposure,
            max_exposure=profile.max_exposure,
            bull_buy_threshold=profile.regime_buy_threshold["BULL"],
            bear_buy_threshold=profile.regime_buy_threshold["BEAR"],
            crash_exposure=profile.regime_exposure["CRASH"],
            crash_buy_threshold=profile.regime_buy_threshold["CRASH"],
            breadth_ma20=0.22 if idx < 250 else 0.72,
            breadth_ma60=0.20 if idx < 250 else 0.55,
            vol_ratio_20_120=float(bm_arr.vol_20d_ratio[idx]),
            ma120=m120_raw if math.isfinite(m120_raw) else None,
            ma250=m250_raw if math.isfinite(m250_raw) else None,
            ret_5d=float(bm_arr.ret_5d[idx]),
            breadth_ma20_chg5=-0.05 if idx < 250 else 0.25,
            enable_asymmetric=True,
            deep_bear_min_exposure=0.25,
        )
        assert live.regime == bt_reg
        assert math.isclose(live.max_total_exposure, bt_exp, rel_tol=1e-9, abs_tol=1e-9)
        assert math.isclose(live.buy_threshold, bt_buy, rel_tol=1e-9, abs_tol=1e-9)
        assert math.isclose(float(live.continuous_score or 0.0), round(bt_sc, 4), rel_tol=1e-9, abs_tol=1e-4)
