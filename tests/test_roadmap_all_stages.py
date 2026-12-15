"""Comprehensive verification suite for all 5 stages (10 items) in docs/项目改造文档.md."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig
from astock_quant.core.decimal_money import (
    compute_settlement_cash_flow,
    round_money,
    round_price,
)
from astock_quant.jobs.registry import JobType, resolve_job_spec
from astock_quant.models import (
    AssetType,
    CorporateAction,
    OrderSide,
    SignalInsight,
    StopLossCooldown,
    SystemHealthLevel,
)
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.research.bias_audit import (
    run_lookahead_audit,
    run_warmup_sensitivity_audit,
)
from astock_quant.research.implementation_shortfall import compute_implementation_shortfall
from astock_quant.research.signal_store import (
    SignalArtifactKey,
    SignalRecordPayload,
    SignalRecordStore,
    compute_two_layer_signal_attribution,
)
from astock_quant.research.slippage_models import (
    VolumeShareSlippageModel,
    estimate_capacity_sharpe_decay,
)
from astock_quant.services.health_aggregator import (
    evaluate_system_health,
    format_webhook_health_prefix,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.ledger_integrity import verify_account_ledger_integrity
from astock_quant.strategy.factors.cache import FactorCacheKey, FactorExpressionCache
from astock_quant.strategy.ml_pipeline import DissimilarityIndexGate, MLFeaturePipeline
from astock_quant.strategy.model_artifacts import ModelArtifactStore
from astock_quant.strategy.protections import (
    AccountDrawdownGuard,
    ConsecutiveLossGuard,
    ProtectionManager,
    StopLossCooldownProtection,
)
from astock_quant.strategy.risk_pipeline import (
    MaxDrawdownDeleverageOverlay,
    MaxSectorExposureOverlay,
    QDIIPremiumCapOverlay,
    RiskOverlayPipeline,
    UniverseFilterPipeline,
)
from etf_quant.config import EtfStrategyConfig
from etf_quant.engines import (
    compute_shrunk_risk_parity_weights,
    create_etf_combiner,
    list_etf_engine_versions,
)


# ---------------------------------------------------------------------------
# Stage 1: Ledger replay integrity + LookaheadAudit & WarmupSensitivityAudit
# ---------------------------------------------------------------------------


def test_ledger_integrity_replay_and_tamper_detection(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "quant.db")
    db.ensure_account("paper", "模拟盘", 100_000.0, FeeConfig())

    # Record a deposit (+20000), a buy (-50010, 1000 shares), and a dividend (+1000)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO cash_flows (account, flow_date, amount, shares_delta, unit_nav, note, created_at) "
            "VALUES ('paper', '2026-01-02', 20000.0, 20000.0, 1.0, 'deposit', '2026-01-02T09:00:00')"
        )
        conn.execute(
            "INSERT INTO trades (account, trade_date, code, name, asset_type, side, shares, price, "
            "gross_amount, commission, stamp_duty, transfer_fee, total_fee, net_cash_flow, note, created_at) "
            "VALUES ('paper', '2026-01-03', 'SH510300', '沪深300ETF', 'etf', 'BUY', 1000, 50.0, "
            "50000.0, 10.0, 0.0, 0.0, 10.0, -50010.0, 'buy', '2026-01-03T10:00:00')"
        )
        conn.execute(
            "INSERT INTO corporate_actions (code, ex_date, cash_dividend_per_share, bonus_shares_ratio, source, note, updated_at) "
            "VALUES ('SH510300', '2026-01-05', 1.0, 0.0, 'provider', 'div', '2026-01-05T08:00:00')"
        )
        conn.execute(
            "INSERT INTO applied_corporate_actions (account, code, ex_date, applied_at) "
            "VALUES ('paper', 'SH510300', '2026-01-05', '2026-01-05T09:00:00')"
        )
        # Expected cash = 100000 + 20000 - 50010 + 1000 = 70990.0; expected shares = 1000
        conn.execute("UPDATE accounts SET cash = 70990.0 WHERE account = 'paper'")
        conn.execute(
            "INSERT INTO positions (account, code, name, asset_type, total_shares, available_shares, avg_cost, entry_date) "
            "VALUES ('paper', 'SH510300', '沪深300ETF', 'etf', 1000, 1000, 49.01, '2026-01-03')"
        )

    rep_ok = verify_account_ledger_integrity(db, "paper")
    assert rep_ok.ok is True
    assert rep_ok.events_replayed == 3
    assert rep_ok.cash_diff == pytest.approx(0.0)

    # Tamper cash (+50) and shares (+100) -> verifier MUST catch both
    with db.transaction() as conn:
        conn.execute("UPDATE accounts SET cash = 71040.0 WHERE account = 'paper'")
        conn.execute("UPDATE positions SET total_shares = 1100 WHERE account = 'paper' AND code = 'SH510300'")

    rep_bad = verify_account_ledger_integrity(db, "paper")
    assert rep_bad.ok is False
    assert rep_bad.cash_diff == pytest.approx(50.0)
    assert len(rep_bad.position_diffs) == 1
    assert rep_bad.position_diffs[0].diff_shares == 100


def test_lookahead_audit_and_warmup_sensitivity_audit() -> None:
    dates = pd.date_range("2025-01-01", periods=160, freq="B").strftime("%Y-%m-%d").tolist()
    close = np.linspace(10.0, 25.0, len(dates)) + np.sin(np.arange(len(dates)) / 5.0)
    df = pd.DataFrame({"trade_date": dates, "adj_close": close})

    def compute_with_leak(bars: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        out = {}
        for code, b in bars.items():
            res = pd.DataFrame({"trade_date": b["trade_date"]})
            res["clean_ma5"] = b["adj_close"].rolling(5).mean()
            res["leaky_future"] = b["adj_close"].shift(-1) / b["adj_close"] - 1.0
            out[code] = res
        return out

    report = run_lookahead_audit({"SH600519": df}, compute_with_leak, check_dates=[dates[60], dates[100]])
    assert report.passed is False
    assert report.violating_columns == ["leaky_future"]

    def compute_clean(bars: dict[str, pd.DataFrame]) -> dict[str, pd.DataFrame]:
        return {
            c: pd.DataFrame({"trade_date": b["trade_date"], "clean_ma5": b["adj_close"].rolling(5).mean()})
            for c, b in bars.items()
        }

    report_clean = run_lookahead_audit({"SH600519": df}, compute_clean, check_dates=[dates[60], dates[100]])
    assert report_clean.passed is True

    # Warmup sensitivity audit on EMA20
    def compute_ema(sub: pd.DataFrame) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "trade_date": sub["trade_date"],
                "ema20": sub["adj_close"].ewm(span=20, adjust=False).mean(),
            }
        )

    w_rep = run_warmup_sensitivity_audit(df, compute_ema, eval_date=dates[-1], warmup_windows=(25, 80, 150))
    assert len(w_rep.entries) == 2
    # 80-day warmup should converge tightly to 150-day baseline for span=20 EMA
    e80 = [e for e in w_rep.entries if e.warmup_days == 80][0]
    assert e80.converged is True

    spec = resolve_job_spec("bias_audit")
    assert spec is not None and spec.canonical_type == JobType.RUN_BIAS_AUDIT


# ---------------------------------------------------------------------------
# Stage 2: SignalRecordStore & Two-Layer Attribution
# ---------------------------------------------------------------------------


def test_signal_record_store_and_two_layer_attribution(tmp_path: Path) -> None:
    store = SignalRecordStore(cache_dir=tmp_path / "signals")
    key1 = SignalArtifactKey("alpha_ml", bars_revision=10, pit_fingerprint="p1", factor_config_hash="f1", model_config_hash="m1")
    payload = SignalRecordPayload(
        dates=["2026-01-05", "2026-01-06"],
        codes=["SH600519", "SZ000858"],
        pred_z=np.array([[1.2, -0.8], [0.5, 0.9]], dtype=np.float64),
        metadata={"model": "lgbm"},
    )
    store.save(key1, payload)

    loaded = store.load(key1)
    assert loaded is not None
    assert np.allclose(loaded.pred_z, payload.pred_z, atol=1e-12)

    # New bars_revision misses cache automatically and prune_stale cleans old files
    key2 = SignalArtifactKey("alpha_ml", bars_revision=11, pit_fingerprint="p1", factor_config_hash="f1", model_config_hash="m1")
    assert store.load(key2) is None
    assert store.prune_stale(current_bars_revision=11) == 1

    insights = [
        SignalInsight(code="SH600519", as_of_date="2026-01-05", source_engine="alpha_ml", direction=1, score=1.5, confidence=1.0),
        SignalInsight(code="SZ000858", as_of_date="2026-01-05", source_engine="alpha_ml", direction=1, score=0.8, confidence=1.0),
        SignalInsight(code="SH510300", as_of_date="2026-01-05", source_engine="etf_core", direction=1, score=0.3, confidence=1.0),
    ]
    fwd = {("2026-01-05", "SH600519"): 0.03, ("2026-01-05", "SZ000858"): 0.01, ("2026-01-05", "SH510300"): -0.005}
    attr = compute_two_layer_signal_attribution(
        insights,
        fwd,
        realized_portfolio_return_bps=80.0,
        gate_block_impact_bps=-10.0,
        constraint_impact_bps=-15.0,
        slippage_and_fee_impact_bps=-11.667,
    )
    assert attr.evaluated_count == 3
    assert attr.signal_rank_ic_mean == pytest.approx(1.0)
    assert attr.signal_mean_return_bps == pytest.approx(116.667, abs=0.01)
    assert attr.implementation_gap_bps == pytest.approx(80.0 - 116.667, abs=0.01)


# ---------------------------------------------------------------------------
# Stage 3: 3-state health aggregator & Decimal settlement precision
# ---------------------------------------------------------------------------


def test_system_health_three_states_and_decimal_settlement() -> None:
    h_ok = evaluate_system_health(run_date="2026-12-16")
    assert h_ok.level == SystemHealthLevel.HEALTHY
    assert h_ok.can_generate_decision is True and h_ok.can_auto_execute is True

    h_deg = evaluate_system_health(
        run_date="2026-12-16",
        cooled_down_providers=["hithink"],
        volume_ratio_degraded=True,
    )
    assert h_deg.level == SystemHealthLevel.DEGRADED
    assert h_deg.can_generate_decision is True
    assert format_webhook_health_prefix(h_deg) == "[降级运行] "

    h_fault = evaluate_system_health(
        run_date="2026-12-16",
        ledger_integrity_failures=["账户 paper 现金不平"],
    )
    assert h_fault.level == SystemHealthLevel.FAULTED
    assert h_fault.can_generate_decision is False and h_fault.can_auto_execute is False

    # Decimal quantization: ETF 0.001 tick, money 0.01 CNY, exact fee calculation
    assert round_price(1.2345, is_etf=True) == pytest.approx(1.235)
    assert round_price(10.125, is_etf=False) == pytest.approx(10.13)
    assert round_money(0.1 + 0.2) == pytest.approx(0.30)
    gross, net = compute_settlement_cash_flow("BUY", 1000, 1.2345, 5.0, is_etf=True)
    assert gross == pytest.approx(1235.0)
    assert net == pytest.approx(-1240.0)
    fb = calculate_fees(AssetType.ETF, OrderSide.BUY, 10000.0, FeeConfig())
    assert fb.total_fee == pytest.approx(fb.commission)


# ---------------------------------------------------------------------------
# Stage 4: MLFeaturePipeline + OOD, FactorExpressionCache, ProtectionManager, Slippage
# ---------------------------------------------------------------------------


def test_stage4_ml_pipeline_ood_factor_cache_protections_and_slippage(tmp_path: Path) -> None:
    rng = np.random.default_rng(42)
    X_train = rng.normal(0.0, 1.0, size=(200, 4))
    y_train = rng.normal(0.0, 0.02, size=(200,))
    y_train[0] = np.nan

    pipe = MLFeaturePipeline()
    X_l, y_l, mask = pipe.fit_learn(X_train, y_train)
    assert X_l.shape == (199, 4) and y_l.shape == (199,) and not mask[0]

    # Infer view NEVER drops rows even when inputs contain inf/nan
    X_live = np.array([[0.1, np.nan, 0.2, -0.3], [np.inf, 0.5, -0.1, 0.4]])
    X_i = pipe.transform_infer(X_live)
    assert X_i.shape == (2, 4) and np.all(np.isfinite(X_i))

    # OOD DissimilarityIndexGate: normal regime passes, extreme shift triggers OOD down-scaling
    gate = DissimilarityIndexGate(di_threshold=2.0).fit(X_train)
    normal_eval = gate.evaluate(rng.normal(0.0, 1.0, size=(20, 4)))
    assert normal_eval.ood_warning is False and normal_eval.confidence_scale == 1.0
    extreme_eval = gate.evaluate(rng.normal(8.0, 1.0, size=(20, 4)))
    assert extreme_eval.ood_warning is True and extreme_eval.confidence_scale < 1.0

    # Single-factor disk cache hits & invalidates on bars_revision change
    fcache = FactorExpressionCache(cache_dir=tmp_path / "factors")
    fkey = FactorCacheKey("mom20", "p0", "u0", bars_revision=5)
    calls = [0]

    def _calc():
        calls[0] += 1
        return np.ones((10, 5), dtype=np.float32)

    p1 = fcache.get_or_compute(fkey, _calc)
    p2 = fcache.get_or_compute(fkey, _calc)
    assert calls[0] == 1 and np.allclose(p1, p2)
    assert fcache.prune_stale(current_bars_revision=6) == 1

    # ProtectionManager: global drawdown, consecutive loss, and per-symbol cooldown
    pm = ProtectionManager(
        [
            StopLossCooldownProtection(),
            AccountDrawdownGuard(max_drawdown_pct=0.08, lookback_points=5, lock_days=5),
            ConsecutiveLossGuard(min_consecutive_losses=3, lock_days=3),
        ]
    )
    dd_dec = pm.check_global(trade_date="2026-03-01", nav_history=[1.0, 1.05, 0.95])
    assert dd_dec is not None and dd_dec.locked is True and dd_dec.rule_name == "account_drawdown_guard"
    # Auto-unlocks after lock_until
    assert pm.check_global(trade_date="2026-03-10", nav_history=[1.0, 1.02]) is None

    sym_dec = pm.check_symbol(
        code="SH600519",
        trade_date="2026-03-01",
        active_cooldown=StopLossCooldown(
            account="paper", code="SH600519", trigger_date="2026-02-28", cooldown_until="2026-03-05", reason="hard_stop"
        ),
    )
    assert sym_dec is not None and sym_dec.locked is True

    # Nonlinear VolumeShareSlippageModel capacity decay
    tiers = estimate_capacity_sharpe_decay(
        gross_annual_return=0.18,
        annual_volatility=0.15,
        annual_one_way_turnover=6.0,
        avg_positions=10,
        median_adv20=20_000_000.0,
        aum_tiers=(500_000.0, 5_000_000.0, 50_000_000.0),
        slippage_model=VolumeShareSlippageModel(base_bps=3.0, impact_coeff_bps=2500.0),
    )
    assert tiers[0].avg_slippage_bps < tiers[1].avg_slippage_bps < tiers[2].avg_slippage_bps
    assert tiers[0].net_sharpe > tiers[2].net_sharpe


# ---------------------------------------------------------------------------
# Stage 5: Funnel + RiskOverlay, ModelArtifactStore, IS Reconciliation, ETF v1.7-rp
# ---------------------------------------------------------------------------


def test_stage5_pipeline_model_artifacts_is_reconciliation_and_etf_v17_rp(tmp_path: Path) -> None:
    # Universe funnel audit
    funnel = (
        UniverseFilterPipeline()
        .add_stage("st_filter", lambda cs: ([c for c in cs if c != "SH600001"], {"SH600001": "ST"}))
        .add_stage("adv_filter", lambda cs: ([c for c in cs if c != "SZ000002"], {"SZ000002": "LOW_ADV"}))
        .run(["SH600519", "SH600001", "SZ000002", "SH510300"])
    )
    assert funnel.initial_count == 4 and funnel.final_count == 2
    assert funnel.final_codes == ["SH600519", "SH510300"]

    # Pure RiskOverlayPipeline
    overlay = RiskOverlayPipeline(
        [
            QDIIPremiumCapOverlay(block_premium_rate=0.03),
            MaxSectorExposureOverlay(max_sector_weight=0.40),
            MaxDrawdownDeleverageOverlay(trigger_drawdown=0.08, target_scale=0.5),
        ]
    )
    filtered_w = overlay.apply(
        {"A": 0.30, "B": 0.30, "QDII": 0.40},
        context={
            "sector_map": {"A": "Tech", "B": "Tech"},
            "premium_rates": {"QDII": 0.05},
            "current_drawdown": 0.10,
        },
    )
    assert "QDII" not in filtered_w
    assert filtered_w["A"] == pytest.approx(0.10) and filtered_w["B"] == pytest.approx(0.10)

    # ModelArtifactStore promotion & rollback on failed ICIR gate
    mstore = ModelArtifactStore(store_dir=tmp_path / "artifacts")
    m1, ok1 = mstore.register_and_maybe_promote(
        release_id=1,
        as_of_date="2026-01-31",
        train_start="2024-01-01",
        train_end="2026-01-20",
        val_icir=0.65,
        min_icir_gate=0.30,
        weights_payload={"w": [0.4, 0.6]},
    )
    assert ok1 is True and m1.active is True
    m2, ok2 = mstore.register_and_maybe_promote(
        release_id=1,
        as_of_date="2026-04-30",
        train_start="2024-04-01",
        train_end="2026-04-20",
        val_icir=0.10,
        min_icir_gate=0.30,
        weights_payload={"w": [0.9, 0.1]},
    )
    assert ok2 is False and m2.active is False
    active = mstore.get_active(release_id=1)
    assert active is not None and active[0].artifact_id == m1.artifact_id

    # Implementation Shortfall reconciliation
    is_rep = compute_implementation_shortfall(
        account="paper",
        release_id=1,
        paper_weights_by_date={"2026-02-01": {"SH510300": 0.5}},
        backtest_weights_by_date={"2026-02-01": {"SH510300": 0.5}},
        paper_fills=[{"trade_date": "2026-02-01", "code": "SH510300", "side": "BUY", "price": 4.004, "shares": 1000}],
        backtest_ref_prices={("2026-02-01", "SH510300"): 4.000},
        paper_cum_return=0.048,
        backtest_cum_return=0.050,
    )
    assert is_rep.signal_alignment_ratio == 1.0
    assert is_rep.weighted_shortfall_bps == pytest.approx(10.0, abs=0.01)
    assert is_rep.nav_tracking_gap_bps == pytest.approx(-20.0, abs=0.01)

    # ETF v1.7-rp candidate engine registered cleanly alongside untouched v1.6
    versions = list_etf_engine_versions()
    assert "v1.6" in versions and "v1.7-rp" in versions
    cfg_rp = EtfStrategyConfig()
    cfg_rp.meta.engine_version = "v1.7-rp"
    comb = create_etf_combiner(cfg_rp)
    assert comb.__class__.__name__ == "RiskParityDualEngineCombiner"

    rng = np.random.default_rng(7)
    r_low = rng.normal(0.0, 0.005, size=80)
    r_high = rng.normal(0.0, 0.025, size=80)
    r_mid = rng.normal(0.0, 0.012, size=80)
    w_rp = compute_shrunk_risk_parity_weights(np.column_stack([r_low, r_high, r_mid]), max_weight=0.50)
    assert np.isclose(np.sum(w_rp), 1.0)
    assert np.max(w_rp) <= 0.50 + 1e-9
    # Lowest-vol asset receives higher weight than highest-vol asset
    assert w_rp[0] > w_rp[1]
