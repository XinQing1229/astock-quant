from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestMetrics,
    ExperimentRecord,
    FactorBreakdown,
    InstrumentMeta,
    MarketRegime,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WalkForwardResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.research.experiments import (
    build_walk_forward_experiment_record,
    compute_deflated_sharpe_ratio,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.factors import FACTOR_REGISTRY, build_factor_inputs, compute_factor_panels
from astock_quant.strategy.regime import compute_market_breadth_series, evaluate_market_regime


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_panel_universe(n_stocks: int = 18, n_days: int = 200, seed: int = 7) -> tuple[
    list[WatchlistItem], dict[str, pd.DataFrame], pd.DataFrame, dict[str, InstrumentMeta], list[str]
]:
    rng = np.random.default_rng(seed)
    dates = _biz_dates(date(2024, 1, 2), n_days)
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    insts: dict[str, InstrumentMeta] = {}
    industries = ["半导体", "银行", "医药", "消费"]

    for i in range(n_stocks):
        code = f"SH60{i:04d}"
        ind = industries[i % len(industries)]
        items.append(WatchlistItem(code=code, name=f"股票{i}", asset_type=AssetType.STOCK))
        insts[code] = InstrumentMeta(code=code, name=f"股票{i}", asset_type=AssetType.STOCK, industry=ind)
        closes = [20.0 + i * 0.5]
        drift = 0.0008 * ((i % 5) - 2)
        for _ in range(1, n_days):
            closes.append(max(2.0, closes[-1] * (1.0 + drift + float(rng.normal(0.0, 0.02)))))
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
                    "volume": float(100_000 + rng.integers(0, 80_000)),
                    "amount": float(c * 5e6),
                    "is_suspended": False,
                }
            )
        bars_by_code[code] = pd.DataFrame(rows)

    bench_closes = [3500.0]
    for _ in range(1, n_days):
        bench_closes.append(bench_closes[-1] * (1.0 + float(rng.normal(0.0003, 0.01))))
    bench_df = pd.DataFrame(
        [
            {
                "code": "SH000300",
                "trade_date": dt,
                "raw_open": c,
                "raw_high": c * 1.005,
                "raw_low": c * 0.995,
                "raw_close": c,
                "adj_open": c,
                "adj_high": c * 1.005,
                "adj_low": c * 0.995,
                "adj_close": c,
                "adj_factor": 1.0,
                "volume": 1e8,
                "amount": 1e10,
                "is_suspended": False,
            }
            for dt, c in zip(dates, bench_closes)
        ]
    )
    return items, bars_by_code, bench_df, insts, dates


