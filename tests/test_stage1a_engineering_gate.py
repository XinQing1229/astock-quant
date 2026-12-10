from __future__ import annotations

from unittest.mock import MagicMock

import pandas as pd
import pytest

from astock_quant.config import AppConfig, FeeConfig, StrategyConfig, export_config_json_schema, load_config
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestMetrics,
    BacktestResult,
    FactorBreakdown,
    MarketRegime,
    RegimeStatus,
    RiskEvaluation,
    RiskEventRecord,
    SignalAction,
    SignalResult,
    WalkForwardResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.risk_model import resolve_local_cov_top_k
from astock_quant.research.experiments import (
    build_experiment_record,
    build_walk_forward_experiment_record,
)
from astock_quant.services.decision_service import DecisionServiceMixin
from astock_quant.services.diagnostics_service import DiagnosticsAndDtoServiceMixin
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY


def _base_config() -> AppConfig:
    return load_config()


def _make_buy_signal(
    code: str,
    price: float,
    score: float = 88.0,
    trade_date: str = "2026-12-08",
) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=AssetType.STOCK,
        trade_date=trade_date,
        mode="preclose",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=SignalAction.BUY,
        score=score,
        breakdown=FactorBreakdown(
            trend_quality_score=85.0,
            tail_stability_score=85.0,
            volume_price_score=85.0,
            pullback_score=85.0,
            total_score=score,
            reasons=["高分买入"],
        ),
        risk=RiskEvaluation(
            can_buy_today=True,
            can_sell_today=True,
        ),
        atr_raw=round(price * 0.025, 4),
        use_market_regime=True,
        benchmark_code="SH000300",
    )


def _bull_regime(trade_date: str = "2026-12-08") -> RegimeStatus:
    return RegimeStatus(
        trade_date=trade_date,
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=4000.0,
        ma20=3900.0,
        ma60=3800.0,
        ret_10d=0.03,
        ret_20d=0.05,
        max_total_exposure=1.0,
        buy_threshold=60.0,
        summary="BULL",
    )


# ---------- L2: Dynamic Model History Window ----------


def test_l2_model_required_history_bars() -> None:
    bootstrap_strategies()
    cfg = _base_config()
    cfg.strategy.min_history_bars = 65
    cfg.strategy.icir_lookback_days = 120
    cfg.strategy.icir_horizon_days = 10
    cfg.strategy.ml_train_window_days = 500
    cfg.strategy.ml_horizon_days = 10
    cfg.strategy.preclose_tail_bars = 260

    assert ALPHA_MODEL_REGISTRY.required_history_bars("alpha_static", cfg) == 125
    assert ALPHA_MODEL_REGISTRY.required_history_bars("alpha_static_pit", cfg) == 125
    assert ALPHA_MODEL_REGISTRY.required_history_bars("alpha_ml", cfg) == 660
    assert ALPHA_MODEL_REGISTRY.required_history_bars("nonexistent_model", cfg) == 125


def test_l2_decision_service_does_not_truncate_ml_history() -> None:
    """Both preclose and review modes must request >= ml_train_window + ml_horizon + 150 bars."""
    cfg = _base_config()
    cfg.strategy.scoring_mode = "alpha_ml"
    cfg.strategy.preclose_tail_bars = 260
    cfg.strategy.ml_train_window_days = 500
    cfg.strategy.ml_horizon_days = 10

    captured_limits: list[int] = []

    class _DummyDecisionSvc(DecisionServiceMixin):
        def __init__(self, config: AppConfig) -> None:
            self.config = config
            self.db = MagicMock()
            self.market_data = MagicMock()

        def resolve_expected_close_date(self, reference_date=None):
            return None

        def _load_bars_for_decision(self, codes, tail_limit: int):
            captured_limits.append(int(tail_limit))
            raise StopIteration("captured")

    svc = _DummyDecisionSvc(cfg)
    items = [WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK)]

    for mode in ("preclose", "review"):
        with pytest.raises(StopIteration):
            svc._prepare_decision_market_context(
                items=items,
                mode=mode,
                eff_config=cfg,
                auto_sync=False,
                prefetched_quotes={} if mode == "preclose" else None,
            )

    assert captured_limits == [660, 660]


