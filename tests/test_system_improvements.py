"""Verification tests for all 4 improvements in docs/系统改进文档.md."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import AppConfig, FeeConfig
from astock_quant.data.corporate_actions import infer_corporate_actions_from_bars
from astock_quant.models import AssetType, CorporateAction, DailyBar, OrderSide, RealtimeQuote
from astock_quant.service import QuantService
from astock_quant.services.etf_catchup_runner import (
    _apply_etf_corporate_actions_for_date,
    _execute_pending_plan_at_open,
    _extract_tradable_open_info,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.ledger_integrity import verify_account_ledger_integrity
from astock_quant.storage.maintenance import prune_ephemeral_tables
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.strategy.plugin import (
    StrategyPlugin,
    get_strategy_plugin,
    list_strategy_plugins,
    register_strategy_plugin,
    unregister_strategy_plugin,
)
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite


# ---------------------------------------------------------------------------
# Improvement 1: ETF CA settlement closure + inferred noise filtering
# ---------------------------------------------------------------------------


def test_etf_ca_dividend_idempotency_split_and_inferred_noise_guard(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "quant.db")
    cfg = AppConfig()
    svc = QuantService(config=cfg, db=db)
    db.ensure_account("paper", "模拟盘", 100_000.0, FeeConfig())
    etf_cfg = EtfStrategyConfig()

    # Buy 10,000 shares of SH510880 on 2026-01-20 (prior to ex-date 2026-01-21)
    svc.ledger.record_trade(
        account="paper",
        trade_date="2026-01-20",
        code="SH510880",
        name="红利ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=10000,
        price=3.0,
        note="init",
    )
    # Buy 2,000 shares of SH513500 ON ex-date 2026-01-21 (same-day buy must NOT receive dividend)
    svc.ledger.record_trade(
        account="paper",
        trade_date="2026-01-21",
        code="SH513500",
        name="标普500ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=2000,
        price=1.5,
        note="same_day",
    )

    db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH510880",
                ex_date="2026-01-21",
                cash_dividend_per_share=0.13,
                bonus_shares_ratio=0.0,
                source="provider",
            ),
            CorporateAction(
                code="SH513500",
                ex_date="2026-01-21",
                cash_dividend_per_share=0.10,
                bonus_shares_ratio=0.0,
                source="provider",
            ),
            # Low-confidence inferred micro-dividend noise on SH510880 on 2026-01-22 -> MUST be skipped
            CorporateAction(
                code="SH510880",
                ex_date="2026-01-22",
                cash_dividend_per_share=0.0043,
                bonus_shares_ratio=0.0,
                source="inferred",
            ),
            # 1:2 split on SH510880 on 2026-01-23
            CorporateAction(
                code="SH510880",
                ex_date="2026-01-23",
                cash_dividend_per_share=0.0,
                bonus_shares_ratio=1.0,
                source="provider",
            ),
        ]
    )

    cash_before = float(db.get_account("paper")["cash"])
    applied_1 = _apply_etf_corporate_actions_for_date(svc, "paper", "2026-01-21", etf_cfg)
    assert len(applied_1) == 1
    assert applied_1[0]["code"] == "SH510880"
    assert applied_1[0]["cash_credited"] == pytest.approx(1300.0)
    assert float(db.get_account("paper")["cash"]) == pytest.approx(cash_before + 1300.0)

    # Idempotent re-run on same ex-date does NOT double-credit cash
    applied_dup = _apply_etf_corporate_actions_for_date(svc, "paper", "2026-01-21", etf_cfg)
    assert applied_dup == []
    assert float(db.get_account("paper")["cash"]) == pytest.approx(cash_before + 1300.0)

    # Inferred micro-dividend on 2026-01-22 is skipped completely
    applied_noise = _apply_etf_corporate_actions_for_date(svc, "paper", "2026-01-22", etf_cfg)
    assert applied_noise == []
    assert float(db.get_account("paper")["cash"]) == pytest.approx(cash_before + 1300.0)

    # 1:2 split doubles shares (10000 -> 20000)
    applied_split = _apply_etf_corporate_actions_for_date(svc, "paper", "2026-01-23", etf_cfg)
    assert len(applied_split) == 1
    assert applied_split[0]["shares_after"] == 20000
    pos_map = {p.code: p for p in db.list_positions("paper")}
    assert int(pos_map["SH510880"].total_shares) == 20000

    # Event-sourcing ledger replay verifier confirms zero drift after trades + dividend + split
    integrity = verify_account_ledger_integrity(db, "paper")
    assert integrity.ok is True
    assert integrity.cash_diff == pytest.approx(0.0, abs=0.01)

    # Verify infer_corporate_actions_from_bars rejects sub-0.5% micro-drift on ETFs
    bars_df = pd.DataFrame(
        [
            {"trade_date": "2026-10-16", "raw_open": 1.0, "raw_high": 1.02, "raw_low": 0.99, "raw_close": 1.000, "adj_open": 1.0, "adj_high": 1.02, "adj_low": 0.99, "adj_close": 1.000},
            {"trade_date": "2026-10-19", "raw_open": 1.0, "raw_high": 1.02, "raw_low": 0.99, "raw_close": 1.000, "adj_open": 1.003, "adj_high": 1.023, "adj_low": 0.993, "adj_close": 1.003},
        ]
    )
    inferred = infer_corporate_actions_from_bars("SH512100", bars_df)
    assert inferred == []


# ---------------------------------------------------------------------------
# Improvement 2: Schema v14 daily_etf_premium permanent archive & prune safety
# ---------------------------------------------------------------------------


def test_schema_v14_daily_etf_premium_persists_across_prune(tmp_path: Path) -> None:
    db_path = tmp_path / "quant.db"
    db = QuantDB(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 14
    svc = QuantService(config=AppConfig(), db=db)

    # Seed 2 daily bars for SH513100
    db.upsert_bars(
        [
            DailyBar(
                code="SH513100",
                trade_date="2026-10-10",
                raw_open=1.50,
                raw_high=1.52,
                raw_low=1.49,
                raw_close=1.51,
                adj_open=1.50,
                adj_high=1.52,
                adj_low=1.49,
                adj_close=1.51,
                adj_factor=1.0,
                volume=100000.0,
                amount=15100000.0,
                source="test",
            ),
            DailyBar(
                code="SH513100",
                trade_date="2026-10-11",
                raw_open=1.51,
                raw_high=1.53,
                raw_low=1.50,
                raw_close=1.52,
                adj_open=1.51,
                adj_high=1.53,
                adj_low=1.50,
                adj_close=1.52,
                adj_factor=1.0,
                volume=100000.0,
                amount=15200000.0,
                source="test",
            ),
        ]
    )

    # Dual-write at 14:30 then 15:00 on 2026-10-10 -> 15:00 overwrites 14:30 in daily_etf_premium
    q_1430 = RealtimeQuote(
        code="SH513100", name="纳指ETF", trade_date="2026-10-10", quote_time="14:30:00",
        price=1.50, open=1.50, high=1.52, low=1.49, prev_close=1.49,
        volume=50000.0, amount=7500000.0, limit_up=1.639, limit_down=1.341,
        iopv=1.45, premium_rate=0.0345, source="tencent",
    )
    q_1500 = RealtimeQuote(
        code="SH513100", name="纳指ETF", trade_date="2026-10-10", quote_time="15:00:00",
        price=1.51, open=1.50, high=1.52, low=1.49, prev_close=1.49,
        volume=100000.0, amount=15100000.0, limit_up=1.639, limit_down=1.341,
        iopv=1.40, premium_rate=0.0786, source="tencent",
    )
    svc.market_data.record_intraday_snapshots({"SH513100": q_1430})
    svc.market_data.record_intraday_snapshots({"SH513100": q_1500})

    archived = db.list_daily_etf_premium(codes=["SH513100"])
    assert len(archived) == 1
    assert archived[0]["quote_time"] == "15:00:00"
    assert float(archived[0]["premium_rate"]) == pytest.approx(0.0786)

    # Prune intraday_snapshots completely -> daily_etf_premium survives and load_etf_data_from_sqlite reads it
    prune_res = prune_ephemeral_tables(db_path, keep_intraday_days=1, reference_date="2026-12-15")
    assert prune_res["deleted_intraday_snapshots"] >= 1
    bundle = load_etf_data_from_sqlite(db_path, ["SH513100"], start_date="2026-10-10", end_date="2026-10-11")
    assert bundle.latest_premium_rate("2026-10-10", "SH513100") == pytest.approx(0.0786)
    assert bundle.raw_high is not None and bundle.raw_low is not None


# ---------------------------------------------------------------------------
# Improvement 3: Suspended / limit-locked tradability guards & audit table
# ---------------------------------------------------------------------------


def test_etf_catchup_blocks_suspended_and_limit_locked_orders(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "quant.db")
    svc = QuantService(config=AppConfig(), db=db)
    db.ensure_account("paper", "模拟盘", 100_000.0, FeeConfig())
    etf_cfg = EtfStrategyConfig()

    dates = ["2026-06-01", "2026-06-02"]
    codes = ["SH513100", "SH510880"]
    # On 2026-06-02: SH513100 is suspended; SH510880 is locked limit-up (+10%: 2.000 -> 2.200)
    adj_c = pd.DataFrame([[1.500, 2.000], [1.500, 2.200]], index=dates, columns=codes)
    raw_o = pd.DataFrame([[1.500, 2.000], [np.nan, 2.200]], index=dates, columns=codes)
    raw_c = pd.DataFrame([[1.500, 2.000], [1.500, 2.200]], index=dates, columns=codes)
    raw_h = pd.DataFrame([[1.510, 2.010], [1.500, 2.200]], index=dates, columns=codes)
    raw_l = pd.DataFrame([[1.490, 1.990], [1.500, 2.200]], index=dates, columns=codes)
    amt = pd.DataFrame([[1e8, 1e8], [0.0, 1e8]], index=dates, columns=codes)
    susp = pd.DataFrame([[0, 0], [1, 0]], index=dates, columns=codes)

    bundle = MarketDataBundle(
        adj_close=adj_c,
        adj_high=raw_h,
        adj_low=raw_l,
        raw_open=raw_o,
        raw_close=raw_c,
        amount=amt,
        is_suspended=susp,
        raw_high=raw_h,
        raw_low=raw_l,
    )

    open_snap = _extract_tradable_open_info(bundle, 1, codes)
    assert open_snap.blocked_reasons["SH513100"] == "suspended"
    assert "SH513100" not in open_snap.tradable_prices
    assert open_snap.limit_locked["SH510880"] == (True, False)

    executed, skipped = _execute_pending_plan_at_open(
        svc,
        account="paper",
        exec_date="2026-06-02",
        pending_plan={
            "signal_date": "2026-06-01",
            "trigger_reason": "test",
            "target_weights": {"SH513100": 0.5, "SH510880": 0.5},
        },
        etf_cfg=etf_cfg,
        open_prices={"SH513100": 1.500, "SH510880": 2.200},
        open_snapshot=open_snap,
    )
    assert executed == []
    reasons = {s["code"]: s["reason"] for s in skipped}
    assert reasons["SH513100"] == "suspended"
    assert reasons["SH510880"] == "limit_up_unfillable"

    # Verify etf_catchup_runs audit table write & read
    run_id = db.record_etf_catchup_run(
        account="paper",
        release_id=1,
        trigger_mode="review",
        from_date="2026-06-02",
        to_date="2026-06-02",
        days_replayed=1,
        trades_executed=0,
        ca_applied=0,
        skipped_orders=skipped,
        incomplete_codes=[],
        ran_at="2026-06-02T15:35:00+08:00",
    )
    assert run_id > 0
    runs = db.list_etf_catchup_runs("paper")
    assert len(runs) == 1 and runs[0]["skipped_orders_count"] == 2


# ---------------------------------------------------------------------------
# Improvement 4: StrategyPlugin registry & archive verification
# ---------------------------------------------------------------------------


def test_strategy_plugin_registry_and_mock_extension() -> None:
    builtin_keys = [p.strategy_key for p in list_strategy_plugins()]
    assert {"alpha_static_pit", "alpha_ml", "etf_rotation"}.issubset(set(builtin_keys))
    etf_plugin = get_strategy_plugin("etf_rotation")
    assert etf_plugin.supports_catchup is True

    class _MockPlugin:
        strategy_key = "mock_custom_v1"
        display_name = "Mock Strategy"
        supported_asset_types = ("ETF",)
        supports_catchup = False

        def build_ui_schema(self, config):
            return {"strategy_key": self.strategy_key}

        def validate_and_freeze_draft(self, draft_strategy_json, db_path):
            return dict(draft_strategy_json)

        def generate_decision(self, svc, **kwargs):
            return {"ok": True, "strategy": self.strategy_key}

        def run_research_backtest(self, svc, params):
            return {"ok": True}

        def run_research_study(self, svc, study_kind, params):
            return {"study_kind": study_kind}

        def run_diagnostics(self, svc, account):
            return {"account": account, "ok": True}

    mock_p = _MockPlugin()
    assert isinstance(mock_p, StrategyPlugin)
    register_strategy_plugin(mock_p)
    try:
        resolved = get_strategy_plugin("mock_custom_v1")
        assert resolved.generate_decision(None)["strategy"] == "mock_custom_v1"
    finally:
        unregister_strategy_plugin("mock_custom_v1")

    # Verify v17 ablation scripts were archived cleanly
    archive_dir = Path("scripts/archive/etf_v17")
    assert (archive_dir / "README.md").is_file()
    assert len(list(archive_dir.glob("etf_v17_*.py"))) == 7


def test_premium_merge_prefers_latest_quote_time_over_morning_intraday(tmp_path: Path) -> None:
    """Verify closing/backfill daily_etf_premium (15:00) is NOT overwritten by earlier intraday (10:00)."""
    db_path = tmp_path / "quant.db"
    db = QuantDB(db_path)
    svc = QuantService(config=AppConfig(), db=db)

    db.upsert_bars(
        [
            DailyBar(
                code="SH513100", trade_date="2026-11-02",
                raw_open=1.50, raw_high=1.52, raw_low=1.49, raw_close=1.51,
                adj_open=1.50, adj_high=1.52, adj_low=1.49, adj_close=1.51,
                adj_factor=1.0, volume=100000.0, amount=15100000.0, source="test",
            )
        ]
    )
    # Backfill closing 15:00 premium into daily_etf_premium
    db.upsert_daily_etf_premium(
        [
            {
                "code": "SH513100",
                "trade_date": "2026-11-02",
                "close_price": 1.51,
                "iopv": 1.40,
                "premium_rate": 0.0800,
                "quote_time": "15:00:00",
                "source": "nav_backfill",
            }
        ]
    )
    # Earlier morning snapshot (10:00) written to intraday_snapshots must NOT overwrite 15:00 closing value
    q_1000 = RealtimeQuote(
        code="SH513100", name="纳指ETF", trade_date="2026-11-02", quote_time="10:00:00",
        price=1.50, open=1.50, high=1.51, low=1.49, prev_close=1.49,
        volume=20000.0, amount=3000000.0, limit_up=1.639, limit_down=1.341,
        iopv=1.48, premium_rate=0.0135, source="tencent",
    )
    svc.market_data.record_intraday_snapshots({"SH513100": q_1000})

    bundle = load_etf_data_from_sqlite(db_path, ["SH513100"], start_date="2026-11-02", end_date="2026-11-02")
    assert bundle.latest_premium_rate("2026-11-02", "SH513100") == pytest.approx(0.0800)


def test_etf_catchup_vs_backtest_consistency_reconciliation() -> None:
    """Verify Implementation Shortfall reconciliation between catch-up and ideal backtest stays < 0.05%."""
    from astock_quant.research.implementation_shortfall import compute_implementation_shortfall

    rep = compute_implementation_shortfall(
        account="paper",
        release_id=1,
        paper_weights_by_date={"2026-01-21": {"SH510880": 0.375, "SH513500": 0.375}},
        backtest_weights_by_date={"2026-01-21": {"SH510880": 0.375, "SH513500": 0.375}},
        paper_fills=[{"trade_date": "2026-01-21", "code": "SH510880", "side": "BUY", "price": 2.871, "shares": 10000}],
        backtest_ref_prices={("2026-01-21", "SH510880"): 2.870},
        paper_cum_return=0.0512,
        backtest_cum_return=0.0515,
    )
    assert rep.signal_alignment_ratio == 1.0
    assert abs(rep.nav_tracking_gap_bps) < 5.0  # < 0.05%
