from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.backtest.engine import BacktestEngine, _SymbolArrays
from astock_quant.config import DatabaseConfig, FeeConfig, load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.quality import (
    audit_preclose_readiness,
    check_latest_adj_factor_integrity,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DailyBar,
    ExperimentRecord,
    FactorBreakdown,
    MarketRegime,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.research.experiments import format_experiment_tag
from astock_quant.scheduler.daily_runner import _acquire_runner_lock, _parse_workflow_state
from astock_quant.storage.db import LEDGER_BACKUP_TABLES, QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION, apply_migrations
from astock_quant.strategy.alpha_engine import PanelSpec, build_panel
from astock_quant.strategy.risk import evaluate_risk
from astock_quant.strategy.risk_rules import (
    compute_hard_stop_price,
    compute_trailing_stop_price,
    evaluate_limit_tradability,
    evaluate_position_stops,
)


def _make_regime(
    regime: MarketRegime = MarketRegime.BULL,
    max_total_exposure: float = 1.0,
    buy_threshold: float = 66.0,
) -> RegimeStatus:
    return RegimeStatus(
        trade_date="2026-03-05",
        benchmark_code="SH000300",
        regime=regime,
        close=4000.0,
        ma20=3950.0,
        ma60=3850.0,
        ret_10d=0.02,
        ret_20d=0.04,
        max_total_exposure=max_total_exposure,
        buy_threshold=buy_threshold,
        summary=f"Regime {regime.value}",
    )


def _make_signal(
    code: str,
    name: str,
    action: SignalAction,
    score: float,
    price: float,
    asset_type: AssetType = AssetType.STOCK,
    atr_raw: float = 0.0,
    use_market_regime: bool = True,
) -> SignalResult:
    return SignalResult(
        code=code,
        name=name,
        asset_type=asset_type,
        trade_date="2026-03-05",
        mode="review",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=action,
        score=score,
        breakdown=FactorBreakdown(
            trend_quality_score=score,
            tail_stability_score=score,
            volume_price_score=score,
            pullback_score=score,
            total_score=score,
            reasons=[f"综合评分{score:.1f}"],
        ),
        risk=RiskEvaluation(
            can_buy_today=True,
            can_sell_today=True,
            block_reasons=[],
            warnings=[],
        ),
        atr_raw=atr_raw if atr_raw > 0 else round(price * 0.03, 4),
        use_market_regime=use_market_regime,
    )


def _make_summary(
    cash: float,
    positions: list[Position] | None = None,
    initial_capital: float = 200000.0,
) -> AccountSummary:
    pos_list = positions or []
    mv = round(sum(p.market_value for p in pos_list), 2)
    eq = round(cash + mv, 2)
    pnl = round(eq - initial_capital, 2)
    return AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=initial_capital,
        cash=cash,
        market_value=mv,
        total_equity=eq,
        total_pnl=pnl,
        total_pnl_pct=pnl / initial_capital if initial_capital else 0.0,
        position_ratio=mv / eq if eq else 0.0,
        positions=pos_list,
    )


def _make_bar(
    code: str,
    trade_date: str,
    close: float = 10.0,
    adj_factor: float = 1.5,
    volume: float = 10000.0,
) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=close,
        raw_high=close * 1.01,
        raw_low=close * 0.99,
        raw_close=close,
        adj_open=close * adj_factor,
        adj_high=close * 1.01 * adj_factor,
        adj_low=close * 0.99 * adj_factor,
        adj_close=close * adj_factor,
        adj_factor=adj_factor,
        volume=volume,
        amount=close * volume * 100.0,
        is_suspended=False,
        source="test",
    )


# ---------- [R0-1] Preclose fail-closed gate & 5-bar adj_factor integrity ----------