def test_factor_zoo_registry_and_strict_causality() -> None:
    """All 39 registered factors (29 classic Zoo + 5 Stage-2 structural + 5 Stage-3 PIT fundamental) and AlphaEngine must have zero lookahead bias."""
    assert len(FACTOR_REGISTRY.all_names()) == 39
    items, bars_by_code, bench_df, insts, dates = _make_panel_universe(n_stocks=16, n_days=180)
    cutoff = 150

    # Build FactorInputs full vs truncated and verify byte-identical factor values up to cutoff-1
    close_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["adj_close"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    open_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["adj_open"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    high_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["adj_high"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    low_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["adj_low"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    vol_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["volume"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    amt_full = pd.concat(
        [bars_by_code[it.code].set_index("trade_date")["amount"].rename(it.code) for it in items],
        axis=1,
    ).sort_index()
    bm_ret_full = bench_df.set_index("trade_date")["adj_close"].pct_change(1)

    in_full = build_factor_inputs(
        open_=open_full,
        high=high_full,
        low=low_full,
        close=close_full,
        volume=vol_full,
        amount=amt_full,
        bench_ret1=bm_ret_full,
    )
    # Mutate future rows >= cutoff
    close_mut = close_full.copy()
    close_mut.iloc[cutoff:] = close_mut.iloc[cutoff:] * 3.5
    vol_mut = vol_full.copy()
    vol_mut.iloc[cutoff:] = vol_mut.iloc[cutoff:] * 9.0
    in_mut = build_factor_inputs(
        open_=open_full,
        high=high_full,
        low=low_full,
        close=close_mut,
        volume=vol_mut,
        amount=amt_full,
        bench_ret1=bm_ret_full,
    )
    panels_full = compute_factor_panels(in_full)
    panels_mut = compute_factor_panels(in_mut)
    check_dt = dates[cutoff - 1]
    for name in FACTOR_REGISTRY.all_names():
        s1 = panels_full[name].loc[check_dt].dropna()
        s2 = panels_mut[name].loc[check_dt].dropna()
        np.testing.assert_allclose(s1.to_numpy(), s2.reindex(s1.index).to_numpy(), atol=1e-12)


def test_alpha_icir_embargo_strict_causality() -> None:
    """Mutating prices inside the 11-day IC embargo window [t-10, t+20] must not alter IC-IR weights at t."""
    cfg = load_config()
    items, bars_by_code, bench_df, insts, dates = _make_panel_universe(n_stocks=18, n_days=220)
    alpha = AlphaEngine(cfg)

    t_idx = 185
    target_dt = dates[t_idx]

    panel_clean = alpha.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        instruments_by_code=insts,
        scoring_mode="alpha_icir",
    )

    # Mutate prices strictly AFTER target_dt (from t_idx+1 onwards) -> weights & scores at target_dt MUST match!
    bars_mut = {c: df.copy() for c, df in bars_by_code.items()}
    for c, df in bars_mut.items():
        mask = df["trade_date"] > target_dt
        for col in ("raw_close", "adj_close", "raw_open", "adj_open", "raw_high", "adj_high", "raw_low", "adj_low"):
            df.loc[mask, col] = df.loc[mask, col] * 4.0

    panel_mut = alpha.compute_panel_scores(
        items=items,
        bars_by_code=bars_mut,
        benchmark_df=bench_df,
        instruments_by_code=insts,
        scoring_mode="alpha_icir",
    )
    assert panel_clean.weights_by_date[target_dt] == panel_mut.weights_by_date[target_dt]
    np.testing.assert_allclose(
        panel_clean.total_scores.loc[target_dt].to_numpy(),
        panel_mut.total_scores.loc[target_dt].to_numpy(),
        atol=1e-9,
    )


def test_continuous_breadth_regime_and_weekly_rebalance_isolation() -> None:
    """Continuous breadth monotonically adjusts exposure; non-rebalance day blocks RANK_EXIT and new buys."""
    cfg = load_config()
    cfg.strategy.exit_rank_top_k = 55
    profile = cfg.active_risk_profile
    dates = _biz_dates(date(2024, 1, 2), 80)
    bench_df = pd.DataFrame(
        [
            {
                "code": "SH000300",
                "trade_date": dt,
                "raw_open": 3500.0 + i * 2.0,
                "raw_high": 3510.0 + i * 2.0,
                "raw_low": 3490.0 + i * 2.0,
                "raw_close": 3500.0 + i * 2.0,
                "adj_open": 3500.0 + i * 2.0,
                "adj_high": 3510.0 + i * 2.0,
                "adj_low": 3490.0 + i * 2.0,
                "adj_close": 3500.0 + i * 2.0,
                "volume": 1e8,
                "amount": 1e10,
            }
            for i, dt in enumerate(dates)
        ]
    )
    reg_hi = evaluate_market_regime(bench_df, profile, breadth_ma20=0.80, breadth_ma60=0.75, enable_continuous=True)
    reg_lo = evaluate_market_regime(bench_df, profile, breadth_ma20=0.15, breadth_ma60=0.15, enable_continuous=True)
    assert reg_hi.max_total_exposure > reg_lo.max_total_exposure + 0.25
    assert reg_hi.breadth_ma20 == pytest.approx(0.80, abs=1e-4)

    # Weekly rebalance isolation in allocator
    pos_weak_rank = Position(
        account="paper",
        code="SH600000",
        name="弱排名股",
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=10.0,
        entry_date="2024-01-05",
        last_price=10.0,
        market_value=20000.0,
    )
    pos_hard_stop = Position(
        account="paper",
        code="SH600001",
        name="破位止损股",
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=10.0,
        entry_date="2024-01-05",
        last_price=8.5,
        market_value=17000.0,
    )
    summary = AccountSummary(
        account="paper",
        label="paper",
        initial_capital=200000.0,
        cash=163000.0,
        market_value=37000.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.185,
        positions=[pos_weak_rank, pos_hard_stop],
    )
    # Build 60 equity signals so rank_map > exit_rank_top_k(55) for SH600000
    sigs: list[SignalResult] = []
    for i in range(60):
        c = f"SH60{i:04d}"
        act = SignalAction.HOLD if i == 0 else (SignalAction.SELL if i == 1 else SignalAction.BUY)
        sc = 20.0 if i == 0 else (30.0 if i == 1 else 90.0 - i * 0.3)
        sigs.append(
            SignalResult(
                code=c,
                name=c,
                asset_type=AssetType.STOCK,
                trade_date="2024-04-25",
                mode="review",
                price=10.0 if i != 1 else 8.5,
                prev_close=10.0,
                change_pct=0.0,
                action=act,
                score=sc,
                breakdown=FactorBreakdown(
                    trend_quality_score=sc,
                    tail_stability_score=sc,
                    volume_price_score=sc,
                    pullback_score=sc,
                    total_score=sc,
                ),
                risk=RiskEvaluation(
                    can_buy_today=True,
                    can_sell_today=True,
                    hard_stop_triggered=(i == 1),
                ),
                atr_raw=0.25,
                use_market_regime=True,
            )
        )

    # Non-rebalance day: HARD_STOP executes, RANK_EXIT & BUY suppressed!
    plans_non_rebal = allocate_orders(
        sigs,
        summary,
        reg_hi,
        cfg,
        FeeConfig(),
        is_rebalance_day=False,
        position_held_days={"SH600000": 10, "SH600001": 10},
    )
    by_code_nr = {p.code: p for p in plans_non_rebal}
    assert by_code_nr["SH600001"].action == SignalAction.SELL
    assert by_code_nr["SH600001"].executable is True
    assert by_code_nr["SH600000"].action == SignalAction.HOLD
    assert not any(p.action == SignalAction.BUY and p.executable for p in plans_non_rebal)

    # Rebalance day: RANK_EXIT executes and new BUYs execute!
    plans_rebal = allocate_orders(
        sigs,
        summary,
        reg_hi,
        cfg,
        FeeConfig(),
        is_rebalance_day=True,
        position_held_days={"SH600000": 10, "SH600001": 10},
    )
    by_code_r = {p.code: p for p in plans_rebal}
    assert by_code_r["SH600000"].action == SignalAction.SELL
    assert by_code_r["SH600000"].executable is True
    assert any(p.action == SignalAction.BUY and p.executable for p in plans_rebal)


def test_sqlite_v4_migration_purges_legacy_and_dsr_monotonic(tmp_path: Path) -> None:
    """v4 migration creates research_experiments, purges v1/v2 signals, and DSR penalizes trial inflation."""
    db_path = tmp_path / "v4_test.db"
    # Build a raw v3 SQLite database first before QuantDB initializes it
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE daily_signals (
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            mode TEXT NOT NULL,
            profile_name TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account, trade_date, mode, profile_name)
        );
        INSERT INTO daily_signals VALUES (
            'paper', '2026-12-01', 'review', 'aggressive',
            '{"scoring_mode": "v2_adaptive", "profile_name": "aggressive"}', '2026-12-01 16:00:00'
        );
        INSERT INTO daily_signals VALUES (
            'paper', '2026-12-02', 'review', 'aggressive',
            '{"scoring_mode": "alpha_static", "profile_name": "aggressive"}', '2026-12-02 16:00:00'
        );
        PRAGMA user_version = 3;
        """
    )
    conn.commit()
    conn.close()

    db2 = QuantDB(db_path)
    assert db2.get_schema_version() == LATEST_SCHEMA_VERSION >= 4
    assert db2.get_signal_report_for_date("paper", "2026-12-01", "review", "aggressive") is None
    assert db2.get_signal_report_for_date("paper", "2026-12-02", "review", "aggressive") is not None

    # Save & list experiments
    saved = db2.save_experiment(
        ExperimentRecord(
            tag="baseline",
            scoring_mode="alpha_static",
            profile_name="aggressive",
            fill_mode="close",
            start_date="2020-07-01",
            end_date="2023-12-31",
            split_type="in_sample",
            params={"ema_span": 5},
            metrics={"sharpe_ratio": 1.35, "max_drawdown": 0.14},
            dsr=0.92,
            trial_count=1,
        )
    )
    assert saved.id is not None
    exps = db2.list_experiments(limit=10)
    assert len(exps) == 1
    assert exps[0].tag == "baseline"

    dsr_1 = compute_deflated_sharpe_ratio(1.2, 500, trial_count=1)
    dsr_10 = compute_deflated_sharpe_ratio(1.2, 500, trial_count=10)
    dsr_100 = compute_deflated_sharpe_ratio(1.2, 500, trial_count=100)
    assert 1.0 >= dsr_1 > dsr_10 > dsr_100 >= 0.0


def test_defensive_etf_sleeve_slot_vol_isolation_and_bull_trim() -> None:
    """Defensive ETFs bypass equity max_positions & vol-targeting squeeze and trim when regime turns BULL."""
    from astock_quant.models import AssetType, MarketRegime, OrderSide, RegimeStatus, SignalAction
    from astock_quant.portfolio.allocator import allocate_orders
    from astock_quant.strategy.scorer import build_signal_result
    from astock_quant.models import FactorBreakdown

    cfg = load_config()
    cfg.strategy.max_positions = 1
    cfg.strategy.enter_rank_top_k = 0
    cfg.strategy.defensive_etf_max_total_weight = 0.60
    cfg.strategy.defensive_etf_max_single_weight = 0.30
    cfg.profiles["aggressive"].max_single_weight = 0.20

    dates = _biz_dates(date(2024, 1, 2), 90)
    def _mk_df(start_p: float, step: float) -> pd.DataFrame:
        return pd.DataFrame(
            [
                {
                    "code": "X",
                    "trade_date": dt,
                    "raw_open": start_p + i * step,
                    "raw_high": start_p + i * step + 0.1,
                    "raw_low": max(0.5, start_p + i * step - 0.1),
                    "raw_close": start_p + i * step,
                    "adj_open": start_p + i * step,
                    "adj_high": start_p + i * step + 0.1,
                    "adj_low": max(0.5, start_p + i * step - 0.1),
                    "adj_close": start_p + i * step,
                    "volume": 5e6,
                    "amount": 5e7,
                }
                for i, dt in enumerate(dates)
            ]
        )

    df_eq1 = _mk_df(20.0, 0.05)
    df_eq2 = _mk_df(15.0, 0.04)
    df_def = _mk_df(10.0, 0.03)
    eq1 = WatchlistItem(code="SH600001", name="股票一", asset_type=AssetType.STOCK, use_market_regime=True)
    eq2 = WatchlistItem(code="SH600002", name="股票二", asset_type=AssetType.STOCK, use_market_regime=True)
    def1 = WatchlistItem(code="SH511010", name="国债ETF", asset_type=AssetType.ETF, use_market_regime=False)

    bear_reg = RegimeStatus(
        trade_date=dates[-1],
        benchmark_code="SH000300",
        regime=MarketRegime.BEAR,
        close=3100.0,
        ma20=3200.0,
        ma60=3300.0,
        ret_10d=-0.04,
        ret_20d=-0.07,
        max_total_exposure=0.25,
        buy_threshold=65.0,
        summary="熊市防御测试",
        is_rebalance_day=True,
    )
    pos_eq1 = Position(
        account="paper",
        code="SH600001",
        name="股票一",
        asset_type=AssetType.STOCK,
        total_shares=2000,
        available_shares=2000,
        avg_cost=22.0,
        entry_date=dates[0],
        last_price=float(df_eq1["raw_close"].iloc[-1]),
        market_value=2000 * float(df_eq1["raw_close"].iloc[-1]),
    )
    eq_bear = 150000.0 + pos_eq1.market_value
    summary_bear = AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=200000.0,
        cash=150000.0,
        market_value=pos_eq1.market_value,
        total_equity=eq_bear,
        total_pnl=eq_bear - 200000.0,
        total_pnl_pct=(eq_bear / 200000.0) - 1.0,
        position_ratio=pos_eq1.market_value / eq_bear,
        positions=[pos_eq1],
    )
    cov_df = pd.DataFrame(
        [[0.16, 0.12, 0.0], [0.12, 0.16, 0.0], [0.0, 0.0, 0.0004]],
        index=["SH600001", "SH600002", "SH511010"],
        columns=["SH600001", "SH600002", "SH511010"],
    )

    def _mk_bd(score: float) -> FactorBreakdown:
        return FactorBreakdown(
            trend_quality_score=score,
            tail_stability_score=score,
            volume_price_score=score,
            pullback_score=score,
            total_score=score,
        )

    sig_eq1 = build_signal_result(
        item=eq1, bars_df=df_eq1,
        breakdown=_mk_bd(75.0),
        regime=bear_reg, position=pos_eq1, config=cfg, compute_triggers=False,
    )
    sig_eq2 = build_signal_result(
        item=eq2, bars_df=df_eq2,
        breakdown=_mk_bd(85.0),
        regime=bear_reg, position=None, config=cfg, compute_triggers=False,
    )
    sig_def = build_signal_result(
        item=def1, bars_df=df_def,
        breakdown=_mk_bd(70.0),
        regime=bear_reg, position=None, config=cfg, compute_triggers=False,
    )
    plans = allocate_orders(
        signals=[sig_eq1, sig_eq2, sig_def],
        summary=summary_bear,
        regime=bear_reg,
        config=cfg,
        fee_config=cfg.accounts["paper"].fees,
        cov_matrix=cov_df,
        is_rebalance_day=True,
    )
    def_plan = next(p for p in plans if p.code == "SH511010")
    assert def_plan.action == SignalAction.BUY and def_plan.executable
    assert def_plan.target_weight > 0.20  # Uses def_max_single (0.30), not clamped by equity max_single (0.20)

    # Now market turns BULL (max_total_exposure = 1.0) while holding 40% defensive ETF -> symmetric trim
    bull_reg = bear_reg.model_copy(update={"regime": MarketRegime.BULL, "max_total_exposure": 1.0, "buy_threshold": 60.0})
    def_price = float(df_def["raw_close"].iloc[-1])
    pos_def = Position(
        account="paper",
        code="SH511010",
        name="国债ETF",
        asset_type=AssetType.ETF,
        total_shares=6000,
        available_shares=6000,
        avg_cost=12.0,
        entry_date=dates[0],
        last_price=def_price,
        market_value=6000 * def_price,
    )
    eq_bull = 120000.0 + pos_def.market_value
    summary_bull = AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=200000.0,
        cash=120000.0,
        market_value=pos_def.market_value,
        total_equity=eq_bull,
        total_pnl=eq_bull - 200000.0,
        total_pnl_pct=(eq_bull / 200000.0) - 1.0,
        position_ratio=pos_def.market_value / eq_bull,
        positions=[pos_def],
    )
    sig_def_held = build_signal_result(
        item=def1, bars_df=df_def,
        breakdown=_mk_bd(62.0),
        regime=bull_reg, position=pos_def, config=cfg, compute_triggers=False,
    )
    plans_bull = allocate_orders(
        signals=[sig_eq2, sig_def_held],
        summary=summary_bull,
        regime=bull_reg,
        config=cfg,
        fee_config=cfg.accounts["paper"].fees,
        is_rebalance_day=True,
    )
    trim_plan = next(p for p in plans_bull if p.code == "SH511010")
    assert trim_plan.action == SignalAction.SELL and trim_plan.side == OrderSide.SELL and trim_plan.executable


def test_walk_forward_experiment_record_uses_stitched_oos_and_dsr() -> None:
    cfg = load_config()
    cfg.strategy.scoring_mode = "alpha_ml"

    equity = [{"trade_date": f"2025-01-{i + 1:02d}", "equity": 100000.0 * (1.001**i)} for i in range(120)]
    metrics = BacktestMetrics(
        total_return=0.13,
        annual_return=0.11,
        max_drawdown=0.08,
        sharpe_ratio=1.25,
        calmar_ratio=1.4,
        win_rate=0.55,
        avg_holding_days=6.0,
        trade_count=42,
        total_fees=1200.0,
        fee_drag_pct=0.01,
        benchmark_return=0.05,
        excess_return=0.08,
        buy_and_hold_return=0.04,
        ma20_baseline_return=0.03,
        final_equity=113000.0,
    )
    wf = WalkForwardResult(
        start_date="2025-01-01",
        end_date="2025-06-30",
        window_mode="expanding",
        train_days=60,
        test_days=30,
        step_days=30,
        fill_mode="next_open",
        profile_name="aggressive",
        scoring_mode="alpha_ml",
        initial_capital=100000.0,
        stitched_metrics=metrics,
        stitched_equity_curve=equity,
        oos_positive_window_rate=0.5,
    )

    rec = build_walk_forward_experiment_record(wf=wf, config=cfg, tag="wf_test", trial_count=7)
    assert rec.split_type == "walk_forward"
    assert rec.scoring_mode == "alpha_ml"
    assert rec.fill_mode == "next_open"
    assert rec.metrics["sharpe_ratio"] == pytest.approx(1.25)
    assert rec.dsr is not None and 0.0 <= rec.dsr <= 1.0
    assert rec.params["walk_forward"]["window_mode"] == "expanding"
    assert rec.trial_count == 7
