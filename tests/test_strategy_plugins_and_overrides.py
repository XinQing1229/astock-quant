from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.config import load_config
from astock_quant.models import AssetType, FactorBreakdown, WatchlistItem
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.models import (
    ALPHA_MODEL_REGISTRY,
    AlphaContext,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    ScoreCalibrator,
    register_alpha_model,
)
from astock_quant.strategy.rebalance import (
    resolve_rebalance_day_backtest,
    resolve_rebalance_day_live,
)


def _make_synthetic_universe(n_syms: int = 16, n_days: int = 140) -> tuple[list[WatchlistItem], dict[str, pd.DataFrame], pd.DataFrame]:
    rng = np.random.default_rng(2026)
    dates = pd.bdate_range("2024-01-02", periods=n_days).strftime("%Y-%m-%d").tolist()
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}

    for i in range(n_syms):
        code = f"SH60{i:04d}"
        items.append(
            WatchlistItem(
                code=code,
                name=f"测试股{i}",
                asset_type=AssetType.STOCK,
                limit_pct=0.10,
                use_market_regime=True,
                enabled=True,
            )
        )
        drift = 0.0005 + (i - n_syms / 2) * 0.00012
        rets = rng.normal(drift, 0.018, size=n_days)
        close = 10.0 * np.cumprod(1.0 + rets)
        open_ = close * (1.0 + rng.normal(0.0, 0.004, size=n_days))
        high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.005, 0.004, size=n_days)))
        low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.005, 0.004, size=n_days)))
        vol = rng.uniform(50_000, 200_000, size=n_days)
        amt = vol * 100.0 * close
        bars_by_code[code] = pd.DataFrame(
            {
                "trade_date": dates,
                "raw_open": open_,
                "raw_high": high,
                "raw_low": low,
                "raw_close": close,
                "adj_open": open_,
                "adj_high": high,
                "adj_low": low,
                "adj_close": close,
                "adj_factor": np.ones(n_days),
                "volume": vol,
                "amount": amt,
                "is_suspended": np.zeros(n_days, dtype=bool),
            }
        )

    bm_rets = rng.normal(0.0003, 0.01, size=n_days)
    bm_close = 3500.0 * np.cumprod(1.0 + bm_rets)
    bench_df = pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": bm_close,
            "raw_high": bm_close * 1.005,
            "raw_low": bm_close * 0.995,
            "raw_close": bm_close,
            "adj_open": bm_close,
            "adj_high": bm_close * 1.005,
            "adj_low": bm_close * 0.995,
            "adj_close": bm_close,
            "adj_factor": np.ones(n_days),
            "volume": np.full(n_days, 1_000_000.0),
            "amount": np.full(n_days, 1e10),
            "is_suspended": np.zeros(n_days, dtype=bool),
        }
    )
    return items, bars_by_code, bench_df


def test_builtin_models_registered_in_single_source_of_truth() -> None:
    names = ALPHA_MODEL_REGISTRY.all_names()
    assert "alpha_static" not in names
    assert "alpha_static_pit" in names
    assert "alpha_ml" in names
    assert "alpha_icir" not in names

    labels = ALPHA_MODEL_REGISTRY.labels_map()
    assert "alpha_static_pit" in labels
    assert "alpha_ml" in labels
    assert ALPHA_MODEL_REGISTRY.get_spec("alpha_ml").needs_all_factors is True
    assert ALPHA_MODEL_REGISTRY.get_spec("alpha_static_pit").needs_all_factors is False


