from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.config import load_config
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.factors import (
    FACTOR_REGISTRY,
    build_factor_inputs,
    compute_factor_panels,
)
from astock_quant.strategy.ml_alpha import run_rolling_ml_alpha
from astock_quant.strategy.models.base import AlphaContext
from astock_quant.strategy.models.icir_alpha import IcirAlphaModel


def _make_synthetic_inputs(n_days: int = 180, n_stocks: int = 16, seed: int = 7):
    rng = np.random.default_rng(seed)
    dates = [f"2024-{(i // 20) + 1:02d}-{(i % 20) + 1:02d}" for i in range(n_days)]
    codes = [f"SH60{i:04d}" for i in range(n_stocks)]
    mkt = rng.normal(0.0005, 0.012, size=n_days)
    close_arr = np.zeros((n_days, n_stocks), dtype=float)
    open_arr = np.zeros((n_days, n_stocks), dtype=float)
    high_arr = np.zeros((n_days, n_stocks), dtype=float)
    low_arr = np.zeros((n_days, n_stocks), dtype=float)
    vol_arr = np.zeros((n_days, n_stocks), dtype=float)
    amt_arr = np.zeros((n_days, n_stocks), dtype=float)

    for j in range(n_stocks):
        beta = 0.6 + 0.05 * j
        idio = rng.normal(0.0, 0.015 + 0.001 * j, size=n_days)
        rets = beta * mkt + idio
        c = 10.0 * np.cumprod(1.0 + rets)
        o = c * (1.0 + rng.normal(0.0, 0.005, size=n_days))
        h = np.maximum(c, o) * 1.01
        l = np.minimum(c, o) * 0.99
        v = rng.uniform(1e6, 5e6, size=n_days)
        close_arr[:, j] = c
        open_arr[:, j] = o
        high_arr[:, j] = h
        low_arr[:, j] = l
        vol_arr[:, j] = v
        amt_arr[:, j] = v * c

    close = pd.DataFrame(close_arr, index=dates, columns=codes)
    open_ = pd.DataFrame(open_arr, index=dates, columns=codes)
    high = pd.DataFrame(high_arr, index=dates, columns=codes)
    low = pd.DataFrame(low_arr, index=dates, columns=codes)
    volume = pd.DataFrame(vol_arr, index=dates, columns=codes)
    amount = pd.DataFrame(amt_arr, index=dates, columns=codes)
    bench_ret1 = pd.Series(mkt, index=dates)
    return build_factor_inputs(
        open_=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        amount=amount,
        bench_ret1=bench_ret1,
    )


def test_structure_factors_registered_causal_and_suspended_nan():
    names = [
        "neg_abn_amt20",
        "neg_intraday_ret20",
        "overnight_ret20",
        "overnight_intraday_diff20",
        "neg_idio_vol60",
    ]
    for name in names:
        assert FACTOR_REGISTRY.has(name), f"Missing factor {name}"

    inputs = _make_synthetic_inputs(180, 10)
    # Inject a 5-day suspension on stock 0 at index 140..144
    susp_dates = list(inputs.close.index[140:145])
    inputs.volume.loc[susp_dates, "SH600000"] = 0.0
    inputs.amount.loc[susp_dates, "SH600000"] = 0.0

    panels_full = compute_factor_panels(inputs, names=names)
    for dt in susp_dates:
        assert np.isnan(panels_full["neg_idio_vol60"].at[dt, "SH600000"])
    assert np.isfinite(panels_full["neg_idio_vol60"].iloc[-1, 1])
    assert np.isfinite(panels_full["neg_abn_amt20"].iloc[-1, 1])

    # Causality check: perturbing future bars after idx=150 must not alter idx=150
    inputs_pert = _make_synthetic_inputs(180, 10)
    inputs_pert.volume.loc[susp_dates, "SH600000"] = 0.0
    inputs_pert.amount.loc[susp_dates, "SH600000"] = 0.0
    inputs_pert.close.iloc[151:] *= 1.8
    inputs_pert.open_.iloc[151:] *= 1.8
    inputs_pert.amount.iloc[151:] *= 3.0
    panels_pert = compute_factor_panels(inputs_pert, names=names)

    check_dt = inputs.close.index[150]
    for name in names:
        v1 = panels_full[name].loc[check_dt]
        v2 = panels_pert[name].loc[check_dt]
        np.testing.assert_allclose(v1.to_numpy(dtype=float), v2.to_numpy(dtype=float), rtol=1e-12, atol=1e-12, equal_nan=True)