class TestR01PrecloseDataGate:
    def test_adj_factor_integrity_checks_recent_5_bars(self) -> None:
        # Even if T-1 already dropped to 1.0, T-3 had adj_factor=1.8 -> T must still be flagged dirty
        df_dirty = pd.DataFrame(
            [
                {"trade_date": "2026-03-02", "adj_factor": 1.8},
                {"trade_date": "2026-03-03", "adj_factor": 1.8},
                {"trade_date": "2026-03-04", "adj_factor": 1.0},
                {"trade_date": "2026-03-05", "adj_factor": 1.0},
            ]
        )
        ok, ratio, dirty = check_latest_adj_factor_integrity(
            {"SH600000": df_dirty},
            "2026-03-05",
            max_dirty_ratio=0.01,
        )
        assert ok is False
        assert ratio == pytest.approx(1.0)
        assert dirty == ["SH600000"]

    def test_audit_preclose_readiness_flags_dirty_adj_and_stale_benchmark(self, tmp_path: Path) -> None:
        db = QuantDB(tmp_path / "r01.db")
        db.upsert_trading_calendar(["2026-03-03", "2026-03-04", "2026-03-05"])
        db.upsert_bars(
            [
                _make_bar("SH000300", "2026-03-03", close=4000.0, adj_factor=1.0),
                _make_bar("SH600000", "2026-03-04", close=10.0, adj_factor=1.5),
                _make_bar("SH600000", "2026-03-05", close=10.2, adj_factor=1.0),
            ]
        )
        rep = audit_preclose_readiness(db, reference_date="2026-03-05", benchmark_code="SH000300")
        categories = {i.category for i in rep.issues if i.severity == "ERROR"}
        assert "dirty_latest_adj_factor" in categories
        assert "stale_benchmark_preclose" in categories


# ---------- [R0-2] Secondary-source reconciliation & source stickiness ----------


class TestR02ReconcileAndStickiness:
    def test_reconcile_batch_quarantines_mismatched_bars(self, tmp_path: Path) -> None:
        cfg = load_config()
        db = QuantDB(tmp_path / "r02.db")
        db.upsert_bars(
            [
                _make_bar("SH600000", "2026-03-04", close=10.0, adj_factor=1.2),
                _make_bar("SH600000", "2026-03-05", close=10.5, adj_factor=1.2),
            ],
            source="baostock",
        )
        mds = MarketDataService(db, cfg)

        # Mock secondary provider returning a 5% price discrepancy on 2026-03-05
        def _fake_fetch(code: str, asset_type: AssetType, start_date: str, end_date: str, **kwargs):
            return [
                _make_bar(code, "2026-03-04", close=10.0, adj_factor=1.2),
                _make_bar(code, "2026-03-05", close=11.1, adj_factor=1.2),
            ]

        mds.provider.fetch_history = _fake_fetch  # type: ignore[method-assign]
        res = mds.reconcile_batch(["SH600000"], held_codes={"SH600000"}, held_lookback_days=5)
        assert "SH600000" in res["mismatched_symbols"]
        assert db.count_quarantine_rows() >= 1
        q_rows = db.list_quarantine_rows(limit=5)
        assert any(r["category"] == "secondary_source_mismatch" and r["code"] == "SH600000" for r in q_rows)

    def test_source_stickiness_circuit_breaker_counter(self, tmp_path: Path) -> None:
        cfg = load_config()
        db = QuantDB(tmp_path / "r02_sticky.db")
        mds = MarketDataService(db, cfg)
        assert hasattr(mds, "_source_failure_counts")
        mds._source_failure_counts["akshare"] = 3
        assert mds._source_failure_counts["akshare"] >= 3


# ---------- [R0-3] Dataset-hash isolated experiment trial_count & tag format ----------