def test_custom_alpha_model_plugin_and_dynamic_components() -> None:
    plugin_name = "test_custom_5dim_alpha"
    try:

        @register_alpha_model(
            AlphaModelSpec(
                name=plugin_name,
                label="自定义五维策略",
                description="单元测试插件，验证零改核心代码接入5个动态维度与默认覆写",
                supports_factor_lab=True,
                needs_all_factors=False,
                calibration_method="rank_percentile",
                default_overrides={"alpha_ema_span": 3, "rebalance_frequency": "biweekly"},
            )
        )
        class _CustomFiveDimModel(BaseAlphaModel):
            def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
                extra = (ctx.equity_family_z["trend_quality"] - ctx.equity_family_z["pullback_control"]) * 0.5
                comp = 0.6 * ctx.equity_family_z["trend_quality"].fillna(0.0) + 0.4 * extra.fillna(0.0)
                comp_z = dict(ctx.equity_family_z)
                comp_z["fundamental_quality"] = extra
                return EquityAlphaResult(
                    raw_composite_z=comp,
                    weights_by_date={dt: {"trend_quality": 0.6, "fundamental_quality": 0.4} for dt in ctx.dates},
                    component_z=comp_z,
                    component_labels={
                        "trend_quality": "趋势质量",
                        "tail_stability": "尾部稳健",
                        "volume_price_alpha": "量价Alpha",
                        "pullback_control": "回踩控制",
                        "fundamental_quality": "基本面质量",
                    },
                )

        assert ALPHA_MODEL_REGISTRY.has(plugin_name)
        cfg = load_config()
        eff_cfg = cfg.resolve_effective_config(plugin_name)
        assert eff_cfg.strategy.alpha_ema_span == 3
        assert eff_cfg.strategy.rebalance_frequency == "biweekly"

        items, bars_by_code, bench_df = _make_synthetic_universe(n_syms=14, n_days=100)
        engine = AlphaEngine(cfg)
        bds = engine.score_cross_section(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=bench_df,
            scoring_mode=plugin_name,
        )
        assert len(bds) == len(items)
        sample_bd = next(iter(bds.values()))
        assert "fundamental_quality" in sample_bd.component_scores
        assert sample_bd.component_labels["fundamental_quality"] == "基本面质量"
        assert 0.0 <= sample_bd.total_score <= 100.0
    finally:
        ALPHA_MODEL_REGISTRY.unregister(plugin_name)


def test_factor_breakdown_legacy_json_backward_compatibility() -> None:
    legacy_payload = {
        "trend_quality_score": 68.5,
        "tail_stability_score": 55.0,
        "volume_price_score": 72.1,
        "pullback_score": 49.0,
        "total_score": 66.2,
        "reasons": ["历史缓存理由"],
        "metrics": {"composite_z": 0.58},
    }
    bd = FactorBreakdown.model_validate(legacy_payload)
    assert bd.total_score == 66.2
    assert bd.trend_quality_score == 68.5
    assert bd.tail_stability_score == 55.0
    assert bd.volume_price_score == 72.1
    assert bd.pullback_score == 49.0
    assert bd.component_scores == {
        "trend_quality": 68.5,
        "tail_stability": 55.0,
        "volume_price_alpha": 72.1,
        "pullback_control": 49.0,
    }
    assert bd.component_labels == {}
    assert bd.raw_signal == 0.0


def test_score_calibrator_logistic_and_rank_percentile() -> None:
    z = pd.DataFrame(
        {"A": [-2.0, 0.0], "B": [0.0, 1.0], "C": [2.0, 2.0]},
        index=["2024-01-02", "2024-01-03"],
    )
    log_df = ScoreCalibrator.calibrate(z, method="logistic")
    assert log_df.at["2024-01-02", "B"] == 50.0
    assert log_df.at["2024-01-02", "C"] > log_df.at["2024-01-02", "B"] > log_df.at["2024-01-02", "A"]

    pct_df = ScoreCalibrator.calibrate(z, method="rank_percentile")
    assert (pct_df.to_numpy() >= 0.0).all() and (pct_df.to_numpy() <= 100.0).all()
    assert pct_df.at["2024-01-02", "C"] == 100.0


def test_model_overrides_three_layer_merge_and_backtest_isolation() -> None:
    cfg = load_config()
    cfg.strategy.rebalance_frequency = "weekly"
    cfg.strategy.model_overrides = {
        "alpha_static_pit": {
            "rebalance_frequency": "daily",
            "alpha_ema_span": 2,
            "enter_rank_pct": 0.25,
            "exit_rank_pct": 0.60,
        }
    }

    static_eff = cfg.resolve_effective_config("alpha_static")
    pit_eff = cfg.resolve_effective_config("alpha_static_pit")
    assert static_eff.strategy.rebalance_frequency == "weekly"
    assert static_eff.strategy.enter_rank_pct is None
    assert pit_eff.strategy.rebalance_frequency == "daily"
    assert pit_eff.strategy.alpha_ema_span == 2
    assert pit_eff.strategy.enter_rank_pct == 0.25

    items, bars_by_code, bench_df = _make_synthetic_universe(n_syms=16, n_days=130)
    bt = BacktestEngine(cfg)
    res_static = bt.run(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        start_date="2024-04-15",
        scoring_mode="alpha_static",
    )
    res_pit = bt.run(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        start_date="2024-04-15",
        scoring_mode="alpha_static_pit",
    )
    static_rebal_days = sum(1 for pt in res_static.equity_curve if pt["is_rebalance_day"])
    pit_rebal_days = sum(1 for pt in res_pit.equity_curve if pt["is_rebalance_day"])
    assert pit_rebal_days == len(res_pit.equity_curve)
    assert static_rebal_days < pit_rebal_days


