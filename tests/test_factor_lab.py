from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd

from astock_quant.config import load_config
from astock_quant.models import AssetType, WatchlistItem
from astock_quant.research.factor_lab import run_factor_research


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars(code: str, dates: list[str], drift: float, vol: float, seed: int) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    closes = [20.0]
    for _ in range(1, len(dates)):
        closes.append(max(2.0, closes[-1] * (1.0 + drift + rng.normal(0.0, vol))))
    rows = []
    for dt, c in zip(dates, closes):
        rows.append(
            {
                "code": code,
                "trade_date": dt,
                "raw_open": round(c * 0.996, 4),
                "raw_high": round(c * 1.015, 4),
                "raw_low": round(c * 0.985, 4),
                "raw_close": round(c, 4),
                "adj_open": round(c * 0.996, 4),
                "adj_high": round(c * 1.015, 4),
                "adj_low": round(c * 0.985, 4),
                "adj_close": round(c, 4),
                "adj_factor": 1.0,
                "volume": float(100000 + rng.integers(0, 50000)),
                "amount": float(c * 1e7),
                "is_suspended": False,
            }
        )
    return pd.DataFrame(rows)


def test_factor_lab_outputs_rank_ic_corr_and_quantiles() -> None:
    cfg = load_config()
    dates = _biz_dates(date(2024, 1, 2), 140)
    specs = [
        ("SH600001", 0.004, 0.012, 1),
        ("SH600002", 0.002, 0.014, 2),
        ("SZ000001", 0.000, 0.015, 3),
        ("SZ300001", -0.002, 0.018, 4),
        ("SH510300", 0.001, 0.008, 5),
    ]
    items = [
        WatchlistItem(
            code=code,
            name=code,
            asset_type=AssetType.ETF if code.startswith("SH51") else AssetType.STOCK,
            limit_pct=0.20 if code.startswith("SZ300") else 0.10,
        )
        for code, _, _, _ in specs
    ]
    bars_by_code = {
        code: _make_bars(code, dates, drift=drift, vol=vol, seed=seed)
        for code, drift, vol, seed in specs
    }
    bench_df = _make_bars("SH000300", dates, drift=0.0005, vol=0.008, seed=99)

    res_static = run_factor_research(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_dfs={"SH000300": bench_df, "SZ399006": bench_df},
        config=cfg,
        start_date=dates[65],
        end_date=dates[-1],
        scoring_mode="alpha_static",
        include_zoo=True,
    )
    res_pit = run_factor_research(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_dfs={"SH000300": bench_df, "SZ399006": bench_df},
        config=cfg,
        start_date=dates[65],
        end_date=dates[-1],
        scoring_mode="alpha_static_pit",
    )

    assert res_static.scoring_mode == "alpha_static"
    assert res_pit.scoring_mode == "alpha_static_pit"
    assert res_static.symbol_count == 5
    assert res_static.sample_days > 30
    assert len(res_static.factor_metrics) == 5 * 3  # 5 factors x 3 horizons (5, 10, 20)
    assert len(res_static.zoo_metrics) >= 25
    assert "barra_beta60" in res_static.barra_exposures

    # 4x4 factor correlation matrix must be symmetric with 1.0 diagonal
    corr = res_static.factor_correlation
    assert set(corr.keys()) == {
        "trend_quality_score",
        "tail_stability_score",
        "volume_price_score",
        "pullback_score",
    }
    for f1 in corr:
        assert corr[f1][f1] == 1.0
        for f2 in corr:
            assert abs(corr[f1][f2] - corr[f2][f1]) < 1e-4
            assert -1.0 <= corr[f1][f2] <= 1.0

    # Quantile returns populated for horizons 5, 10, 20
    assert 20 in res_static.quantile_returns
    q20 = res_static.quantile_returns[20]
    assert {"Q1_low", "Q2_mid", "Q3_high", "spread_high_minus_low"}.issubset(q20.keys())

    # L0: Long-Only head excess buckets (top_1pct / top_2pct / top_k x 3 horizons) & structured gate
    assert len(res_static.long_only_head) == 3 * 3
    assert {b.bucket for b in res_static.long_only_head} == {"top_1pct", "top_2pct", "top_k"}
    assert res_static.l0_gate is not None
    assert res_static.l0_gate.primary_horizon == 10
    assert res_static.l0_gate.head_bucket_used == "top_k"  # small 5-symbol pool falls back to top_k