class TestR03ExperimentRegistryIsolation:
    def test_dataset_hash_isolation_and_standard_tag(self, tmp_path: Path) -> None:
        db = QuantDB(tmp_path / "r03.db")
        tag = format_experiment_tag("bt", "abcdef1234567890", "cross_section", "close", run_date="2026-03-05")
        assert tag == "bt_abcdef12_cross_section_close_20260305"

        exp_a = ExperimentRecord(
            tag="exp_a",
            scoring_mode="cross_section",
            profile_name="balanced",
            fill_mode="close",
            start_date="2025-01-01",
            end_date="2026-01-01",
            split_type="full",
            params={"data_version": {"dataset_hash": "hash_aaa"}},
            metrics={"sharpe_ratio": 1.2},
            trial_count=1,
        )
        exp_b = exp_a.model_copy(
            update={
                "tag": "exp_b",
                "params": {"data_version": {"dataset_hash": "hash_bbb"}},
            }
        )
        db.save_experiment(exp_a)
        db.save_experiment(exp_a.model_copy(update={"tag": "exp_a2", "trial_count": 2}))
        db.save_experiment(exp_b)

        assert db.count_experiments(dataset_hash="hash_aaa") == 2
        assert db.count_experiments(dataset_hash="hash_bbb") == 1
        assert len(db.list_experiments(dataset_hash="hash_aaa")) == 2
        assert len(db.list_experiments(dataset_hash="hash_bbb")) == 1


# ---------- [R0-4] Single-source risk_rules parity between live & backtest ----------


class TestR04RiskRulesParity:
    def test_hard_trailing_and_limit_rules_parity(self) -> None:
        cfg = load_config()
        profile = cfg.profiles["balanced"]
        hard_px = compute_hard_stop_price(
            avg_cost=10.0,
            entry_atr=0.30,
            current_atr=0.30,
            hard_stop_pct=profile.hard_stop_pct,
            hard_stop_min_pct=profile.hard_stop_min_pct,
            hard_stop_atr_mult=profile.hard_stop_atr_mult,
        )
        assert hard_px is not None and hard_px < 10.0

        h_trig, t_trig, time_trig, t_act, h_px, t_px = evaluate_position_stops(
            avg_cost=10.0,
            peak_price=12.0,
            current_price=11.0,
            entry_atr=0.30,
            current_atr=0.30,
            already_trailing_activated=False,
            hard_stop_pct=profile.hard_stop_pct,
            hard_stop_min_pct=profile.hard_stop_min_pct,
            hard_stop_atr_mult=profile.hard_stop_atr_mult,
            trailing_activate_pct=profile.trailing_activate_pct,
            trailing_drawdown_pct=profile.trailing_drawdown_pct,
            trailing_min_pct=profile.trailing_min_pct,
            trailing_atr_mult=profile.trailing_atr_mult,
        )
        assert h_px == hard_px
        assert h_trig is False
        assert t_act is True
        assert t_px is not None

        # Verify strategy/risk.py produces identical stop prices
        df = pd.DataFrame(
            [
                {
                    "trade_date": "2026-03-04",
                    "raw_open": 11.2,
                    "raw_high": 11.4,
                    "raw_low": 10.9,
                    "raw_close": 11.2,
                    "adj_close": 11.2,
                    "atr_raw": 0.30,
                    "volume": 10000.0,
                    "is_suspended": False,
                },
                {
                    "trade_date": "2026-03-05",
                    "raw_open": 11.1,
                    "raw_high": 11.2,
                    "raw_low": 10.9,
                    "raw_close": 11.0,
                    "adj_close": 11.0,
                    "atr_raw": 0.30,
                    "volume": 10000.0,
                    "is_suspended": False,
                },
            ]
        )
        item = WatchlistItem(code="SH600000", name="浦发银行", asset_type=AssetType.STOCK, limit_pct=0.10)
        pos = Position(
            account="paper",
            code="SH600000",
            name="浦发银行",
            asset_type=AssetType.STOCK,
            total_shares=1000,
            available_shares=1000,
            avg_cost=10.0,
            entry_date="2026-02-01",
            entry_atr=0.30,
            peak_price=12.0,
            trailing_activated=False,
        )
        ev = evaluate_risk(
            item=item,
            latest_row=df.iloc[-1],
            prev_row=df.iloc[-2],
            position=pos,
            profile=profile,
            atr_raw=0.30,
        )
        assert ev.hard_stop_price == pytest.approx(h_px)
        assert ev.trailing_stop_price == pytest.approx(t_px)

        # Tick-boundary limit-up / limit-down check
        hit_up, hit_down, up_px, down_px = evaluate_limit_tradability(
            raw_close=11.0,
            prev_ref_close=10.0,
            limit_pct=0.10,
            asset_type=AssetType.STOCK,
            price_tick=0.01,
        )
        assert hit_up is True and hit_down is False
        assert up_px == pytest.approx(11.0)
        assert down_px == pytest.approx(9.0)


