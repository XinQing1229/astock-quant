from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import load_config
from astock_quant.core.stats import compute_cscv_pbo
from astock_quant.jobs.handlers import JOB_HANDLERS, execute_job
from astock_quant.jobs.registry import JobType, get_default_lock_class, resolve_job_spec
from astock_quant.models import (
    AssetType,
    AsyncJobRecord,
    BacktestMetrics,
    BacktestResult,
    DailyBar,
    ExecutionShortfallReport,
    JobLockClass,
    OrderSide,
    TradeRecord,
    WatchlistItem,
)
from astock_quant.research.evaluation import (
    estimate_strategy_capacity,
    evaluate_cscv_pbo_from_trials,
    evaluate_multi_strategy_portfolio,
    evaluate_paper_drift_and_decay,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository


def _make_trade_dates(n: int, start: date = date(2024, 1, 2)) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_backtest_result_from_returns(
    rets: np.ndarray,
    dates: list[str],
    *,
    initial_capital: float = 200000.0,
    scoring_mode: str = "alpha_static_pit",
    trades: list[TradeRecord] | None = None,
    excess_return: float | None = None,
) -> BacktestResult:
    nav = np.concatenate(([1.0], np.cumprod(1.0 + rets)))
    eq = initial_capital * nav
    curve = [
        {"trade_date": d, "equity": round(float(e), 2), "nav": round(float(nv), 6)}
        for d, e, nv in zip(dates[: len(eq)], eq, nav)
    ]
    total_ret = float(nav[-1] - 1.0)
    years = max(1.0 / 252.0, len(rets) / 252.0)
    ann_ret = float((1.0 + total_ret) ** (1.0 / years) - 1.0) if (1.0 + total_ret) > 0 else -1.0
    std = float(np.std(rets, ddof=1)) if len(rets) >= 2 else 0.0
    ann_vol = std * np.sqrt(252.0)
    sharpe = ((float(np.mean(rets)) - 0.02 / 252.0) / std) * np.sqrt(252.0) if std > 1e-12 else 0.0
    peak = np.maximum.accumulate(nav)
    mdd = float(np.max((peak - nav) / np.where(peak > 0, peak, 1.0)))
    metrics = BacktestMetrics(
        total_return=round(total_ret, 6),
        annual_return=round(ann_ret, 6),
        max_drawdown=round(mdd, 6),
        sharpe_ratio=round(sharpe, 4),
        calmar_ratio=round(ann_ret / mdd, 4) if mdd > 1e-6 else 0.0,
        win_rate=0.55,
        profit_loss_ratio=1.2,
        avg_holding_days=10.0,
        trade_count=len(trades or []),
        total_fees=0.0,
        fee_drag_pct=0.0,
        benchmark_return=0.0,
        excess_return=round(ann_ret if excess_return is None else excess_return, 6),
        buy_and_hold_return=0.0,
        ma20_baseline_return=0.0,
        final_equity=round(float(eq[-1]), 2),
        annual_volatility=round(ann_vol, 6),
        annual_turnover=4.0,
    )
    return BacktestResult(
        start_date=curve[0]["trade_date"],
        end_date=curve[-1]["trade_date"],
        initial_capital=initial_capital,
        fill_mode="next_open",
        profile_name="aggressive",
        scoring_mode=scoring_mode,
        metrics=metrics,
        equity_curve=curve,
        trades=list(trades or []),
    )


# =============================================================================
# Phase 1.1: CSCV / PBO Tests
# =============================================================================


def test_cscv_pbo_distinguishes_true_alpha_from_pure_noise() -> None:
    rng = np.random.default_rng(123)
    t_days = 240
    # 1. Zero-mean centered noise across 10 trials -> high overfitting probability (PBO >= 0.50)
    raw_noise = rng.normal(loc=0.0, scale=0.012, size=(t_days, 10))
    noise_mat = raw_noise - np.mean(raw_noise, axis=0, keepdims=True)
    noise_res = compute_cscv_pbo(noise_mat, n_splits=8)
    assert noise_res["sufficient_data"] is True
    assert noise_res["n_combinations"] == 70
    assert noise_res["pbo"] >= 0.50

    # 2. Strong persistent alpha in trial 0 vs noisy weak peers -> low PBO & high OOS Sharpe
    alpha_mat = rng.normal(loc=0.0001, scale=0.012, size=(t_days, 8))
    alpha_mat[:, 0] = rng.normal(loc=0.0018, scale=0.008, size=t_days)
    alpha_res = compute_cscv_pbo(alpha_mat, n_splits=8)
    assert alpha_res["sufficient_data"] is True
    assert alpha_res["pbo"] <= 0.15
    assert alpha_res["oos_prob_loss"] <= 0.15
    assert alpha_res["oos_mean_sharpe"] >= 1.0


def test_cscv_pbo_fails_closed_on_insufficient_data() -> None:
    short = np.zeros((20, 4), dtype=float)
    res_short = compute_cscv_pbo(short, n_splits=8)
    assert res_short["sufficient_data"] is False

    one_trial = np.zeros((100, 1), dtype=float)
    res_one = compute_cscv_pbo(one_trial, n_splits=8)
    assert res_one["sufficient_data"] is False

    dates = _make_trade_dates(25)
    bt = _make_backtest_result_from_returns(np.full(24, 0.001), dates)
    wrapped = evaluate_cscv_pbo_from_trials([("T1", "base", {}, bt), ("T2", "alt", {}, bt)])
    assert wrapped.passed is False
    assert wrapped.tier == "INSUFFICIENT_DATA"


# =============================================================================
# Phase 1.2: Market Impact & Capacity Estimation Tests
# =============================================================================


def test_capacity_estimation_monotonic_impact_and_bottleneck_detection() -> None:
    dates = _make_trade_dates(121)
    rng = np.random.default_rng(7)
    rets = rng.normal(loc=0.0012, scale=0.01, size=120)

    # Two symbols: LIQUID (ADV = 200M) vs SMALL (ADV = 8M)
    bars_by_code = {
        "600000.SH": pd.DataFrame(
            {
                "trade_date": dates,
                "raw_close": np.linspace(10.0, 12.0, len(dates)),
                "adj_close": np.linspace(10.0, 12.0, len(dates)),
                "amount": np.full(len(dates), 200_000_000.0),
            }
        ),
        "300001.SZ": pd.DataFrame(
            {
                "trade_date": dates,
                "raw_close": np.linspace(20.0, 24.0, len(dates)),
                "adj_close": np.linspace(20.0, 24.0, len(dates)),
                "amount": np.full(len(dates), 8_000_000.0),
            }
        ),
    }

    trades: list[TradeRecord] = []
    for i in range(10, 110, 10):
        for code, name, gross in (
            ("600000.SH", "大盘液态股", 40_000.0),
            ("300001.SZ", "小盘流动性瓶颈股", 40_000.0),
        ):
            trades.append(
                TradeRecord(
                    account="backtest",
                    trade_date=dates[i],
                    code=code,
                    name=name,
                    asset_type=AssetType.STOCK,
                    side=OrderSide.BUY if (i // 10) % 2 == 1 else OrderSide.SELL,
                    shares=2000,
                    price=20.0,
                    gross_amount=gross,
                    commission=10.0,
                    stamp_duty=0.0,
                    transfer_fee=0.0,
                    total_fee=10.0,
                    net_cash_flow=-gross,
                )
            )

    bt = _make_backtest_result_from_returns(
        rets,
        dates,
        initial_capital=200_000.0,
        trades=trades,
        excess_return=0.18,
    )
    cap_res = estimate_strategy_capacity(
        bt,
        bars_by_code,
        capital_tiers=(200_000.0, 1_000_000.0, 5_000_000.0, 20_000_000.0, 50_000_000.0),
        impact_coeff=0.5,
        max_adv_participation_limit=0.10,
    )

    assert cap_res.trade_count == len(trades)
    assert len(cap_res.tiers) == 5
    # Impact drag & participation strictly increase with capital
    drags = [t.annual_impact_drag for t in cap_res.tiers]
    parts = [t.avg_adv_participation for t in cap_res.tiers]
    net_ex = [t.net_excess_return for t in cap_res.tiers]
    assert all(drags[i] < drags[i + 1] for i in range(len(drags) - 1))
    assert all(parts[i] < parts[i + 1] for i in range(len(parts) - 1))
    assert all(net_ex[i] >= net_ex[i + 1] for i in range(len(net_ex) - 1))
    # Small-ADV symbol must be ranked #1 bottleneck
    assert cap_res.bottleneck_symbols[0].code == "300001.SZ"
    assert cap_res.recommended_safe_capacity is not None
    assert cap_res.breakeven_capacity is not None


# =============================================================================
# Phase 2.1: Multi-Strategy Correlation & Marginal Alpha Tests
# =============================================================================


def test_multi_strategy_identifies_additive_vs_redundant_strategies() -> None:
    rng = np.random.default_rng(99)
    dates = _make_trade_dates(201)
    r_a = rng.normal(loc=0.0010, scale=0.010, size=200)
    r_b = rng.normal(loc=0.0011, scale=0.010, size=200)  # independent positive alpha
    r_dup = r_a + rng.normal(loc=-0.0002, scale=0.0015, size=200)  # redundant slightly worse clone of A

    res_a = _make_backtest_result_from_returns(r_a, dates, scoring_mode="strat_a")
    res_b = _make_backtest_result_from_returns(r_b, dates, scoring_mode="strat_b")
    res_dup = _make_backtest_result_from_returns(r_dup, dates, scoring_mode="strat_dup")

    # Pair of independent strategies -> both additive, diversification ratio > 1.2
    pair_eval = evaluate_multi_strategy_portfolio({"strat_a": res_a, "strat_b": res_b})
    assert pair_eval.aligned_days == 200
    assert abs(pair_eval.correlation_matrix["strat_a"]["strat_b"]) < 0.25
    by_key = {s.strategy_key: s for s in pair_eval.strategies}
    assert by_key["strat_a"].synergy_verdict == "ADDITIVE"
    assert by_key["strat_b"].synergy_verdict == "ADDITIVE"
    assert by_key["strat_b"].marginal_alpha_annual > 0.10
    eq_alloc = next(a for a in pair_eval.allocations if a.scheme == "equal_weight")
    assert eq_alloc.diversification_ratio > 1.2

    # Pair of A and redundant clone -> clone flagged REDUNDANT
    dup_eval = evaluate_multi_strategy_portfolio({"strat_a": res_a, "strat_dup": res_dup})
    dup_by_key = {s.strategy_key: s for s in dup_eval.strategies}
    assert dup_eval.correlation_matrix["strat_a"]["strat_dup"] > 0.95
    assert dup_by_key["strat_dup"].synergy_verdict == "REDUNDANT"


# =============================================================================
# Phase 2.2: Paper-vs-Backtest Drift & Alpha Decay Tests
# =============================================================================


def test_paper_drift_monitor_healthy_vs_decay_alert() -> None:
    rng = np.random.default_rng(2026)
    dates = _make_trade_dates(41)
    bt_rets = rng.normal(loc=0.0010, scale=0.009, size=40)
    shadow_bt = _make_backtest_result_from_returns(bt_rets, dates)
    bt_nav = np.concatenate(([1.0], np.cumprod(1.0 + bt_rets)))

    # 1. Healthy paper account tracking shadow backtest closely
    healthy_nav = bt_nav * np.linspace(1.0, 0.995, len(dates))
    paper_df_ok = pd.DataFrame({"trade_date": dates, "unit_nav": healthy_nav})
    shortfall_ok = ExecutionShortfallReport(
        account="paper",
        start_date=dates[0],
        end_date=dates[-1],
        signal_order_count=10,
        matched_count=10,
        fill_rate=1.0,
        weighted_slippage_bps=12.0,
    )
    res_ok = evaluate_paper_drift_and_decay(
        account="paper",
        strategy_key="alpha_static_pit",
        profile_name="aggressive",
        fill_mode="next_open",
        paper_nav_df=paper_df_ok,
        shadow_backtest=shadow_bt,
        shortfall_report=shortfall_ok,
        assumed_slippage_bps=10.0,
    )
    assert res_ok.status == "HEALTHY"
    assert res_ok.aligned_days == 41
    assert abs(res_ok.cumulative_return_drift) < 0.02
    assert res_ok.rolling_20d_sharpe_latest is not None

    # 2. Severely decaying paper account (-15% drift + high slippage) -> DECAY_ALERT
    bad_nav = bt_nav * np.linspace(1.0, 0.84, len(dates))
    paper_df_bad = pd.DataFrame({"trade_date": dates, "unit_nav": bad_nav})
    shortfall_bad = ExecutionShortfallReport(
        account="paper",
        start_date=dates[0],
        end_date=dates[-1],
        signal_order_count=10,
        matched_count=8,
        fill_rate=0.8,
        weighted_slippage_bps=38.0,
    )
    res_bad = evaluate_paper_drift_and_decay(
        account="paper",
        strategy_key="alpha_static_pit",
        profile_name="aggressive",
        fill_mode="next_open",
        paper_nav_df=paper_df_bad,
        shadow_backtest=shadow_bt,
        shortfall_report=shortfall_bad,
        assumed_slippage_bps=10.0,
    )
    assert res_bad.status == "DECAY_ALERT"
    assert res_bad.cumulative_return_drift < -0.10


# =============================================================================
# Job Registry, Handlers & Service / API Integration Tests
# =============================================================================


def test_evaluation_jobs_registered_as_cpu_readonly() -> None:
    for jt, alias in (
        (JobType.RUN_CSCV_PBO, "cscv_pbo"),
        (JobType.RUN_CAPACITY_ESTIMATION, "capacity_estimation"),
        (JobType.RUN_MULTI_STRATEGY_EVAL, "multi_strategy_eval"),
        (JobType.RUN_PAPER_DRIFT_MONITOR, "paper_drift_monitor"),
    ):
        spec = resolve_job_spec(jt.value)
        assert spec is not None
        assert spec.canonical_type == jt
        assert spec.lock_class == JobLockClass.CPU_READONLY
        assert resolve_job_spec(alias) == spec
        assert get_default_lock_class(alias) == JobLockClass.CPU_READONLY
        assert jt in JOB_HANDLERS


def test_service_and_job_end_to_end_on_synthetic_db(tmp_path: Path) -> None:
    db_path = tmp_path / "eval_test.db"
    cfg = load_config(user_path=tmp_path / "nonexistent_user.yaml")
    cfg.strategy.min_history_bars = 20
    cfg.strategy.enable_pretrade_gate = False
    db = QuantDB(db_path)

    dates = _make_trade_dates(90, start=date(2024, 1, 2))
    rng = np.random.default_rng(42)

    # Seed benchmark + 2 stocks
    bench_px = 3500.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.008, len(dates)))
    db.upsert_bars(
        [
            DailyBar(
                code="000300.SH",
                trade_date=d,
                raw_open=float(p),
                raw_high=float(p * 1.01),
                raw_low=float(p * 0.99),
                raw_close=float(p),
                adj_open=float(p),
                adj_high=float(p * 1.01),
                adj_low=float(p * 0.99),
                adj_close=float(p),
                volume=1_000_000.0,
                amount=10_000_000_000.0,
            )
            for d, p in zip(dates, bench_px)
        ]
    )

    for code, name, drift in (("600519.SH", "测试标的A", 0.0015), ("000858.SZ", "测试标的B", 0.0008)):
        db.upsert_watchlist(
            WatchlistItem(code=code, name=name, asset_type=AssetType.STOCK, limit_pct=0.10)
        )
        px = 100.0 * np.cumprod(1.0 + rng.normal(drift, 0.012, len(dates)))
        db.upsert_bars(
            [
                DailyBar(
                    code=code,
                    trade_date=d,
                    raw_open=float(p),
                    raw_high=float(p * 1.02),
                    raw_low=float(p * 0.98),
                    raw_close=float(p),
                    adj_open=float(p),
                    adj_high=float(p * 1.02),
                    adj_low=float(p * 0.98),
                    adj_close=float(p),
                    volume=50_000.0,
                    amount=500_000_000.0,
                )
                for d, p in zip(dates, px)
            ]
        )

    db.ensure_account("paper", "默认模拟盘", 200_000.0, cfg.get_account_config("paper").fees)
    svc = QuantService(config=cfg, db=db)

    # Seed paper NAV for last 20 trading days
    for idx, d in enumerate(dates[-20:]):
        eq = 200_000.0 * (1.0 + 0.001 * idx)
        db.upsert_nav("paper", d, cash=eq, market_value=0.0, total_equity=eq, daily_return=0.001)

    pbo_res = svc.run_cscv_pbo(
        start_date=dates[25],
        end_date=dates[-1],
        scoring_mode="alpha_static_pit",
        use_pit_snapshots=False,
        n_splits=6,
    )
    assert pbo_res.n_trials == 9
    assert pbo_res.sufficient_data is True

    cap_res = svc.run_capacity_estimation(
        start_date=dates[25],
        end_date=dates[-1],
        scoring_mode="alpha_static_pit",
        use_pit_snapshots=False,
    )
    assert len(cap_res.tiers) >= 8

    drift_res = svc.run_paper_drift_monitor(
        account="paper",
        scoring_mode="alpha_static_pit",
        use_pit_snapshots=False,
    )
    assert drift_res.aligned_days == 20
    assert drift_res.status in ("HEALTHY", "WATCH", "DECAY_ALERT")

    # Bootstrap an active release so async job execution resolves production config cleanly
    ReleaseRepository(db).bootstrap_initial_release()
    job = AsyncJobRecord(
        job_id="job_eval_drift_1",
        job_type=JobType.RUN_PAPER_DRIFT_MONITOR.value,
        payload={"account": "paper", "scoring_mode": "alpha_static_pit", "use_pit_snapshots": False},
    )
    out = execute_job(job, db_path=db_path, infra_config=cfg)
    assert out["kind"] == "paper_drift_monitor"
    assert out["aligned_days"] == 20
