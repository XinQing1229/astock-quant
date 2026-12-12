from __future__ import annotations

import math

import numpy as np
import pandas as pd

from astock_quant.config import load_config
from astock_quant.data.fundamentals import build_pit_earnings_surprise_panel, build_pit_fundamental_panels
from astock_quant.models import MarketRegime, RegimeStatus
from astock_quant.strategy.factors import FACTOR_REGISTRY, build_factor_inputs, compute_factor_panels
from astock_quant.strategy.regime import blend_composite_regime


def _make_regime(code: str, regime: MarketRegime, exp: float, buy_th: float, score: float) -> RegimeStatus:
    return RegimeStatus(
        trade_date="2025-06-02",
        benchmark_code=code,
        regime=regime,
        close=100.0,
        ma20=98.0,
        ma60=95.0,
        ret_10d=0.02,
        ret_20d=0.04,
        max_total_exposure=exp,
        buy_threshold=buy_th,
        summary="",
        continuous_score=score,
    )


def test_blend_composite_regime_weights_and_default_flag() -> None:
    cfg = load_config()
    assert cfg.strategy.enable_composite_regime_benchmark is False

    prof = cfg.profiles["aggressive"]
    style_regimes = {
        "SH000300": _make_regime("SH000300", MarketRegime.BULL, 0.90, 58.0, 0.80),
        "SZ399006": _make_regime("SZ399006", MarketRegime.NEUTRAL, 0.70, 62.0, 0.50),
        "SH000852": _make_regime("SH000852", MarketRegime.BEAR, 0.40, 68.0, 0.20),
    }
    weights = {"SH000300": 0.40, "SZ399006": 0.30, "SH000852": 0.30}
    blended = blend_composite_regime(
        style_regimes=style_regimes,
        primary_benchmark="SH000300",
        profile=prof,
        composite_weights=weights,
    )
    expected_exp = 0.40 * 0.90 + 0.30 * 0.70 + 0.30 * 0.40
    expected_score = 0.40 * 0.80 + 0.30 * 0.50 + 0.30 * 0.20
    bull_th = float(prof.regime_buy_threshold[MarketRegime.BULL.value])
    bear_th = float(prof.regime_buy_threshold[MarketRegime.BEAR.value])
    expected_buy = round(bear_th - expected_score * max(0.0, bear_th - bull_th), 1)
    assert math.isclose(blended.max_total_exposure, expected_exp, abs_tol=1e-4)
    assert math.isclose(blended.buy_threshold, expected_buy, abs_tol=1e-2)
    assert blended.continuous_score is not None
    assert math.isclose(blended.continuous_score, expected_score, abs_tol=1e-4)
    assert blended.regime == MarketRegime.NEUTRAL


def test_blend_composite_regime_crash_majority() -> None:
    cfg = load_config()
    prof = cfg.profiles["balanced"]
    style_regimes = {
        "SH000300": _make_regime("SH000300", MarketRegime.CRASH, 0.20, 999.0, 0.05),
        "SZ399006": _make_regime("SZ399006", MarketRegime.CRASH, 0.20, 999.0, 0.05),
        "SH000852": _make_regime("SH000852", MarketRegime.BEAR, 0.35, 68.0, 0.20),
    }
    blended = blend_composite_regime(
        style_regimes=style_regimes,
        primary_benchmark="SH000300",
        profile=prof,
        composite_weights={"SH000300": 0.40, "SZ399006": 0.30, "SH000852": 0.30},
    )
    assert blended.regime == MarketRegime.CRASH
    assert blended.buy_threshold >= 900.0