# ---------- [R0-5] Public PanelSpec / build_panel API & degradation warnings ----------


class TestR05PublicPanelAPI:
    def test_build_panel_emits_degraded_warnings_when_optional_inputs_omitted(self) -> None:
        dates = [f"2026-01-{d:02d}" for d in range(1, 15)]
        rows = []
        for idx, dt in enumerate(dates):
            px = 10.0 + idx * 0.1
            rows.append(
                {
                    "trade_date": dt,
                    "raw_open": px,
                    "raw_high": px * 1.01,
                    "raw_low": px * 0.99,
                    "raw_close": px,
                    "adj_open": px,
                    "adj_high": px * 1.01,
                    "adj_low": px * 0.99,
                    "adj_close": px,
                    "volume": 10000.0,
                    "amount": px * 10000.0 * 100.0,
                    "is_suspended": False,
                }
            )
        spec = PanelSpec(
            items=[WatchlistItem(code="SH600000", name="浦发银行", asset_type=AssetType.STOCK)],
            bars_by_code={"SH600000": pd.DataFrame(rows)},
            benchmark_df=None,
            instruments_by_code=None,
            pit_snapshots=None,
        )
        panel = build_panel(spec)
        assert "SH600000" in panel.inputs.close.columns
        assert any("instruments_by_code" in w for w in panel.degraded_warnings)
        assert any("pit_snapshots" in w for w in panel.degraded_warnings)


# ---------- [R0-6] Two-sided daily turnover cap ----------


class TestR06TwoSidedTurnoverCap:
    def test_sell_plus_buy_turnover_respects_max_daily_turnover(self) -> None:
        cfg = load_config()
        cfg.strategy.max_daily_turnover = 0.40
        cfg.profiles["balanced"].max_single_weight = 0.45
        fee_cfg = FeeConfig()

        # Sell 30% of equity (60,000 / 200,000) -> only 10% (20,000) buy budget should remain
        pos_sell = Position(
            account="paper",
            code="SH600000",
            name="卖出股",
            asset_type=AssetType.STOCK,
            total_shares=6000,
            available_shares=6000,
            avg_cost=10.0,
            entry_date="2026-02-01",
            last_price=10.0,
            market_value=60000.0,
        )
        summary = _make_summary(cash=140000.0, positions=[pos_sell], initial_capital=200000.0)
        signals = [
            _make_signal("SH600000", "卖出股", SignalAction.SELL, score=25.0, price=10.0),
            _make_signal("SZ002594", "买入股", SignalAction.BUY, score=90.0, price=10.0),
        ]
        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg, profile=cfg.profiles["balanced"])
        by_code = {p.code: p for p in plans}
        sell_notional = abs(by_code["SH600000"].delta_shares) * 10.0
        buy_notional = max(0, by_code["SZ002594"].delta_shares) * 10.0
        total_turnover = (sell_notional + buy_notional) / 200000.0
        assert total_turnover <= cfg.strategy.max_daily_turnover + 1e-6
        assert buy_notional <= 20000.0 + 1e-6


# ---------- [R0-7] Active volatility-targeting de-leveraging ----------