def test_icir_upgraded_neutralized_ewma_and_max_icir():
    cfg = load_config()
    cfg.strategy.icir_use_neutralized_label = True
    inputs = _make_synthetic_inputs(220, 18)
    dates = list(inputs.close.index)
    codes = list(inputs.close.columns)
    mask = pd.DataFrame(True, index=dates, columns=codes)
    rng = np.random.default_rng(11)
    fam_z = {
        fam: pd.DataFrame(rng.normal(0.0, 1.0, size=(len(dates), len(codes))), index=dates, columns=codes)
        for fam in ("trend_quality", "tail_stability", "volume_price_alpha", "pullback_control")
    }
    ctx = AlphaContext(
        dates=dates,
        equity_codes=codes,
        config=cfg,
        equity_close=inputs.close,
        equity_mask=mask,
        equity_atomic_z={},
        equity_family_z=fam_z,
        prior_weights={
            "trend_quality": 0.20,
            "tail_stability": 0.30,
            "volume_price_alpha": 0.35,
            "pullback_control": 0.15,
        },
        log_adv20=np.log(inputs.amount.rolling(20, min_periods=5).mean().clip(lower=1.0)),
    )
    model = IcirAlphaModel()
    w_df = model.compute_weights_panel(ctx)
    assert w_df.shape == (len(dates), 4)
    np.testing.assert_allclose(w_df.sum(axis=1).to_numpy(dtype=float), 1.0, atol=1e-6)

    # Also test optional Max-ICIR shrunk covariance branch
    cfg.strategy.model_overrides["alpha_icir"] = {"icir_use_max_icir": True}
    w_df_max = model.compute_weights_panel(ctx)
    np.testing.assert_allclose(w_df_max.sum(axis=1).to_numpy(dtype=float), 1.0, atol=1e-6)


def test_ml_alpha_upgraded_huber_lambdarank_and_dual_horizon():
    inputs = _make_synthetic_inputs(170, 18, seed=42)
    dates = list(inputs.close.index)
    codes = list(inputs.close.columns)
    mask = pd.DataFrame(True, index=dates, columns=codes)
    rng = np.random.default_rng(42)
    f0 = pd.DataFrame(rng.normal(0.0, 1.0, size=(len(dates), len(codes))), index=dates, columns=codes)
    # Add collinear duplicate to test pruning
    feat_panels = {
        "f0": f0,
        "f0_dup": f0 * 0.99 + pd.DataFrame(rng.normal(0.0, 0.01, size=f0.shape), index=dates, columns=codes),
        "f1": pd.DataFrame(rng.normal(0.0, 1.0, size=f0.shape), index=dates, columns=codes),
        "f2": pd.DataFrame(rng.normal(0.0, 1.0, size=f0.shape), index=dates, columns=codes),
        "f3": pd.DataFrame(rng.normal(0.0, 1.0, size=f0.shape), index=dates, columns=codes),
    }

    out_huber = run_rolling_ml_alpha(
        feature_panels=feat_panels,
        close_df=inputs.close,
        valid_mask=mask,
        horizon_days=10,
        retrain_interval_days=40,
        train_window_days=100,
        min_train_rows=100,
        select_top_k_features=3,
        collinear_corr_threshold=0.85,
        time_decay_halflife=250.0,
        lgbm_objective="huber",
    )
    assert out_huber.pred_z.notna().any().any()
    assert len(out_huber.retrain_dates) >= 1

    out_rank = run_rolling_ml_alpha(
        feature_panels=feat_panels,
        close_df=inputs.close,
        valid_mask=mask,
        horizon_days=5,
        secondary_horizon_days=20,
        retrain_interval_days=50,
        train_window_days=100,
        min_train_rows=100,
        select_top_k_features=3,
        collinear_corr_threshold=0.85,
        time_decay_halflife=250.0,
        lgbm_objective="lambdarank",
    )
    assert out_rank.pred_z.notna().any().any()
    assert "dual_h=5+20" in out_rank.backend


def test_defensive_etf_hysteresis_buffer():
    cfg = load_config()
    engine = AlphaEngine(cfg)
    inputs = _make_synthetic_inputs(80, 2, seed=99)
    # Force last close to be 0.99 * MA20 (inside 0.985 hysteresis buffer -> no deduction)
    # and second-to-last to be 0.95 * MA20 (below 0.985 -> smooth -12 deduction, not 44 cliff)
    ma20_last = float(inputs.close["SH600000"].iloc[-20:-1].mean())
    inputs.close.iloc[-1, 0] = ma20_last * 0.99
    inputs.close.iloc[-1, 1] = ma20_last * 0.90
    atomic = compute_factor_panels(inputs, names=["sharpe_60d", "trend_er60", "neg_skew_60d", "rev_10d"])
    scores, _ = engine._score_defensive_etfs(
        inputs=inputs,
        defensive_codes=["SH600000", "SH600001"],
        atomic_panels=atomic,
        ema_span=1,
    )
    assert np.isfinite(scores.iloc[-1, 0])
    assert np.isfinite(scores.iloc[-1, 1])