def test_l2_diagnostics_service_does_not_truncate_ml_history() -> None:
    cfg = _base_config()
    cfg.strategy.scoring_mode = "alpha_ml"
    cfg.strategy.preclose_tail_bars = 260
    cfg.strategy.ml_train_window_days = 500
    cfg.strategy.ml_horizon_days = 10

    captured: list[int] = []

    class _DummyDiagSvc(DiagnosticsAndDtoServiceMixin):
        def __init__(self, config: AppConfig) -> None:
            self.config = config
            self.db = MagicMock()
            self.market_data = MagicMock()
            self.market_data.get_bars.return_value = pd.DataFrame()
            self.db.get_tail_bars_batch_df.side_effect = self._capture_tail

        def _capture_tail(self, codes, limit: int):
            captured.append(int(limit))
            raise StopIteration("captured")

        def _collect_tracked_items(self, account=None):
            return [WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK)]

        def get_symbol_bars(self, code, include_indicators=True):
            return pd.DataFrame({"trade_date": ["2026-12-08"], "raw_close": [1500.0]})

        def resolve_profile_name(self, profile_name=None):
            return "aggressive"

        def _resolve_item_benchmark(self, item):
            return "SH000300"

        def get_account_summary(self, account):
            return AccountSummary(
                account=account,
                label=account,
                initial_capital=100000.0,
                cash=100000.0,
                market_value=0.0,
                total_equity=100000.0,
                total_pnl=0.0,
                total_pnl_pct=0.0,
                position_ratio=0.0,
                positions=[],
            )

    svc = _DummyDiagSvc(cfg)
    with pytest.raises(StopIteration):
        svc.diagnose_symbol("SH600519", account="live")

    assert captured == [660]


# ---------- L7: Explicit ONE_LOT_EXCEEDS_CAP Risk Event ----------


@pytest.mark.parametrize("executable_only", [False, True])
def test_l7_one_lot_exceeds_cap_emits_risk_event_and_warning(executable_only: bool) -> None:
    cfg = _base_config()
    profile = cfg.profiles["aggressive"].model_copy(update={"max_single_weight": 0.25})
    summary = AccountSummary(
        account="live",
        label="实盘",
        initial_capital=100_000.0,
        cash=100_000.0,
        market_value=0.0,
        total_equity=100_000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
        positions=[],
    )
    # 300 RMB * 100 shares = 30,000 RMB (30% > 25% max_single_weight)
    sig_expensive = _make_buy_signal("SH600519", price=300.0, score=95.0)
    # 20 RMB * 100 shares = 2,000 RMB (2% <= 25%)
    sig_affordable = _make_buy_signal("SZ000001", price=20.0, score=88.0)

    risk_events: list[RiskEventRecord] = []
    plans = allocate_orders(
        signals=[sig_expensive, sig_affordable],
        summary=summary,
        regime=_bull_regime(),
        config=cfg,
        fee_config=FeeConfig(),
        profile=profile,
        risk_events=risk_events,
        executable_only=executable_only,
        is_rebalance_day=True,
    )

    cap_events = [e for e in risk_events if e.rule_name == "ONE_LOT_EXCEEDS_CAP"]
    assert len(cap_events) == 1
    assert cap_events[0].code == "SH600519"
    assert cap_events[0].action_taken == "BLOCK_BUY"
    assert cap_events[0].notional_amount == 30_000.0

    affordable_plan = next(p for p in plans if p.code == "SZ000001")
    assert affordable_plan.executable is True
    assert affordable_plan.delta_shares >= 100

    if not executable_only:
        exp_plan = next(p for p in plans if p.code == "SH600519")
        assert exp_plan.executable is False
        assert exp_plan.action == SignalAction.WAIT
        assert any("1手金额" in w and "单标上限" in w for w in exp_plan.warnings)


# ---------- Shared resolve_local_cov_top_k ----------