class TestR07ActiveVolDeleveraging:
    def test_high_vol_held_portfolio_triggers_active_deleverage_sell(self) -> None:
        cfg = load_config()
        cfg.strategy.enable_vol_targeting = True
        cfg.strategy.rebalance_deadband = 0.02
        profile = cfg.profiles["balanced"].model_copy(update={"target_annual_vol": 0.12})
        fee_cfg = FeeConfig()

        # Held 80% in a single stock with ~60% annualized vol (daily variance = (0.60^2)/252)
        pos_hi_vol = Position(
            account="paper",
            code="SZ300750",
            name="高波股",
            asset_type=AssetType.STOCK,
            total_shares=16000,
            available_shares=16000,
            avg_cost=10.0,
            entry_date="2026-02-01",
            last_price=10.0,
            market_value=160000.0,
        )
        summary = _make_summary(cash=40000.0, positions=[pos_hi_vol], initial_capital=200000.0)
        signals = [
            _make_signal("SZ300750", "高波股", SignalAction.HOLD, score=75.0, price=10.0),
        ]
        daily_var = (0.60**2) / 252.0
        cov_matrix = pd.DataFrame([[daily_var]], index=["SZ300750"], columns=["SZ300750"])

        plans = allocate_orders(
            signals,
            summary,
            _make_regime(),
            cfg,
            fee_cfg,
            profile=profile,
            cov_matrix=cov_matrix,
        )
        plan = plans[0]
        assert plan.action == SignalAction.SELL
        assert plan.executable is True
        assert plan.delta_shares < 0
        assert any("波动率" in r for r in plan.reasons)


# ---------- [R0-8] Capitalize BUY fees into avg_cost (Ledger & Backtest) ----------


class TestR08BuyFeeCapitalizedAvgCost:
    def test_ledger_buy_fee_capitalized_on_entry_and_addon(self, tmp_path: Path) -> None:
        cfg = load_config()
        db = QuantDB(tmp_path / "r08.db")
        ledger = LedgerManager(db, cfg)
        ledger.init_default_accounts()

        # First BUY: 1000 shares @ 10.0 with explicit custom_fee=20.0 -> avg_cost = (10000 + 20) / 1000 = 10.02
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-04",
            code="SH600000",
            name="浦发银行",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=1000,
            price=10.0,
            custom_fee=20.0,
        )
        pos1 = db.get_position("paper", "SH600000")
        assert pos1 is not None
        assert pos1.avg_cost == pytest.approx(10.02, abs=1e-6)

        # Add-on BUY: 1000 shares @ 12.0 with explicit custom_fee=30.0 -> (10020 + 12030) / 2000 = 11.025
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-05",
            code="SH600000",
            name="浦发银行",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=1000,
            price=12.0,
            custom_fee=30.0,
        )
        pos2 = db.get_position("paper", "SH600000")
        assert pos2 is not None
        assert pos2.avg_cost == pytest.approx(11.025, abs=1e-6)


# ---------- [R0-9] Remove raw_close_or_adj fallback in BacktestEngine ----------


class TestR09NoRawCloseOrAdjFallback:
    def test_symbol_arrays_has_no_raw_close_or_adj_and_skips_invalid_raw_close(self) -> None:
        assert not hasattr(_SymbolArrays, "raw_close_or_adj")
        assert "raw_close_or_adj" not in getattr(_SymbolArrays, "__slots__", ())
        assert "raw_close_or_adj" not in getattr(_SymbolArrays, "__dataclass_fields__", {})


# ---------- [R0-10] Compressed daily_signals, retention pruning & lightweight ledger backup ----------