def test_unified_rebalance_helpers() -> None:
    # Friday is a weekly rebalance day in live mode
    assert resolve_rebalance_day_live(
        as_of_date="2026-12-04",
        future_trading_dates=["2026-12-04", "2026-12-07"],
        frequency="weekly",
        has_positions=True,
    ) is True
    # Monday with next trading day Tuesday is NOT a weekly rebalance day when holding positions
    assert resolve_rebalance_day_live(
        as_of_date="2026-12-07",
        future_trading_dates=["2026-12-07", "2026-12-08"],
        frequency="weekly",
        has_positions=True,
    ) is False
    # Empty portfolio always allows immediate entry
    assert resolve_rebalance_day_live(
        as_of_date="2026-12-07",
        future_trading_dates=["2026-12-07", "2026-12-08"],
        frequency="weekly",
        has_positions=False,
    ) is True
    # Backtest helper
    assert resolve_rebalance_day_backtest(
        cal_idx=0, trade_date="2024-01-02", last_rebal_idx=None, frequency="weekly"
    ) is True
    assert resolve_rebalance_day_backtest(
        cal_idx=1,
        trade_date="2024-01-03",
        last_rebal_idx=0,
        frequency="weekly",
        next_trade_date="2024-01-04",
    ) is False
    assert resolve_rebalance_day_backtest(
        cal_idx=1, trade_date="2024-01-03", last_rebal_idx=0, frequency="daily"
    ) is True


def test_rebalance_live_backtest_parity_holiday_weeks_and_biweekly() -> None:
    """D1-7: Live and backtest rebalance schedules must match 100% across normal, holiday, and biweekly dates."""
    # Calendar simulating:
    # - Normal week (2026-09-21 Mon .. 2026-09-25 Fri, ISO week 39 - odd)
    # - National Day holiday week (2026-09-28 Mon .. 2026-09-30 Wed, Thu/Fri closed, ISO week 40 - even)
    # - Post-holiday week (2026-10-08 Thu .. 2026-10-09 Fri, ISO week 41 - odd)
    # - Next normal week (2026-10-12 Mon .. 2026-10-16 Fri, ISO week 42 - even)
    cal = [
        "2026-09-21",
        "2026-09-22",
        "2026-09-23",
        "2026-09-24",
        "2026-09-25",  # Fri (wk 39, odd) -> weekly True, biweekly False
        "2026-09-28",
        "2026-09-29",
        "2026-09-30",  # Wed before National Day (wk 40, even) -> weekly True, biweekly True
        "2026-10-08",  # Thu after holiday (wk 41, odd) -> weekly False, biweekly False
        "2026-10-09",  # Fri (wk 41, odd) -> weekly True, biweekly False
        "2026-10-12",
        "2026-10-16",  # Fri (wk 42, even) -> weekly True, biweekly True
    ]
    for freq in ("weekly", "biweekly"):
        live_flags = [
            resolve_rebalance_day_live(
                as_of_date=dt,
                future_trading_dates=cal[idx:],
                frequency=freq,
                has_positions=True,
            )
            for idx, dt in enumerate(cal)
        ]
        bt_flags = [
            resolve_rebalance_day_backtest(
                cal_idx=idx,
                trade_date=dt,
                last_rebal_idx=0,  # already holding positions
                frequency=freq,
                next_trade_date=(cal[idx + 1] if idx + 1 < len(cal) else None),
            )
            for idx, dt in enumerate(cal)
        ]
        assert live_flags == bt_flags, f"Parity mismatch for {freq}: live={live_flags} vs bt={bt_flags}"

    # Verify exact expected dates on holiday week & biweekly
    weekly_dates = [
        dt
        for idx, dt in enumerate(cal)
        if resolve_rebalance_day_backtest(
            cal_idx=idx,
            trade_date=dt,
            last_rebal_idx=0,
            frequency="weekly",
            next_trade_date=(cal[idx + 1] if idx + 1 < len(cal) else None),
        )
    ]
    assert weekly_dates == ["2026-09-25", "2026-09-30", "2026-10-09", "2026-10-16"]

    biweekly_dates = [
        dt
        for idx, dt in enumerate(cal)
        if resolve_rebalance_day_backtest(
            cal_idx=idx,
            trade_date=dt,
            last_rebal_idx=0,
            frequency="biweekly",
            next_trade_date=(cal[idx + 1] if idx + 1 < len(cal) else None),
        )
    ]
    assert biweekly_dates == ["2026-09-30", "2026-10-16"]