def test_resolve_local_cov_top_k_boundaries_and_pct() -> None:
    cfg = _base_config()
    cfg.strategy.enter_rank_top_k = 12
    cfg.strategy.exit_rank_top_k = 85
    cfg.strategy.enter_rank_pct = None
    cfg.strategy.exit_rank_pct = None

    assert resolve_local_cov_top_k(cfg, 0) == 0
    assert resolve_local_cov_top_k(cfg, -10) == 0
    assert resolve_local_cov_top_k(cfg, 15) == 15
    assert resolve_local_cov_top_k(cfg, 29) == 29
    assert resolve_local_cov_top_k(cfg, 1800) == 85

    cfg.strategy.enter_rank_pct = 0.025
    cfg.strategy.exit_rank_pct = 0.18
    assert resolve_local_cov_top_k(cfg, 1800) == 250

    cfg.strategy.exit_rank_pct = 0.12
    assert resolve_local_cov_top_k(cfg, 1000) == 120


# ---------- Config & Experiment Snapshot Sync ----------


def test_stage1a_config_defaults_and_schema_and_experiment_snapshot() -> None:
    strat = StrategyConfig()
    assert strat.filter_tradable_before_rank is False
    assert strat.min_swap_score_delta == 0.0
    assert strat.vol_targeting_active_deleverage is True
    assert strat.family_neutralize_strength == {}
    assert strat.icir_use_neutralized_label is False

    schema = export_config_json_schema()
    props = schema["sections"]["strategy"]["json_schema"]["properties"]
    ui_fields = {
        f
        for grp in schema["ui_schema"]["strategy"]["groups"]
        for f in grp["fields"]
    }
    expected_new = {
        "filter_tradable_before_rank",
        "min_swap_score_delta",
        "vol_targeting_active_deleverage",
        "family_neutralize_strength",
        "icir_use_neutralized_label",
        "enter_rank_pct",
        "exit_rank_pct",
    }
    assert expected_new.issubset(props.keys())
    assert expected_new.issubset(ui_fields)

    cfg = _base_config()
    cfg.strategy.filter_tradable_before_rank = True
    cfg.strategy.min_swap_score_delta = 10.0
    cfg.strategy.vol_targeting_active_deleverage = False
    cfg.strategy.family_neutralize_strength = {"trend_quality": 0.35}
    cfg.strategy.icir_use_neutralized_label = True

    dummy_metrics = BacktestMetrics(
        total_return=0.10,
        annual_return=0.10,
        max_drawdown=0.05,
        sharpe_ratio=1.0,
        calmar_ratio=2.0,
        win_rate=0.55,
        avg_holding_days=10.0,
        trade_count=20,
        total_fees=200.0,
        fee_drag_pct=0.001,
        benchmark_return=0.05,
        excess_return=0.05,
        buy_and_hold_return=0.06,
        ma20_baseline_return=0.04,
        final_equity=220_000.0,
    )
    dummy_bt = BacktestResult(
        start_date="2025-01-02",
        end_date="2025-12-31",
        initial_capital=200_000.0,
        fill_mode="close",
        profile_name="aggressive",
        scoring_mode="alpha_static",
        metrics=dummy_metrics,
        equity_curve=[],
        trades=[],
    )
    rec = build_experiment_record(res=dummy_bt, config=cfg, tag="test_s1a")
    assert rec.params["filter_tradable_before_rank"] is True
    assert rec.params["min_swap_score_delta"] == 10.0
    assert rec.params["vol_targeting_active_deleverage"] is False
    assert rec.params["family_neutralize_strength"] == {"trend_quality": 0.35}
    assert rec.params["icir_use_neutralized_label"] is True

    dummy_wf = WalkForwardResult(
        start_date="2025-01-02",
        end_date="2025-12-31",
        initial_capital=200_000.0,
        fill_mode="close",
        profile_name="aggressive",
        scoring_mode="alpha_static",
        window_mode="expanding",
        train_days=252,
        test_days=126,
        step_days=126,
        windows=[],
        stitched_equity_curve=[],
        stitched_metrics=dummy_metrics,
    )
    wf_rec = build_walk_forward_experiment_record(wf=dummy_wf, config=cfg, tag="test_s1a_wf")
    assert wf_rec.params["filter_tradable_before_rank"] is True
    assert wf_rec.params["min_swap_score_delta"] == 10.0
    assert wf_rec.params["vol_targeting_active_deleverage"] is False
    assert wf_rec.params["family_neutralize_strength"] == {"trend_quality": 0.35}
    assert wf_rec.params["icir_use_neutralized_label"] is True