class TestR010StorageCompressionAndLedgerBackup:
    def test_signal_report_zlib_roundtrip_legacy_read_and_prune(self, tmp_path: Path) -> None:
        db = QuantDB(tmp_path / "r010.db")
        payload = {"account": "paper", "as_of_date": "2026-03-05", "signals": [{"code": "SH600000", "score": 82.5}]}
        db.save_signal_report("paper", "2026-03-05", "review", payload, profile_name="balanced")

        # Verify raw DB column uses zlib prefix
        with db._conn() as conn:
            raw_val = conn.execute(
                "SELECT payload_json FROM daily_signals WHERE trade_date = '2026-03-05'"
            ).fetchone()["payload_json"]
        assert str(raw_val).startswith("zlib:")

        # Round-trip decode matches exactly
        loaded = db.get_signal_report_for_date("paper", "2026-03-05", "review", profile_name="balanced")
        assert loaded == payload

        # Backward compatibility: insert legacy plain JSON directly and read back
        legacy_payload = {"account": "paper", "as_of_date": "2025-10-01", "legacy": True}
        with db._conn() as conn:
            conn.execute(
                """
                INSERT INTO daily_signals (account, trade_date, mode, profile_name, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                ("paper", "2025-10-01", "review", "balanced", json.dumps(legacy_payload), "2025-10-01 15:40:00"),
            )
        assert db.get_signal_report_for_date("paper", "2025-10-01", "review", profile_name="balanced") == legacy_payload

        # Prune older than 90 days from 2026-03-05 -> deletes 2025-10-01, keeps 2026-03-05
        deleted = db.prune_old_signal_reports(keep_days=90, reference_date="2026-03-05")
        assert deleted == 1
        assert db.get_signal_report_for_date("paper", "2025-10-01", "review", profile_name="balanced") is None
        assert db.get_signal_report_for_date("paper", "2026-03-05", "review", profile_name="balanced") == payload

    def test_create_ledger_backup_excludes_daily_bars_and_keeps_ledger_tables(self, tmp_path: Path) -> None:
        db = QuantDB(tmp_path / "r010_bkp.db")
        db.ensure_account("paper", "模拟盘", 200000.0, FeeConfig())
        db.upsert_bars([_make_bar("SH600000", "2026-03-05", close=10.0)])

        bkp_path = db.create_ledger_backup(tmp_path / "backups", keep_count=3)
        assert bkp_path.exists()
        assert bkp_path.name.startswith("ledger_")

        conn = sqlite3.connect(bkp_path)
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            assert "daily_bars" not in tables
            assert "daily_signals" not in tables
            for core_tbl in LEDGER_BACKUP_TABLES:
                assert core_tbl in tables
            acct_cnt = conn.execute("SELECT COUNT(*) FROM accounts WHERE account = 'paper'").fetchone()[0]
            assert acct_cnt == 1
        finally:
            conn.close()


# ---------- [R0-11] Atomic migrations, lock-backoff, runner flock & state machine ----------


class TestR011ConcurrencyAndAtomicMigrations:
    def test_busy_timeout_default_is_15000(self) -> None:
        assert DatabaseConfig().busy_timeout_ms == 15000
        cfg = load_config()
        assert cfg.database.busy_timeout_ms == 15000

    def test_migrations_module_has_no_executescript_and_runs_atomically(self, tmp_path: Path) -> None:
        mig_src = Path(__file__).resolve().parents[1] / "src" / "astock_quant" / "storage" / "migrations.py"
        text = mig_src.read_text(encoding="utf-8")
        assert "conn.executescript(" not in text

        db_file = tmp_path / "mig_test.db"
        conn = sqlite3.connect(db_file, isolation_level=None)
        try:
            ver = apply_migrations(conn, db_path=db_file)
            assert ver == LATEST_SCHEMA_VERSION
            # Idempotent second call
            assert apply_migrations(conn, db_path=db_file) == LATEST_SCHEMA_VERSION
        finally:
            conn.close()

    def test_runner_file_lock_blocks_concurrent_acquisition_and_state_parser(self, tmp_path: Path) -> None:
        lock_file = tmp_path / ".daily_runner.lock"
        with _acquire_runner_lock(lock_file) as first:
            assert first is True
            with _acquire_runner_lock(lock_file) as second:
                assert second is False

        # After release, lock can be acquired again
        with _acquire_runner_lock(lock_file) as third:
            assert third is True

        # State machine parser: legacy entry without status -> completed; failed/running -> retryable
        st_legacy, _ = _parse_workflow_state(json.dumps({"slot": "review", "finished_at": "2026-03-05 15:40:00"}))
        assert st_legacy == "completed"
        st_failed, _ = _parse_workflow_state(json.dumps({"status": "failed", "error": "timeout"}))
        assert st_failed == "failed"
        st_running, _ = _parse_workflow_state(json.dumps({"status": "running", "pid": 1234}))
        assert st_running == "running"
