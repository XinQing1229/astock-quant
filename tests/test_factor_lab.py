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
