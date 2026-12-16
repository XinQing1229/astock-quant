"""Exhaustive contract tests across all registered factors in FACTOR_REGISTRY and FactorExpressionCache."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.strategy.factors import (
    FACTOR_REGISTRY,
    FactorInputs,
    normalize_cross_section_panel,
    normalize_cross_section_panels_batch,
)
from astock_quant.strategy.factors.cache import FactorCacheKey, FactorExpressionCache


def _make_factor_inputs(
    n_days: int = 140,
    n_symbols: int = 12,
    *,
    seed: int = 2026,
    shock_after: int | None = None,
) -> FactorInputs:
    rng = np.random.default_rng(seed)
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=n_days)]
    codes = [f"SH60{i:04d}" for i in range(n_symbols)]

    close_mat = np.empty((n_days, n_symbols), dtype=float)
    open_mat = np.empty((n_days, n_symbols), dtype=float)
    high_mat = np.empty((n_days, n_symbols), dtype=float)
    low_mat = np.empty((n_days, n_symbols), dtype=float)
    vol_mat = np.empty((n_days, n_symbols), dtype=float)
    amt_mat = np.empty((n_days, n_symbols), dtype=float)

    for j in range(n_symbols):
        rets = 0.0004 * ((j % 5) - 2) + 0.015 * rng.standard_normal(n_days)
        c = (10.0 + j * 3.0) * np.cumprod(1.0 + rets)
        o = np.roll(c, 1) * (1.0 + 0.003 * rng.standard_normal(n_days))
        o[0] = 10.0 + j * 3.0
        h = np.maximum(o, c) * (1.0 + np.abs(0.008 * rng.standard_normal(n_days)))
        l = np.minimum(o, c) * (1.0 - np.abs(0.008 * rng.standard_normal(n_days)))
        v = 50000.0 + rng.uniform(10000.0, 200000.0, size=n_days)
        a = v * c * 100.0
        close_mat[:, j] = c
        open_mat[:, j] = o
        high_mat[:, j] = h
        low_mat[:, j] = l
        vol_mat[:, j] = v
        amt_mat[:, j] = a

    bench_ret_arr = 0.0003 + 0.01 * rng.standard_normal(n_days)

    # Synthetic PIT fundamentals (pe_ttm, pb, roe, revenue_yoy, net_profit_yoy, market_cap, etc.)
    fund_keys = [
        "pe_ttm",
        "pb",
        "roe",
        "revenue_yoy",
        "net_profit_yoy",
        "gross_margin",
        "debt_to_assets",
        "ocf_to_np",
        "market_cap",
        "ep_ttm",
        "bp",
    ]
    fundamentals: dict[str, pd.DataFrame] = {}
    for fk in fund_keys:
        base_vals = rng.uniform(5.0, 40.0, size=(1, n_symbols))
        drift = rng.normal(0.0, 0.01, size=(n_days, n_symbols))
        mat = np.maximum(0.1, base_vals * np.cumprod(1.0 + drift, axis=0))
        fundamentals[fk] = pd.DataFrame(mat, index=dates, columns=codes)

    if shock_after is not None and 0 < shock_after < n_days:
        # Radically mutate all data from shock_after onwards to catch any lookahead leakage
        close_mat[shock_after:, :] *= 3.5
        open_mat[shock_after:, :] *= 3.4
        high_mat[shock_after:, :] *= 3.8
        low_mat[shock_after:, :] *= 3.1
        vol_mat[shock_after:, :] *= 10.0
        amt_mat[shock_after:, :] *= 35.0
        bench_ret_arr[shock_after:] = -0.09
        for fk in fund_keys:
            fundamentals[fk].iloc[shock_after:, :] *= 5.0

    open_df = pd.DataFrame(open_mat, index=dates, columns=codes)
    high_df = pd.DataFrame(high_mat, index=dates, columns=codes)
    low_df = pd.DataFrame(low_mat, index=dates, columns=codes)
    close_df = pd.DataFrame(close_mat, index=dates, columns=codes)
    tp_df = (high_df + low_df + close_df) / 3.0
    vol_df = pd.DataFrame(vol_mat, index=dates, columns=codes)
    amt_df = pd.DataFrame(amt_mat, index=dates, columns=codes)
    ret1_df = close_df.pct_change()
    bench_ret = pd.Series(bench_ret_arr, index=dates)

    return FactorInputs(
        open_=open_df,
        high=high_df,
        low=low_df,
        close=close_df,
        typical_price=tp_df,
        volume=vol_df,
        amount=amt_df,
        ret1=ret1_df,
        bench_ret1=bench_ret,
        fundamentals=fundamentals,
    )


def _slice_factor_inputs(inputs: FactorInputs, end_idx: int) -> FactorInputs:
    return FactorInputs(
        open_=inputs.open_.iloc[:end_idx].copy(),
        high=inputs.high.iloc[:end_idx].copy(),
        low=inputs.low.iloc[:end_idx].copy(),
        close=inputs.close.iloc[:end_idx].copy(),
        typical_price=inputs.typical_price.iloc[:end_idx].copy(),
        volume=inputs.volume.iloc[:end_idx].copy(),
        amount=inputs.amount.iloc[:end_idx].copy(),
        ret1=inputs.ret1.iloc[:end_idx].copy(),
        bench_ret1=inputs.bench_ret1.iloc[:end_idx].copy() if inputs.bench_ret1 is not None else None,
        fundamentals={k: v.iloc[:end_idx].copy() for k, v in (inputs.fundamentals or {}).items()},
    )


def test_all_registered_factors_strict_zero_lookahead() -> None:
    """Every single registered factor must be strictly causal: truncating or shocking future bars cannot alter history."""
    specs = FACTOR_REGISTRY.list_specs()
    assert len(specs) >= 30, f"Expected full factor zoo, got only {len(specs)} factors"

    cutoff = 110
    full_inputs = _make_factor_inputs(n_days=140, n_symbols=12, seed=42)
    trunc_inputs = _slice_factor_inputs(full_inputs, cutoff)
    shocked_inputs = _make_factor_inputs(n_days=140, n_symbols=12, seed=42, shock_after=cutoff)

    leaked: list[str] = []
    for spec in specs:
        full_out = spec.compute_fn(full_inputs)
        trunc_out = spec.compute_fn(trunc_inputs)
        shock_out = spec.compute_fn(shocked_inputs)

        assert isinstance(full_out, pd.DataFrame), f"{spec.name} did not return DataFrame"
        assert list(full_out.columns) == list(full_inputs.close.columns), f"{spec.name} column mismatch"

        a = full_out.iloc[:cutoff].to_numpy(dtype=float)
        b = trunc_out.to_numpy(dtype=float)
        c = shock_out.iloc[:cutoff].to_numpy(dtype=float)

        if not (np.allclose(a, b, rtol=1e-9, atol=1e-9, equal_nan=True) and np.allclose(a, c, rtol=1e-9, atol=1e-9, equal_nan=True)):
            leaked.append(spec.name)

    assert leaked == [], f"Lookahead leakage detected in factors: {leaked}"


def test_all_registered_factors_dirty_data_and_short_history_robustness() -> None:
    """All registered factors must survive suspensions, flat limit days, NaN holes, new listings, and 3-day history without inf."""
    specs = FACTOR_REGISTRY.list_specs()
    dirty = _make_factor_inputs(n_days=100, n_symbols=10, seed=99)

    # Inject realistic A-share pathologies:
    # 1. Symbol 0: 15-day suspension (volume=0, amount=0, flat price)
    dirty.volume.iloc[40:55, 0] = 0.0
    dirty.amount.iloc[40:55, 0] = 0.0
    flat_px = float(dirty.close.iloc[39, 0])
    dirty.open_.iloc[40:55, 0] = flat_px
    dirty.high.iloc[40:55, 0] = flat_px
    dirty.low.iloc[40:55, 0] = flat_px
    dirty.close.iloc[40:55, 0] = flat_px
    dirty.typical_price.iloc[40:55, 0] = flat_px
    dirty.ret1.iloc[40:55, 0] = 0.0

    # 2. Symbol 1: flat one-word limit-up days (high == low == open == close)
    for t in range(60, 66):
        px = float(dirty.close.iloc[t - 1, 1]) * 1.10
        dirty.open_.iloc[t, 1] = px
        dirty.high.iloc[t, 1] = px
        dirty.low.iloc[t, 1] = px
        dirty.close.iloc[t, 1] = px
        dirty.typical_price.iloc[t, 1] = px
        dirty.ret1.iloc[t, 1] = 0.10

    # 3. Symbol 2: scattered NaN holes
    dirty.close.iloc[25:28, 2] = np.nan
    dirty.volume.iloc[25:28, 2] = np.nan
    dirty.amount.iloc[25:28, 2] = np.nan
    dirty.ret1.iloc[25:29, 2] = np.nan

    # 4. Symbol 3: newly listed stock (first 80 days all NaN)
    dirty.open_.iloc[:80, 3] = np.nan
    dirty.high.iloc[:80, 3] = np.nan
    dirty.low.iloc[:80, 3] = np.nan
    dirty.close.iloc[:80, 3] = np.nan
    dirty.typical_price.iloc[:80, 3] = np.nan
    dirty.volume.iloc[:80, 3] = np.nan
    dirty.amount.iloc[:80, 3] = np.nan
    dirty.ret1.iloc[:81, 3] = np.nan

    short_inputs = _slice_factor_inputs(dirty, 3)

    inf_factors: list[str] = []
    for spec in specs:
        out_dirty = spec.compute_fn(dirty)
        assert out_dirty.shape == dirty.close.shape, f"{spec.name} shape mismatch on dirty inputs"
        arr = out_dirty.to_numpy(dtype=float)
        if np.isinf(arr).any():
            inf_factors.append(f"{spec.name}(dirty)")

        out_short = spec.compute_fn(short_inputs)
        assert out_short.shape == short_inputs.close.shape, f"{spec.name} shape mismatch on 3-bar inputs"
        arr_s = out_short.to_numpy(dtype=float)
        if np.isinf(arr_s).any():
            inf_factors.append(f"{spec.name}(short)")

    assert inf_factors == [], f"Non-finite (+/-inf) outputs detected in factors: {inf_factors}"


def test_cross_section_normalization_causality_and_batch_parity() -> None:
    """Batch cross-sectional normalization must match single-panel normalization and preserve strict causality."""
    inputs = _make_factor_inputs(n_days=90, n_symbols=12, seed=77)
    specs = FACTOR_REGISTRY.list_specs()[:6]
    panels = {s.name: s.compute_fn(inputs) for s in specs}

    valid_mask = inputs.close.notna()
    log_mv = np.log(inputs.fundamentals["market_cap"])
    log_adv = np.log(inputs.amount.rolling(20, min_periods=5).mean().clip(lower=1.0))
    industry_map = {code: f"IND_{i % 3}" for i, code in enumerate(inputs.close.columns)}

    single_results = {
        name: normalize_cross_section_panel(
            df,
            valid_mask=valid_mask,
            log_float_mv=log_mv,
            log_adv20=log_adv,
            industry_map=industry_map,
            neutralize_strength=0.7,
            min_cross_section=6,
        )
        for name, df in panels.items()
    }
    batch_results = normalize_cross_section_panels_batch(
        panels,
        valid_mask=valid_mask,
        log_float_mv=log_mv,
        log_adv20=log_adv,
        industry_map=industry_map,
        neutralize_strength=0.7,
        min_cross_section=6,
    )

    assert set(batch_results.keys()) == set(single_results.keys())
    for name in panels:
        a = single_results[name].to_numpy(dtype=float)
        b = batch_results[name].to_numpy(dtype=float)
        assert np.allclose(a, b, rtol=1e-7, atol=1e-7, equal_nan=True), f"Batch parity mismatch for {name}"
        assert not np.isinf(b).any()

    # Causality of normalization: shocking rows >= 70 must not change rows < 70
    cutoff = 70
    shocked_panels = {}
    for name, df in panels.items():
        s_df = df.copy()
        s_df.iloc[cutoff:, :] = s_df.iloc[cutoff:, :] * 100.0 + 999.0
        shocked_panels[name] = s_df

    shocked_batch = normalize_cross_section_panels_batch(
        shocked_panels,
        valid_mask=valid_mask,
        log_float_mv=log_mv,
        log_adv20=log_adv,
        industry_map=industry_map,
        neutralize_strength=0.7,
        min_cross_section=6,
    )
    for name in panels:
        a = batch_results[name].iloc[:cutoff].to_numpy(dtype=float)
        b = shocked_batch[name].iloc[:cutoff].to_numpy(dtype=float)
        assert np.allclose(a, b, rtol=1e-9, atol=1e-9, equal_nan=True), f"Normalization lookahead in {name}"


def test_factor_expression_cache_roundtrip_invalidation_corruption_and_eviction(tmp_path: Path) -> None:
    """Verify FactorExpressionCache hit/miss, stale revision pruning, corrupt file recovery, and LRU eviction."""
    cache = FactorExpressionCache(cache_dir=tmp_path / "fcache", max_entries=16)
    key_v1 = FactorCacheKey(
        factor_name="wq_alpha001",
        params_hash="p1",
        universe_hash="u1",
        bars_revision=1,
    )
    calls = 0
    expected = np.array([[1.25, np.nan], [-0.5, 2.0]], dtype=np.float32)

    def _compute() -> np.ndarray:
        nonlocal calls
        calls += 1
        return expected

    # Cold miss -> computes & saves
    arr1 = cache.get_or_compute(key_v1, _compute)
    assert calls == 1
    assert np.allclose(arr1, expected, equal_nan=True)

    # Warm hit -> does not recompute
    arr2 = cache.get_or_compute(key_v1, _compute)
    assert calls == 1
    assert np.allclose(arr2, expected, equal_nan=True)

    # Corrupt file -> gracefully returns None and recomputes
    entry_path = cache._entry_path(key_v1)
    entry_path.write_bytes(b"corrupted-not-a-zip")
    assert cache.load(key_v1) is None
    arr3 = cache.get_or_compute(key_v1, _compute)
    assert calls == 2
    assert np.allclose(arr3, expected, equal_nan=True)

    # Prune stale revisions removes rev=1 while keeping rev=2
    key_v2 = FactorCacheKey(
        factor_name="wq_alpha001",
        params_hash="p1",
        universe_hash="u1",
        bars_revision=2,
    )
    cache.save(key_v2, expected)
    removed = cache.prune_stale(current_bars_revision=2)
    assert removed == 1
    assert cache.load(key_v1) is None
    assert cache.load(key_v2) is not None

    # Eviction keeps file count <= max_entries (16)
    for idx in range(22):
        k = FactorCacheKey(
            factor_name=f"factor_{idx}",
            params_hash="p",
            universe_hash="u",
            bars_revision=2,
        )
        cache.save(k, expected)
    remaining_files = list((tmp_path / "fcache").glob("*.npz"))
    assert len(remaining_files) <= 16