def test_long_only_head_buckets_math_and_l0_gate_rules() -> None:
    from astock_quant.models import FactorMetricRow, LongOnlyHeadBucket
    from astock_quant.research.factor_lab import (
        _compute_long_only_head_buckets,
        evaluate_l0_gate,
    )

    # Synthetic 100-stock x 40-day cross section where top 2 stocks earn +3% net and pool averages 0%
    rows = []
    for day_idx in range(40):
        td = f"2025-01-{day_idx + 1:02d}"
        for sym_idx in range(100):
            score = float(100 - sym_idx)
            gross = 0.032 if sym_idx < 2 else -0.00065
            net = gross - 0.002
            rows.append(
                {
                    "trade_date": td,
                    "code": f"SH60{sym_idx:04d}",
                    "total_score": score,
                    "trad_gross_10": gross,
                    "trad_net_10": net,
                    "trad_ok_10": True,
                }
            )
    obs_df = pd.DataFrame(rows)
    buckets = _compute_long_only_head_buckets(
        obs_df,
        score_col="total_score",
        gross_col="trad_gross_10",
        net_col="trad_net_10",
        tradable_col="trad_ok_10",
        horizon=10,
        top_k=8,
    )
    by_name = {b.bucket: b for b in buckets}
    assert by_name["top_1pct"].avg_count == 1.0
    assert by_name["top_2pct"].avg_count == 2.0
    assert by_name["top_k"].avg_count == 8.0
    assert abs(by_name["top_2pct"].excess_net - (by_name["top_2pct"].head_net - by_name["top_2pct"].pool_ew_gross)) < 1e-5
    assert by_name["top_2pct"].excess_net > 0.025
    assert by_name["top_2pct"].excess_win_rate == 1.0

    # 1) EXCELLENT gate
    fm_good = [
        FactorMetricRow(
            factor="total_score",
            horizon=10,
            mean_rank_ic=0.052,
            ic_std=0.08,
            icir=0.65,
            ic_positive_rate=0.72,
            sample_days=200,
            t_stat_nw=3.8,
            icir_nw=0.58,
            valid_cross_section_days=200,
            neutralized_mean_rank_ic=0.031,
            neutralized_t_stat_nw=2.6,
        )
    ]
    head_good = [
        LongOnlyHeadBucket(
            bucket="top_2pct",
            horizon=10,
            avg_count=20.0,
            sample_days=200,
            pool_ew_gross=0.002,
            head_gross=0.009,
            head_net=0.0065,
            excess_gross=0.007,
            excess_net=0.0045,
            excess_ann=0.1134,
            t_stat_nw=2.9,
            excess_win_rate=0.61,
        )
    ]
    g_exc = evaluate_l0_gate(
        fm_good,
        head_good,
        primary_horizon=10,
        data_audit_error_count=0,
        avg_cross_section=1000.0,
    )
    assert g_exc.passed is True
    assert g_exc.tier == "EXCELLENT"
    assert g_exc.head_bucket_used == "top_2pct"
    assert not g_exc.block_reasons

    # 2) Data audit ERROR blocks L0 even when alpha is excellent
    g_err = evaluate_l0_gate(
        fm_good,
        head_good,
        primary_horizon=10,
        data_audit_error_count=2,
        avg_cross_section=1000.0,
    )
    assert g_err.passed is False
    assert g_err.tier == "FAIL"
    assert any(c.name == "data_audit" and not c.passed for c in g_err.checks)

    # 3) Short-side-only RankIC (head excess <= 0) must be blocked by L0
    head_bad = [
        LongOnlyHeadBucket(
            bucket="top_2pct",
            horizon=10,
            avg_count=20.0,
            sample_days=200,
            pool_ew_gross=0.004,
            head_gross=0.0045,
            head_net=0.002,
            excess_gross=0.0005,
            excess_net=-0.002,
            excess_ann=-0.0504,
            t_stat_nw=-1.1,
            excess_win_rate=0.45,
        )
    ]
    g_short_only = evaluate_l0_gate(
        fm_good,
        head_bad,
        primary_horizon=10,
        data_audit_error_count=0,
        avg_cross_section=1000.0,
    )
    assert g_short_only.passed is False
    assert g_short_only.tier == "FAIL"
    assert any(c.name == "long_only_head_excess" and not c.passed for c in g_short_only.checks)

    # 4) Insufficient data returns INSUFFICIENT_DATA
    g_insuf = evaluate_l0_gate([], [], primary_horizon=10, data_audit_error_count=0)
    assert g_insuf.passed is False
    assert g_insuf.tier == "INSUFFICIENT_DATA"
