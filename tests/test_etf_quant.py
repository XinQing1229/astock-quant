"""独立 ETF 量化策略 (etf_quant) 单元测试与无前视泄漏检验。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from etf_quant.backtest import compute_etf_commission, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, ExecutionConfig, load_etf_config
from etf_quant.data import (
    CorporateActionEvent,
    MarketDataBundle,
    load_etf_data_from_sqlite,
    splice_index_history,
)
from etf_quant.engines import DualEngineCombiner
from etf_quant.experiments import build_ablation_variants, build_stage0_variants, run_variants
from etf_quant.paper import (
    apply_plan_fills,
    init_ledger,
    load_ledger,
    mark_to_market,
    plan_paper_rebalance,
    save_ledger,
    sync_corporate_actions,
)
from etf_quant.indicators import (
    annualized_volatility,
    atr_pct,
    downside_volatility,
    momentum_score,
    regression_slope_r2,
    solve_erc_weights,
    solve_inv_var_weights,
    solve_ivw_weights,
    volatility_percentile,
    volume_price_flow_factor,
)
from etf_quant.signal import generate_rebalance_plan


def _make_synthetic_bundle(
    n_days: int = 260,
    seed: int = 42,
) -> tuple[EtfStrategyConfig, MarketDataBundle]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2022-01-03", periods=n_days).strftime("%Y-%m-%d")
    codes = [
        "SH510300",
        "SH510880",
        "SZ159915",
        "SH513100",
        "SZ159941",
        "SH513500",
        "SZ159655",
        "SH518880",
        "SH511010",
        "SH511360",
        "SH512880",
        "SH512480",
    ]
    # Distinct drift & vol regimes per asset
    specs = {
        "SH510300": (0.0002, 0.011, 4.0),
        "SH510880": (0.0003, 0.008, 3.0),
        "SZ159915": (0.0004, 0.016, 2.5),
        "SH513100": (0.0007, 0.012, 1.5),
        "SZ159941": (0.0007, 0.012, 1.3),
        "SH513500": (0.0005, 0.010, 1.8),
        "SZ159655": (0.0005, 0.010, 1.5),
        "SH518880": (0.0004, 0.007, 5.0),
        "SH511010": (0.00015, 0.002, 100.0),
        "SH511360": (0.00008, 0.0003, 100.0),
        "SH512880": (0.0001, 0.018, 1.0),
        "SH512480": (0.0005, 0.019, 1.2),
    }

    adj_close = {}
    raw_open = {}
    raw_close = {}
    adj_high = {}
    adj_low = {}
    for code in codes:
        mu, sig, p0 = specs[code]
        rets = rng.normal(mu, sig, size=n_days)
        px = p0 * np.cumprod(1.0 + rets)
        adj_close[code] = px
        raw_close[code] = px
        raw_open[code] = px * (1.0 + rng.normal(0.0, 0.001, size=n_days))
        adj_high[code] = px * (1.0 + np.abs(rng.normal(0.0, 0.004, size=n_days)))
        adj_low[code] = px * (1.0 - np.abs(rng.normal(0.0, 0.004, size=n_days)))

    df_ac = pd.DataFrame(adj_close, index=dates)
    df_ro = pd.DataFrame(raw_open, index=dates)
    df_rc = pd.DataFrame(raw_close, index=dates)
    df_ah = pd.DataFrame(adj_high, index=dates)
    df_al = pd.DataFrame(adj_low, index=dates)
    df_amt = pd.DataFrame(1e8, index=dates, columns=codes)
    df_susp = pd.DataFrame(0, index=dates, columns=codes, dtype=int)
    df_prem = pd.DataFrame(np.nan, index=dates, columns=codes)

    cfg = load_etf_config()
    mid = min(n_days - 2, max(95, int(n_days * 0.72)))
    cfg.meta.start_date = dates[min(90, mid - 1)]
    cfg.meta.end_date = dates[-1]
    cfg.meta.is_end_date = dates[mid]
    cfg.meta.oos_start_date = dates[mid + 1]
    cfg.pools = {
        "P1_broad": ["SH510300", "SH510880", "SZ159915"],
        "P2_sector": ["SH512880", "SH512480"],
        "P3_cross_equity": ["SH510300", "SH510880", "SZ159915", "SH513100", "SH513500"],
        "P3_cross_asset": ["SH510300", "SH510880", "SZ159915", "SH513100", "SH513500", "SH518880"],
        "P4_hybrid": ["SH510300", "SH510880", "SZ159915", "SH513100", "SH518880", "SH512880", "SH512480"],
    }
    cfg.portfolio.min_listing_days = 60

    bundle = MarketDataBundle(
        adj_close=df_ac,
        adj_high=df_ah,
        adj_low=df_al,
        raw_open=df_ro,
        raw_close=df_rc,
        amount=df_amt,
        is_suspended=df_susp,
        premium_rates=df_prem,
    )
    return cfg, bundle


def test_indicators_precision_and_erc_equal_risk_contribution() -> None:
    # 1) Smooth exponential uptrend -> R^2 == 1.0, positive slope
    t = np.arange(30, dtype=float)
    smooth = pd.Series(np.exp(0.002 * t))
    slope, r2 = regression_slope_r2(smooth, window=25)  # type: ignore[misc]
    assert r2 > 0.9999
    assert slope > 0.50

    # 2) Downside vol ignores pure uptrend days
    dvol = downside_volatility(smooth, window=25)
    assert dvol is not None and dvol < 1e-4

    # 3) ATR% & volatility percentile
    high = smooth * 1.01
    low = smooth * 0.99
    ap = atr_pct(high, low, smooth, window=14)
    assert ap is not None and 0.015 < ap < 0.025

    rng = np.random.default_rng(7)
    noisy = pd.Series(100.0 * np.cumprod(1.0 + rng.normal(0.0, 0.01, size=300)))
    vp = volatility_percentile(noisy, vol_window=20, history_window=252)
    assert vp is not None and 0.0 <= vp <= 1.0

    # 4) IVW with bond cap strictly respects cap
    ivw = solve_ivw_weights({"BOND": 0.03, "GOLD": 0.12, "EQ": 0.22}, caps={"BOND": 0.50})
    assert abs(sum(ivw.values()) - 1.0) < 1e-9
    assert ivw["BOND"] <= 0.50 + 1e-9

    # 5) Unconstrained ERC achieves equal marginal risk contributions
    rets = pd.DataFrame(
        {
            "A": rng.normal(0, 0.005, 120),
            "B": rng.normal(0, 0.015, 120),
            "C": rng.normal(0, 0.025, 120),
        }
    )
    w_erc = solve_erc_weights(rets)
    assert abs(sum(w_erc.values()) - 1.0) < 1e-9
    # Lower vol asset must get higher ERC weight
    assert w_erc["A"] > w_erc["B"] > w_erc["C"]

    # 6) All momentum score variants work
    for m in ("slope_r2", "sharpe", "sortino", "composite_20_60", "raw_momentum"):
        val = momentum_score(noisy, method=m, lookback_days=25)
        assert val is not None and np.isfinite(val)

    # 7) Volume-price flow factor rewards up-volume and penalizes down-volume
    px_osc = pd.Series([10.0 * (1.02 if i % 2 == 1 else 0.99) ** (i // 2 + 1) for i in range(30)])
    # Construct alternating +2% up days and -1% down days
    vals = [10.0]
    amts_bull = [1e8]
    amts_bear = [1e8]
    for i in range(1, 30):
        if i % 2 == 1:
            vals.append(vals[-1] * 1.02)
            amts_bull.append(5e8)
            amts_bear.append(1e8)
        else:
            vals.append(vals[-1] * 0.99)
            amts_bull.append(1e8)
            amts_bear.append(5e8)
    s_px = pd.Series(vals)
    f_bull = volume_price_flow_factor(s_px, pd.Series(amts_bull), window=20, mode="vol_weighted_ret")
    f_bear = volume_price_flow_factor(s_px, pd.Series(amts_bear), window=20, mode="vol_weighted_ret")
    assert f_bull is not None and f_bear is not None and f_bull > 0.0 and f_bear < 0.0
    u_bull = volume_price_flow_factor(s_px, pd.Series(amts_bull), window=20, mode="ud_ratio")
    u_bear = volume_price_flow_factor(s_px, pd.Series(amts_bear), window=20, mode="ud_ratio")
    assert u_bull is not None and u_bear is not None and u_bull > u_bear


def test_no_lookahead_leakage() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=220, seed=11)
    check_idx = 150

    c1 = DualEngineCombiner(cfg)
    dec1 = c1.step(bundle, date_idx=check_idx, force=True)

    # Corrupt all future prices strictly after check_idx by 10x
    mut_ac = bundle.adj_close.copy()
    mut_ac.iloc[check_idx + 1 :] *= 10.0
    mut_ro = bundle.raw_open.copy()
    mut_ro.iloc[check_idx + 1 :] *= 10.0
    mut_rc = bundle.raw_close.copy()
    mut_rc.iloc[check_idx + 1 :] *= 10.0
    corrupted = MarketDataBundle(
        adj_close=mut_ac,
        adj_high=bundle.adj_high.copy(),
        adj_low=bundle.adj_low.copy(),
        raw_open=mut_ro,
        raw_close=mut_rc,
        amount=bundle.amount.copy(),
        is_suspended=bundle.is_suspended.copy(),
        premium_rates=bundle.premium_rates.copy(),
    )

    c2 = DualEngineCombiner(cfg)
    dec2 = c2.step(corrupted, date_idx=check_idx, force=True)

    assert dec1.target_weights == dec2.target_weights


def test_commission_min5_and_corporate_action_cash_dividend() -> None:
    exec_non_exempt = ExecutionConfig(commission_rate=0.0001, min_commission=5.0, exempt_min5=False)
    exec_exempt = ExecutionConfig(commission_rate=0.0001, min_commission=5.0, exempt_min5=True)
    assert compute_etf_commission(10000.0, exec_non_exempt) == 5.0
    assert compute_etf_commission(10000.0, exec_exempt) == 1.0
    assert compute_etf_commission(80000.0, exec_non_exempt) == 8.0

    # Verify dividend cash credit increases final NAV on synthetic backtest
    cfg, bundle = _make_synthetic_bundle(n_days=160, seed=3)
    cfg.core.cn_equity_mode = "hs300"
    cfg.satellite.enabled = False
    cfg.portfolio.core_weight = 1.0
    cfg.portfolio.satellite_weight = 0.0
    res_no_div = run_backtest(cfg, bundle)

    div_date = bundle.dates[120]
    bundle.corporate_actions["SH510300"] = {
        div_date: CorporateActionEvent(code="SH510300", ex_date=div_date, cash_dividend_per_share=0.5)
    }
    res_with_div = run_backtest(cfg, bundle)
    assert res_with_div.nav_series.iloc[-1] > res_no_div.nav_series.iloc[-1]


def test_premium_gate_reroutes_to_fallback() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=160, seed=5)
    idx = 130
    tdate = bundle.dates[idx]
    # Core holds SH513500; force 6% premium while same-index fallback SZ159655 has 0.5% premium
    bundle.premium_rates.loc[tdate, "SH513500"] = 0.06
    bundle.premium_rates.loc[tdate, "SZ159655"] = 0.005

    combiner = DualEngineCombiner(cfg)
    dec = combiner.step(bundle, date_idx=idx, current_weights={}, force=True)
    assert "SH513500" not in dec.target_weights
    assert dec.target_weights.get("SZ159655", 0.0) > 0.0
    assert any("premium_reroute(SH513500" in ev and "-> SZ159655" in ev for ev in dec.premium_events)


def test_four_pools_and_daily_trigger_and_signal_plan() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=220, seed=9)

    # All 4 satellite pools run cleanly
    for pool_name in ("P1_broad", "P2_sector", "P3_cross_asset", "P4_hybrid"):
        c = cfg.model_copy(deep=True)
        c.satellite.pool_name = pool_name
        res = run_backtest(c, bundle)
        assert len(res.nav_series) > 50
        assert res.full_metrics.max_drawdown >= 0.0
        gate = evaluate_gates(res)
        assert len(gate.checks) >= 6

    # Daily trigger mode with min_holding_days=5 runs and respects lot_size=100
    c_daily = cfg.model_copy(deep=True)
    c_daily.satellite.rebalance_freq = "daily_trigger"
    c_daily.satellite.min_holding_days = 5
    c_daily.satellite.exit_rank = 4
    res_daily = run_backtest(c_daily, bundle)
    assert all(t.shares % 100 == 0 for t in res_daily.trades)

    # Live signal plan generation produces valid 100-share orders
    plan = generate_rebalance_plan(cfg, bundle, current_positions={}, cash=100000.0)
    assert plan.total_equity == pytest.approx(100000.0)
    assert len(plan.orders) > 0
    assert all(o.delta_shares % 100 == 0 for o in plan.orders)


def test_all_ablation_ids_registered() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=180, seed=13)
    stage0 = run_variants(cfg, bundle, build_stage0_variants())
    assert len(stage0) == 3

    for i in range(1, 13):
        eid = f"E-{i:02d}"
        variants = build_ablation_variants(eid)
        assert len(variants) >= 2


@pytest.mark.skipif(not Path("data/quant.db").exists(), reason="Local quant.db not present")
def test_real_db_stage0_smoke() -> None:
    cfg = load_etf_config()
    codes = list(cfg.all_required_codes())
    data = load_etf_data_from_sqlite(
        cfg.meta.db_path,
        codes=codes,
        start_date=cfg.meta.start_date,
        end_date=cfg.meta.end_date,
    )
    res = run_backtest(cfg, data)
    assert res.full_metrics.trading_days > 2000
    assert res.is_metrics is not None
    assert res.oos_metrics is not None
    # All BUY orders strictly obey 100-share lot size (odd lots from ETF splits may be fully sold)
    assert all(t.shares % 100 == 0 for t in res.trades if t.side == "BUY")
    # v1.6.0 invariants: 0 overlap between Core & Satellite, inv_var with 50% single-asset cap
    core_set = set(cfg.core.active_codes())
    sat_set = set(cfg.satellite_pool_codes())
    assert core_set.isdisjoint(sat_set)
    assert core_set == {"SH510880", "SH513500", "SH518880"}
    assert "SH513100" in sat_set and "SH513500" not in sat_set
    assert cfg.core.weighting_method == "inv_var"
    assert cfg.core.max_asset_weight == pytest.approx(0.50)
    assert all(t.code not in ("SH511360", "SH511010") for t in res.trades)
    assert "SH518880" not in sat_set
    assert "SH510880" not in sat_set


def test_inv_var_weights_and_core_single_asset_cap() -> None:
    # Low-vol asset gets quadratic preference under inv_var, strictly bounded by cap
    vols = {"A": 0.05, "B": 0.20, "C": 0.30}
    w_uncapped = solve_inv_var_weights(vols)
    assert sum(w_uncapped.values()) == pytest.approx(1.0)
    assert w_uncapped["A"] > 0.85

    w_capped = solve_inv_var_weights(vols, caps={"A": 0.55, "B": 0.55, "C": 0.55})
    assert sum(w_capped.values()) == pytest.approx(1.0)
    assert max(w_capped.values()) <= 0.55 + 1e-9
    assert w_capped["A"] == pytest.approx(0.55)
    assert w_capped["B"] > w_capped["C"]

    # End-to-end Core engine strictly honors max_asset_weight=0.55
    cfg, bundle = _make_synthetic_bundle(n_days=160, seed=7)
    combiner = DualEngineCombiner(cfg)
    dec = combiner.step(bundle, date_idx=130, force=True)
    assert max(dec.core_decision.weights.values()) <= 0.55 + 1e-9


def test_e10_holding_high_premium_active_rotation() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=160, seed=5)
    idx = 130
    tdate = bundle.dates[idx]
    # Existing Core holding SH513500 spikes to 9% premium (> 8% rotate threshold), same-index fallback SZ159655 is 0.5%
    bundle.premium_rates.loc[tdate, "SH513500"] = 0.09
    bundle.premium_rates.loc[tdate, "SZ159655"] = 0.005

    combiner = DualEngineCombiner(cfg)
    dec = combiner.step(
        bundle,
        date_idx=idx,
        current_weights={"SH513500": 0.20, "SH510880": 0.30, "SH518880": 0.50},
        force=True,
    )
    assert "SH513500" not in dec.target_weights
    assert dec.target_weights.get("SZ159655", 0.0) > 0.0
    assert any("premium_rotate_holding(SH513500" in ev and "-> SZ159655" in ev for ev in dec.premium_events)


def test_core_dynamic_effective_deadband_aligns_with_min_trade_amount() -> None:
    from etf_quant.engines import create_etf_combiner

    cfg, bundle = _make_synthetic_bundle(n_days=180, seed=17)
    cfg.meta.engine_version = "v1.7"
    cfg.core.drift_deadband = 0.04
    cfg.portfolio.core_weight = 0.75
    cfg.portfolio.satellite_weight = 0.25
    cfg.portfolio.min_trade_amount = 3000.0

    # Find a month-end index >= 100
    me_indices = [i for i in range(100, len(bundle.dates) - 1) if bundle.is_period_end(i, "monthly")]
    assert len(me_indices) >= 2
    idx0, idx1 = me_indices[0], me_indices[1]

    comb = create_etf_combiner(cfg)
    dec0 = comb.step(bundle, date_idx=idx0, current_weights={}, force=True, current_equity=100000.0)
    assert dec0.core_decision.rebalanced is True

    # Probe target weights at idx1 by calling forced on a clone
    comb_probe = create_etf_combiner(cfg)
    dec_probe = comb_probe.step(bundle, date_idx=idx1, current_weights={}, force=True, current_equity=100000.0)
    tgt_core = dict(dec_probe.core_decision.weights)
    assert len(tgt_core) == 3

    # Construct current_weights with exact 5.0% Core-internal drift (between 4% static deadband and 6.67% dynamic floor at 60k equity)
    codes = list(tgt_core.keys())
    drifted_core = dict(tgt_core)
    drifted_core[codes[0]] = max(0.0, drifted_core[codes[0]] - 0.05)
    drifted_core[codes[1]] = drifted_core[codes[1]] + 0.05
    cur_w_account = {c: 0.75 * w for c, w in drifted_core.items()}

    # At 60k equity: core_budget = 45k -> min_trade/core_budget = 6.67% > 5.0% drift -> must skip rebalance!
    dec_small = comb.step(bundle, date_idx=idx1, current_weights=cur_w_account, force=False, current_equity=60000.0)
    assert dec_small.core_decision.rebalanced is False
    assert dec_small.core_decision.reason.startswith("within_deadband(")
    assert dec_small.core_decision.diagnostics["effective_deadband"] == pytest.approx(3000.0 / 45000.0, abs=1e-6)

    # At 500k equity: core_budget = 375k -> dynamic floor = 0.8% < 4% static deadband < 5.0% drift -> must rebalance!
    dec_large = comb.step(bundle, date_idx=idx1, current_weights=cur_w_account, force=False, current_equity=500000.0)
    assert dec_large.core_decision.rebalanced is True


def test_e10_same_index_fallbacks_preserve_zero_overlap_and_single_etf_cap() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=160, seed=23)
    assert cfg.fallback_code("SH513100") == "SZ159941"
    assert cfg.fallback_code("SZ159941") == "SH513100"
    assert cfg.fallback_code("SH513500") == "SZ159655"
    assert cfg.fallback_code("SZ159655") == "SH513500"

    idx = 130
    tdate = bundle.dates[idx]
    # Simulate BOTH Core holding SH513500 and Satellite picking SH513100 while SH513100 has 6% premium
    bundle.premium_rates.loc[tdate, "SH513100"] = 0.06
    bundle.premium_rates.loc[tdate, "SZ159941"] = 0.005
    bundle.premium_rates.loc[tdate, "SH513500"] = 0.005

    combiner = DualEngineCombiner(cfg)
    merged, events = combiner._apply_premium_gate(
        bundle,
        date_idx=idx,
        target_weights={"SH513500": 0.30, "SH513100": 0.25, "SH510880": 0.25, "SH518880": 0.20},
        current_weights={"SH513500": 0.30, "SH510880": 0.25, "SH518880": 0.20},
    )
    # SH513100 reroutes to same-index SZ159941 and NEVER stacks onto Core's SH513500
    assert merged.get("SH513500", 0.0) == pytest.approx(0.30)
    assert merged.get("SZ159941", 0.0) == pytest.approx(0.25)
    assert "SH513100" not in merged
    # Next day, if SZ159941 is already held and SH513100 premium dips to 2.5%, stay consolidated in SZ159941 (no ping-pong)
    bundle.premium_rates.loc[tdate, "SH513100"] = 0.025
    bundle.premium_rates.loc[tdate, "SZ159941"] = 0.015
    merged2, events2 = combiner._apply_premium_gate(
        bundle,
        date_idx=idx,
        target_weights={"SH513500": 0.30, "SH513100": 0.25, "SH510880": 0.25, "SH518880": 0.20},
        current_weights={"SH513500": 0.30, "SZ159941": 0.25, "SH510880": 0.25, "SH518880": 0.20},
    )
    assert merged2.get("SZ159941", 0.0) == pytest.approx(0.25)
    assert "SH513100" not in merged2
    assert events2 == []

    # Only if held fallback SZ159941 itself spikes > 8% while SH513100 is <= 3%, rotate back to SH513100
    bundle.premium_rates.loc[tdate, "SZ159941"] = 0.095
    merged3, events3 = combiner._apply_premium_gate(
        bundle,
        date_idx=idx,
        target_weights={"SH513500": 0.30, "SH513100": 0.25, "SH510880": 0.25, "SH518880": 0.20},
        current_weights={"SH513500": 0.30, "SZ159941": 0.25, "SH510880": 0.25, "SH518880": 0.20},
    )
    assert merged3.get("SH513100", 0.0) == pytest.approx(0.25)
    assert "SZ159941" not in merged3
    assert any("premium_rotate_holding(SZ159941" in ev and "-> SH513100" in ev for ev in events3)


def test_e12_same_close_and_idle_cash_yield_and_cash_defensive() -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=200, seed=21)
    assert cfg.portfolio.core_weight == pytest.approx(0.75)
    assert cfg.portfolio.satellite_weight == pytest.approx(0.25)
    assert cfg.satellite.defensive_mode == "cash"

    c_close = cfg.model_copy(deep=True)
    c_close.execution.fill_price_mode = "same_close_approx"
    r_close = run_backtest(c_close, bundle)
    assert len(r_close.nav_series) > 50
    assert all(t.code != "SH511360" for t in r_close.trades)

    c_idle0 = cfg.model_copy(deep=True)
    c_idle0.execution.idle_cash_annual_yield = 0.0
    c_idle2 = cfg.model_copy(deep=True)
    c_idle2.execution.idle_cash_annual_yield = 0.03
    r0 = run_backtest(c_idle0, bundle)
    r2 = run_backtest(c_idle2, bundle)
    assert r2.nav_series.iloc[-1] >= r0.nav_series.iloc[-1]


def test_paper_ledger_lifecycle_and_idempotent_dividends(tmp_path: Path) -> None:
    cfg, bundle = _make_synthetic_bundle(n_days=200, seed=31)
    ledger_file = tmp_path / "paper_etf.json"
    ld = init_ledger(ledger_file, initial_capital=100000.0)
    assert ld.cash == 100000.0
    assert ld.strategy_name == "etf_aggressive"

    sig_date = bundle.dates[130]
    fill_date = bundle.dates[131]
    plan = plan_paper_rebalance(ld, cfg, bundle, signal_date=sig_date)
    fills = apply_plan_fills(ld, cfg, plan, bundle, fill_date=fill_date)
    assert len(fills) > 0
    assert all(tr.commission >= 5.0 for tr in fills)  # 万2.5 不免5
    assert all(tr.shares % 100 == 0 for tr in fills)

    # Inject dividend on a held symbol after fill_date and verify idempotency
    held_code = next(iter(ld.positions.keys()))
    held_sh = ld.positions[held_code]
    ex_date = bundle.dates[140]
    bundle.corporate_actions[held_code] = {
        ex_date: CorporateActionEvent(code=held_code, ex_date=ex_date, cash_dividend_per_share=0.25)
    }
    cash_before = ld.cash
    ev1 = sync_corporate_actions(ld, bundle, up_to_date=bundle.dates[150])
    assert len(ev1) == 1
    assert ld.cash == pytest.approx(cash_before + held_sh * 0.25, abs=0.02)
    # Second sync must be idempotent
    ev2 = sync_corporate_actions(ld, bundle, up_to_date=bundle.dates[150])
    assert ev2 == []

    pt = mark_to_market(ld, bundle, as_of_date=bundle.dates[150])
    assert pt.total_equity > 0
    save_ledger(ld, ledger_file)
    reloaded = load_ledger(ledger_file)
    assert reloaded.positions == ld.positions
    assert len(reloaded.trades) == len(ld.trades)


@pytest.mark.skipif(not Path("data/quant.db").exists(), reason="Local quant.db not present")
def test_caliber_b_index_splicing_preserves_post_listing_prices() -> None:
    cfg = load_etf_config()
    data = load_etf_data_from_sqlite(
        cfg.meta.db_path,
        codes=["SH512100", "SH510300"],
        start_date="2016-01-01",
    )
    first_valid_1000 = data.adj_close["SH512100"].first_valid_index()
    assert first_valid_1000 is not None
    spliced = splice_index_history(
        data,
        db_path=cfg.meta.db_path,
        splice_map={"SH512100": "SH000852"},
        annual_fee_drag=0.005,
    )
    # Pre-listing bars are filled
    assert pd.notna(spliced.adj_close.loc["2016-01-04", "SH512100"])
    # Post-listing real ETF bars are strictly untouched
    post_orig = data.adj_close.loc[first_valid_1000:, "SH512100"]
    post_spliced = spliced.adj_close.loc[first_valid_1000:, "SH512100"]
    pd.testing.assert_series_equal(post_orig, post_spliced)


def test_ewma_yz_indicators_and_v17_no_lookahead() -> None:
    from etf_quant.engines import create_etf_combiner, list_etf_engine_versions
    from etf_quant.indicators import ewma_volatility_arr, ewma_yang_zhang_volatility_arr

    versions = list_etf_engine_versions()
    assert "v1.6" in versions and "v1.7" in versions

    # Verify EWMA Yang-Zhang strictly increases when overnight gaps widen
    n = 120
    rng = np.random.default_rng(42)
    base_rets = rng.normal(0.0003, 0.008, size=n)
    c = 100.0 * np.cumprod(1.0 + base_rets)
    o_calm = np.r_[c[0], c[:-1] * (1.0 + rng.normal(0.0, 0.001, size=n - 1))]
    o_gappy = np.r_[c[0], c[:-1] * (1.0 + rng.normal(0.0, 0.015, size=n - 1))]
    h_calm = np.maximum(o_calm, c) * 1.004
    l_calm = np.minimum(o_calm, c) * 0.996
    h_gappy = np.maximum(o_gappy, c) * 1.004
    l_gappy = np.minimum(o_gappy, c) * 0.996

    v_ewma = ewma_volatility_arr(c, halflife=15.0, min_window=60)
    v_calm = ewma_yang_zhang_volatility_arr(o_calm, h_calm, l_calm, c, halflife=15.0, min_window=60)
    v_gappy = ewma_yang_zhang_volatility_arr(o_gappy, h_gappy, l_gappy, c, halflife=15.0, min_window=60)
    assert v_ewma is not None and v_ewma > 0.0
    assert v_calm is not None and v_gappy is not None
    assert v_gappy > v_calm * 1.4

    # Strict no-lookahead test for v1.7 engine
    cfg, bundle = _make_synthetic_bundle(n_days=220, seed=19)
    cfg.meta.engine_version = "v1.7"
    comb = create_etf_combiner(cfg)
    assert comb.__class__.__name__ == "EwmaYzDualEngineCombiner"

    check_idx = 160
    dec_orig = comb.step(bundle, check_idx, force=True)

    # Perturb future bars strictly after check_idx (keep adj_open identical on <= check_idx)
    mod_close = bundle.adj_close.copy()
    mod_high = bundle.adj_high.copy()
    mod_low = bundle.adj_low.copy()
    mod_open = bundle.adj_close.copy()
    mod_close.iloc[check_idx + 1 :] *= 2.5
    mod_high.iloc[check_idx + 1 :] *= 2.8
    mod_low.iloc[check_idx + 1 :] *= 0.4
    mod_open.iloc[check_idx + 1 :] *= 1.9
    mod_bundle = MarketDataBundle(
        adj_close=mod_close,
        adj_high=mod_high,
        adj_low=mod_low,
        raw_open=bundle.raw_open,
        raw_close=bundle.raw_close,
        amount=bundle.amount,
        is_suspended=bundle.is_suspended,
        adj_open=mod_open,
    )
    comb.reset()
    dec_mod = comb.step(mod_bundle, check_idx, force=True)
    assert dec_orig.target_weights == pytest.approx(dec_mod.target_weights, abs=1e-12)


@pytest.mark.skipif(not Path("data/quant.db").exists(), reason="Local quant.db not present")
def test_real_db_v17_passes_all_gates_and_beats_v16() -> None:
    from copy import deepcopy

    cfg_v17 = load_etf_config()
    assert cfg_v17.meta.engine_version == "v1.7"
    data = load_etf_data_from_sqlite(
        cfg_v17.meta.db_path,
        codes=cfg_v17.all_required_codes(),
        start_date=cfg_v17.meta.start_date,
    )
    assert data.adj_open is not None and not data.adj_open.empty

    cfg_v16 = deepcopy(cfg_v17)
    cfg_v16.meta.engine_version = "v1.6"

    res16 = run_backtest(cfg_v16, data)
    res17 = run_backtest(cfg_v17, data)
    cfg_v17_stress = deepcopy(cfg_v17)
    cfg_v17_stress.execution.slippage_rate = 0.0010
    res17_stress = run_backtest(cfg_v17_stress, data)

    gate17 = evaluate_gates(res17, stress_result=res17_stress)
    assert gate17.passed, f"v1.7 failed gates: {gate17.checks}"
    assert res17.full_metrics.sharpe > res16.full_metrics.sharpe
    assert res17.full_metrics.max_drawdown < res16.full_metrics.max_drawdown


def test_v18_satvol_no_lookahead_and_vol_scaling_bounds() -> None:
    from etf_quant.engines import create_etf_combiner, list_etf_engine_versions

    versions = list_etf_engine_versions()
    assert "v1.8-satvol" in versions and "v1.7" in versions

    cfg, bundle = _make_synthetic_bundle(n_days=220, seed=29)
    cfg.meta.engine_version = "v1.8-satvol"
    comb = create_etf_combiner(cfg)
    assert comb.__class__.__name__ == "EwmaYzSatVolDualEngineCombiner"

    check_idx = 160
    dec_orig = comb.step(bundle, check_idx, force=True)
    # Scaling never leverages above 1.0
    assert sum(dec_orig.satellite_decision.weights.values()) <= 1.0 + 1e-9
    for sc in dec_orig.satellite_decision.diagnostics.get("sat_vol_scales", {}).values():
        assert 0.0 < float(sc) <= 1.0

    # Strict no-lookahead check
    mod_close = bundle.adj_close.copy()
    mod_high = bundle.adj_high.copy()
    mod_low = bundle.adj_low.copy()
    mod_close.iloc[check_idx + 1 :] *= 2.5
    mod_high.iloc[check_idx + 1 :] *= 2.8
    mod_low.iloc[check_idx + 1 :] *= 0.4
    mod_bundle = MarketDataBundle(
        adj_close=mod_close,
        adj_high=mod_high,
        adj_low=mod_low,
        raw_open=bundle.raw_open,
        raw_close=bundle.raw_close,
        amount=bundle.amount,
        is_suspended=bundle.is_suspended,
    )
    comb.reset()
    dec_mod = comb.step(mod_bundle, check_idx, force=True)
    assert dec_orig.target_weights == pytest.approx(dec_mod.target_weights, abs=1e-12)


@pytest.mark.skipif(not Path("data/quant.db").exists(), reason="Local quant.db not present")
def test_real_db_v18_satvol_passes_all_gates_and_beats_v17() -> None:
    from copy import deepcopy

    cfg_v17 = load_etf_config()
    data = load_etf_data_from_sqlite(
        cfg_v17.meta.db_path,
        codes=cfg_v17.all_required_codes(),
        start_date=cfg_v17.meta.start_date,
    )
    cfg_v18 = deepcopy(cfg_v17)
    cfg_v18.meta.engine_version = "v1.8-satvol"

    res17 = run_backtest(cfg_v17, data)
    res18 = run_backtest(cfg_v18, data)
    cfg_v18_stress = deepcopy(cfg_v18)
    cfg_v18_stress.execution.slippage_rate = 0.0010
    res18_stress = run_backtest(cfg_v18_stress, data)

    gate18 = evaluate_gates(res18, stress_result=res18_stress)
    assert gate18.passed, f"v1.8-satvol failed gates: {gate18.checks}"
    assert res18.full_metrics.sharpe > res17.full_metrics.sharpe
    assert res18.full_metrics.max_drawdown < res17.full_metrics.max_drawdown
    assert res18.oos_metrics is not None and res17.oos_metrics is not None
    assert res18.oos_metrics.sharpe > res17.oos_metrics.sharpe


def test_v18_satvol_repeat_same_day_hold_does_not_double_scale() -> None:
    from etf_quant.engines import create_etf_combiner

    cfg, bundle = _make_synthetic_bundle(n_days=220, seed=29)
    cfg.meta.engine_version = "v1.8-satvol"
    cfg.satellite.rebalance_freq = "every_2d"
    comb = create_etf_combiner(cfg)

    check_idx = 160
    dec1 = comb.sat_engine.compute_target_weights(bundle, check_idx, force=False)
    assert dec1.weights
    # Calling again on the exact same date_idx hits hold_every_2d short-circuit; must NOT double-scale
    dec2 = comb.sat_engine.compute_target_weights(bundle, check_idx, force=False)
    assert dec2.reason == "hold_every_2d"
    assert dec2.rebalanced is False
    assert dec2.weights == pytest.approx(dec1.weights, abs=1e-12)