def test_pit_earnings_surprise_strict_causality_and_decay() -> None:
    dates = [f"2025-01-{d:02d}" for d in range(1, 21)]
    codes = ["SH600000", "SZ000001"]
    rows_base = [
        {
            "code": "SH600000",
            "report_date": "2024-12-31",
            "announce_date": "2025-01-06",
            "forecast_type": "预增",
            "change_min_pct": 0.80,
            "change_max_pct": 1.20,
        },
        {
            "code": "SZ000001",
            "report_date": "2024-12-31",
            "announce_date": "2025-01-05",
            "forecast_type": "预减",
            "change_min_pct": -0.50,
            "change_max_pct": -0.30,
        },
    ]
    panel_base = build_pit_earnings_surprise_panel(rows_base, dates=dates, codes=codes, decay_days=10)

    # Strictly zero before announce_date (no lookahead)
    assert (panel_base.loc["2025-01-01":"2025-01-05", "SH600000"] == 0.0).all()
    # Activates on announce_date with log1p(1.0)
    expected_peak = math.log1p(1.0)
    assert math.isclose(float(panel_base.at["2025-01-06", "SH600000"]), expected_peak, rel_tol=1e-6)
    # Linear decay: 5 trading days later -> 50%
    assert math.isclose(float(panel_base.at["2025-01-11", "SH600000"]), expected_peak * 0.5, rel_tol=1e-6)
    # Fully decayed after 10 trading days
    assert float(panel_base.at["2025-01-16", "SH600000"]) == 0.0
    # Negative forecast ignored in positive-only PEAD panel
    assert (panel_base["SZ000001"] == 0.0).all()

    # Adding a future announcement must NOT mutate any earlier date
    rows_with_future = rows_base + [
        {
            "code": "SH600000",
            "report_date": "2025-03-31",
            "announce_date": "2025-01-15",
            "forecast_type": "扭亏",
            "change_min_pct": 2.0,
            "change_max_pct": 2.0,
        }
    ]
    panel_future = build_pit_earnings_surprise_panel(rows_with_future, dates=dates, codes=codes, decay_days=10)
    pd.testing.assert_frame_equal(
        panel_base.loc["2025-01-01":"2025-01-14"],
        panel_future.loc["2025-01-01":"2025-01-14"],
    )
    assert float(panel_future.at["2025-01-15", "SH600000"]) > 0.0


def test_reserve_factors_registered_and_computable() -> None:
    assert FACTOR_REGISTRY.has("earnings_surprise_pos")
    assert FACTOR_REGISTRY.has("high_prox_120d")
    assert FACTOR_REGISTRY.get("earnings_surprise_pos").status == "reserve"
    assert FACTOR_REGISTRY.get("high_prox_120d").status == "reserve"

    dates = [f"2024-{m:02d}-{d:02d}" for m in range(1, 7) for d in range(1, 21)]
    codes = ["SH600000", "SZ000001"]
    rng = np.random.default_rng(42)
    c = pd.DataFrame(10.0 + np.cumsum(rng.normal(0.02, 0.2, (len(dates), 2)), axis=0), index=dates, columns=codes)
    h = c * 1.02
    l = c * 0.98
    v = pd.DataFrame(1e5, index=dates, columns=codes)
    a = v * c
    f_panels = build_pit_fundamental_panels(
        [],
        dates=dates,
        codes=codes,
        raw_close=c,
        earnings_forecasts=[
            {
                "code": "SH600000",
                "report_date": "2023-12-31",
                "announce_date": "2024-02-01",
                "forecast_type": "预增",
                "change_min_pct": 0.5,
                "change_max_pct": 0.7,
            }
        ],
    )
    inputs = build_factor_inputs(open_=c, high=h, low=l, close=c, volume=v, amount=a, fundamentals=f_panels)
    panels = compute_factor_panels(inputs, names=["high_prox_120d", "earnings_surprise_pos"])
    hp = panels["high_prox_120d"]
    es = panels["earnings_surprise_pos"]
    assert hp.shape == c.shape
    assert es.shape == c.shape
    assert (hp.dropna().to_numpy() <= 1.0001).all()
    assert float(es.at["2024-02-01", "SH600000"]) > 0.0
