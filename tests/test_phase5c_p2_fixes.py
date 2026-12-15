from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.cli.app import app as cli_app
from astock_quant.config import AppConfig, load_config
from astock_quant.data.providers import _jittered_backoff
from astock_quant.data.quality import audit_database_quality
from astock_quant.models import (
    AssetType,
    DailyBar,
    FactorBreakdown,
    OrderSide,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.fill_kernel import apply_fill
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.portfolio.risk_model import prepare_correlation_context
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.alpha_engine import (
    clear_factor_matrix_cache,
    get_cached_factor_matrix,
    set_cached_factor_matrix,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_config(tmp_path: Path) -> AppConfig:
    cfg = load_config(REPO_ROOT / "config" / "default.yaml")
    cfg.database.path = str(tmp_path / "quant.db")
    cfg.database.backup_dir = str(tmp_path / "backups")
    return cfg


def _make_bars(
    start_price: float = 10.0,
    n_days: int = 120,
    drift: float = 0.0015,
    seed: int = 42,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days)
    rets = drift + rng.normal(0.0, 0.012, size=n_days)
    close = start_price * np.cumprod(1.0 + rets)
    open_px = close * (1.0 + rng.normal(0.0, 0.003, size=n_days))
    high = np.maximum(open_px, close) * 1.01
    low = np.minimum(open_px, close) * 0.99
    vol = np.full(n_days, 2_000_000.0)
    amt = close * vol
    return pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "raw_open": open_px,
            "raw_high": high,
            "raw_low": low,
            "raw_close": close,
            "adj_open": open_px,
            "adj_high": high,
            "adj_low": low,
            "adj_close": close,
            "volume": vol,
            "amount": amt,
            "turnover": np.full(n_days, 1.5),
            "is_suspended": np.zeros(n_days, dtype=int),
        }
    )


# ---------------------------------------------------------------------------
# [R2-1] Shared Fill Kernel & Ledger Parity
# ---------------------------------------------------------------------------


def test_r2_1_fill_kernel_buy_fee_capitalization_and_sell_t1() -> None:
    # BUY 100-lot enforcement
    with pytest.raises(ValueError, match="multiple of 100"):
        apply_fill(
            100_000.0,
            None,
            account="paper",
            trade_date="2025-03-03",
            code="600519.SH",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=150,
            price=10.0,
            total_fee=5.0,
        )

    # BUY cash sufficiency
    with pytest.raises(ValueError, match="Insufficient cash"):
        apply_fill(
            500.0,
            None,
            account="paper",
            trade_date="2025-03-03",
            code="600519.SH",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=10.0,
            total_fee=5.0,
        )

    # Valid BUY: fee capitalized into avg_cost, T+1 available_shares = 0
    buy_out = apply_fill(
        20_000.0,
        None,
        account="paper",
        trade_date="2025-03-03",
        code="600519.SH",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        side=OrderSide.BUY,
        shares=1000,
        price=10.0,
        total_fee=5.0,
        entry_atr=0.25,
    )
    assert buy_out.gross_amount == 10_000.0
    assert buy_out.net_cash_flow == -10_005.0
    assert buy_out.new_cash == 9_995.0
    assert buy_out.new_position is not None
    assert buy_out.new_position.total_shares == 1000
    assert buy_out.new_position.available_shares == 0
    assert buy_out.new_position.avg_cost == pytest.approx(10.005, rel=1e-6)

    # T+1 blocks same-day SELL unless override_t1=True
    with pytest.raises(ValueError, match="T\\+1 lock"):
        apply_fill(
            buy_out.new_cash,
            buy_out.new_position,
            account="paper",
            trade_date="2025-03-03",
            code="600519.SH",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=500,
            price=11.0,
            total_fee=10.0,
        )

    # Unlock T+1 next day and sell half -> realized PnL verified
    unlocked = buy_out.new_position.model_copy(update={"available_shares": 1000})
    sell_out = apply_fill(
        buy_out.new_cash,
        unlocked,
        account="paper",
        trade_date="2025-03-04",
        code="600519.SH",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        side=OrderSide.SELL,
        shares=500,
        price=12.0,
        total_fee=10.0,
    )
    assert sell_out.gross_amount == 6_000.0
    assert sell_out.net_cash_flow == 5_990.0
    assert sell_out.new_cash == 15_985.0
    assert sell_out.realized_pnl == pytest.approx(5_990.0 - 500 * 10.005, abs=0.01)
    assert sell_out.new_position is not None
    assert sell_out.new_position.total_shares == 500
    assert sell_out.new_position.available_shares == 500


def test_r2_1_ledger_record_trade_matches_fill_kernel(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = QuantDB(cfg.database.path)
    ledger = LedgerManager(db, cfg)
    ledger.init_default_accounts()

    rec = ledger.record_trade(
        account="paper",
        trade_date="2025-03-03",
        code="510300.SH",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=1000,
        price=4.0,
    )
    acct = db.get_account("paper")
    assert acct is not None
    pos = db.get_position("paper", rec.code)
    assert pos is not None

    expected = apply_fill(
        cfg.accounts["paper"].initial_capital,
        None,
        account="paper",
        trade_date="2025-03-03",
        code="510300.SH",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        side=OrderSide.BUY,
        shares=1000,
        price=4.0,
        total_fee=rec.total_fee,
    )
    assert acct["cash"] == pytest.approx(expected.new_cash, abs=0.01)
    assert pos.avg_cost == pytest.approx(expected.new_position.avg_cost, rel=1e-6)
    assert pos.available_shares == expected.new_position.available_shares == 0


# ---------------------------------------------------------------------------
# [R2-2] Ops CLI, Retry Jitter, Quality Audit Noise, LRU Cache, launchd Script
# ---------------------------------------------------------------------------


def test_r2_2_cli_data_restore_prune_vacuum_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _make_config(tmp_path)
    svc = QuantService(config=cfg)
    svc.init_workspace(seed_watchlist=False)

    # Seed old ephemeral rows in daily_signals & intraday_snapshots
    conn = sqlite3.connect(cfg.database.path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO daily_signals(account, trade_date, mode, profile_name, payload_json, created_at)
                VALUES ('paper', '2020-01-02', 'review', 'balanced', '{}', '2020-01-02T15:00:00')
                """
            )
            conn.execute(
                """
                INSERT INTO intraday_snapshots(
                    code, trade_date, quote_time, price, open, high, low, prev_close,
                    volume, amount, volume_scale, iopv, premium_rate, source, created_at
                )
                VALUES ('600519.SH', '2020-01-02', '14:30:00', 100.0, 99.0, 101.0, 98.5, 99.0,
                        100000, 10000000.0, 1.0, NULL, NULL, 'test', '2020-01-02T14:30:00')
                """
            )
    finally:
        conn.close()

    # Create a clean backup copy
    backup_file = tmp_path / "backups" / "good_backup.db"
    backup_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(cfg.database.path, backup_file)

    import sys

    cli_mod = sys.modules["astock_quant.cli.app"]
    monkeypatch.setattr(cli_mod, "_get_service", lambda: QuantService(config=cfg))
    runner = CliRunner()

    res_health = runner.invoke(cli_app, ["data", "health"])
    assert res_health.exit_code == 0, res_health.stdout

    res_prune = runner.invoke(
        cli_app, ["data", "prune", "--keep-signal-days", "30", "--keep-intraday-days", "15"]
    )
    assert res_prune.exit_code == 0, res_prune.stdout

    # Confirm old rows were pruned
    conn = sqlite3.connect(cfg.database.path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_signals").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM intraday_snapshots").fetchone()[0] == 0
    finally:
        conn.close()

    res_vacuum = runner.invoke(cli_app, ["data", "vacuum"])
    assert res_vacuum.exit_code == 0, res_vacuum.stdout

    # Restore from backup -> old rows come back and pre-restore safety copy exists
    res_restore = runner.invoke(cli_app, ["data", "restore", str(backup_file)])
    assert res_restore.exit_code == 0, res_restore.stdout

    safety_copies = list((tmp_path / "backups").glob("pre_restore_*.db"))
    assert len(safety_copies) >= 1

    conn = sqlite3.connect(cfg.database.path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM daily_signals").fetchone()[0] == 1
    finally:
        conn.close()


def test_r2_2_jittered_backoff_bounds() -> None:
    for attempt in range(1, 5):
        expected_base = min(30.0, 1.0 * (2 ** (attempt - 1)))
        samples = [_jittered_backoff(1.0, attempt, cap=30.0) for _ in range(30)]
        assert all(expected_base * 0.74 <= s <= expected_base * 1.26 for s in samples)
        assert max(samples) > min(samples)  # jitter actually varies

    # Respects cap
    capped = [_jittered_backoff(2.0, 10, cap=5.0) for _ in range(20)]
    assert all(s <= 5.0 * 1.26 for s in capped)


def test_r2_2_quality_audit_aggregates_untracked_stale_symbols(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = QuantDB(cfg.database.path)

    # Add 1 active tracked watchlist symbol (fresh), 1 active tracked watchlist symbol (stale),
    # and 3 untracked historical symbols (stale)
    db.upsert_watchlist(
        WatchlistItem(code="600519.SH", name="茅台", asset_type=AssetType.STOCK, enabled=True)
    )
    db.upsert_watchlist(
        WatchlistItem(code="000858.SZ", name="五粮液", asset_type=AssetType.STOCK, enabled=True)
    )

    fresh_df = _make_bars(n_days=20, seed=1)
    stale_df = _make_bars(n_days=10, seed=2)  # ends 10 business days earlier -> stale

    def _to_bars(code: str, df: pd.DataFrame) -> list[DailyBar]:
        return [
            DailyBar(
                code=code,
                trade_date=str(r.trade_date),
                raw_open=float(r.raw_open),
                raw_high=float(r.raw_high),
                raw_low=float(r.raw_low),
                raw_close=float(r.raw_close),
                adj_open=float(r.adj_open),
                adj_high=float(r.adj_high),
                adj_low=float(r.adj_low),
                adj_close=float(r.adj_close),
                volume=float(r.volume),
                amount=float(r.amount),
                turnover=float(r.turnover),
                is_suspended=bool(r.is_suspended),
            )
            for r in df.itertuples(index=False)
        ]

    db.upsert_bars(_to_bars("600519.SH", fresh_df), source="test")
    db.upsert_bars(_to_bars("000858.SZ", stale_df), source="test")
    for untracked in ("600000.SH", "600036.SH", "601318.SH"):
        db.upsert_bars(_to_bars(untracked, stale_df), source="test")

    report = audit_database_quality(db, benchmark_code="000300.SH")
    stale_warn_codes = [i.code for i in report.issues if i.category == "stale_symbol"]
    untracked_infos = [i for i in report.issues if i.category == "stale_untracked_symbols"]

    assert "000858.SZ" in stale_warn_codes
    assert "600000.SH" not in stale_warn_codes
    assert len(untracked_infos) == 1
    assert untracked_infos[0].severity == "INFO"
    assert "3" in untracked_infos[0].message


def test_r2_2_factor_matrix_lru_cache() -> None:
    clear_factor_matrix_cache()
    assert get_cached_factor_matrix("hash_a", "sig_1") is None

    set_cached_factor_matrix("hash_a", "sig_1", {"v": 1})
    assert get_cached_factor_matrix("hash_a", "sig_1") == {"v": 1}

    # Bounded eviction (cache max size is 8)
    for idx in range(12):
        set_cached_factor_matrix(f"h_{idx}", "sig", idx)
    assert get_cached_factor_matrix("hash_a", "sig_1") is None
    assert get_cached_factor_matrix("h_11", "sig") == 11
    clear_factor_matrix_cache()


def test_r2_2_launchd_install_script_dry_run() -> None:
    script = REPO_ROOT / "scripts" / "launchd" / "install.sh"
    assert script.exists()
    assert os.access(script, os.X_OK)
    proc = subprocess.run(
        ["bash", str(script), "--dry-run"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "dry-run" in proc.stdout.lower() or "plist" in proc.stdout.lower()


# ---------------------------------------------------------------------------
# [R2-3] Backtest Bias Note, Non-OOS Wording, Sensitivity DSR, Corr Context
# ---------------------------------------------------------------------------


def test_r2_3_backtest_bias_note_execution_comparison_and_sensitivity_dsr(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    items = [
        WatchlistItem(code="600519.SH", name="茅台", asset_type=AssetType.STOCK),
        WatchlistItem(code="000858.SZ", name="五粮液", asset_type=AssetType.STOCK),
        WatchlistItem(code="510300.SH", name="沪深300ETF", asset_type=AssetType.ETF),
    ]
    bars = {
        "600519.SH": _make_bars(100.0, n_days=140, drift=0.002, seed=11),
        "000858.SZ": _make_bars(50.0, n_days=140, drift=0.001, seed=12),
        "510300.SH": _make_bars(4.0, n_days=140, drift=0.0008, seed=13),
    }
    bench = _make_bars(3500.0, n_days=140, drift=0.0005, seed=14)
    start_dt = bars["600519.SH"]["trade_date"].iloc[65]

    engine = BacktestEngine(cfg)
    comp = engine.compare_execution_modes(
        items=items,
        bars_by_code=bars,
        benchmark_df=bench,
        start_date=start_dt,
        initial_capital=200_000.0,
        profile_name="balanced",
        scoring_mode="alpha_static",
    )
    assert comp.next_open_result is not None
    assert comp.next_vwap_result is not None
    assert comp.next_open_result.execution_bias_note == ""
    assert "VWAP" in comp.next_vwap_result.execution_bias_note
    assert ("不代表样本外稳健性" in comp.summary) or ("过拟合风险" in comp.summary)

    sens_rows = engine.run_parameter_sensitivity(
        items=items,
        bars_by_code=bars,
        benchmark_df=bench,
        start_date=start_dt,
        initial_capital=200_000.0,
        fill_mode="next_open",
        profile_name="balanced",
        scoring_mode="alpha_static",
    )
    assert len(sens_rows) == 6
    for row in sens_rows:
        assert "dsr" in row
        assert 0.0 <= float(row["dsr"]) <= 1.0
        assert "in_sample_warning" in row
        assert "DSR" in str(row["in_sample_warning"])


def test_r2_3_prepare_correlation_context_unifies_discounts_and_clusters() -> None:
    corr = pd.DataFrame(
        [
            [1.0, 0.88, 0.20],
            [0.88, 1.0, 0.15],
            [0.20, 0.15, 1.0],
        ],
        index=["600519.SH", "000858.SZ", "510300.SH"],
        columns=["600519.SH", "000858.SZ", "510300.SH"],
    )
    cands = [
        SignalResult(
            code="000858.SZ",
            name="五粮液",
            asset_type=AssetType.STOCK,
            trade_date="2025-03-03",
            mode="review",
            price=120.0,
            prev_close=118.0,
            change_pct=0.0169,
            action=SignalAction.BUY,
            score=78.0,
            breakdown=FactorBreakdown(total_score=78.0),
            risk=RiskEvaluation(),
            atr_raw=2.5,
        ),
        SignalResult(
            code="510300.SH",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            trade_date="2025-03-03",
            mode="review",
            price=4.0,
            prev_close=3.95,
            change_pct=0.0127,
            action=SignalAction.BUY,
            score=72.0,
            breakdown=FactorBreakdown(total_score=72.0),
            risk=RiskEvaluation(),
            atr_raw=0.05,
        ),
    ]
    ctx = prepare_correlation_context(
        candidates=cands,
        held_codes={"600519.SH"},
        corr_matrix=corr,
        active_weights={"600519.SH": 0.25, "000858.SZ": 0.15, "510300.SH": 0.10},
        threshold=0.75,
        min_discount=0.35,
    )
    assert ctx["discounts"]["000858.SZ"] < 1.0
    assert ctx["discounts"]["510300.SH"] == 1.0
    assert "000858.SZ" in ctx["clusters"]["600519.SH"]
    assert ctx["clusters"]["510300.SH"] == []
    assert ctx["cluster_weights"]["600519.SH"] == pytest.approx(0.40, abs=1e-6)


# ---------------------------------------------------------------------------
# [R2-4] README Sync & Web Write-Flow Regressions
# ---------------------------------------------------------------------------


def test_r2_4_readme_synced_and_no_dead_doc_links() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "QUANT_REVIEW.md" not in readme
    assert "ROADMAP.md" not in readme
    for expected_token in (
        "docs/v1.6.0-aggressive策略说明.md",
        "alpha_static",
        "data restore",
        "data health",
        "data audit --strict",
    ):
        assert expected_token in readme


def test_r2_4_web_write_flows_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    user_yaml = tmp_path / "user.yaml"
    monkeypatch.setattr("astock_quant.config.USER_CONFIG_PATH", user_yaml)
    cfg = _make_config(tmp_path)
    svc = QuantService(config=cfg)
    svc.init_workspace(seed_watchlist=False)

    # 1. Watchlist add & remove
    added = svc.add_watchlist_symbol(
        code="600519",
        name="贵州茅台",
        lookup_name=False,
    )
    norm_code = added.code
    assert any(w.code == norm_code for w in svc.list_watchlist())

    # 2. Import position (Web ledger import path)
    pos = svc.ledger.import_position(
        account="paper",
        code=norm_code,
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=200,
        available_shares=200,
        avg_cost=1500.0,
        entry_date="2025-02-01",
    )
    assert pos.total_shares == 200

    # 3. Record trade (Web ledger trade entry path)
    sell_rec = svc.record_trade(
        account="paper",
        trade_date="2025-03-03",
        code=norm_code,
        side=OrderSide.SELL,
        shares=100,
        price=1550.0,
        name="贵州茅台",
    )
    assert sell_rec.shares == 100
    assert svc.db.get_position("paper", norm_code).total_shares == 100

    # 4. Record cash flow (Web ledger deposit/withdraw path)
    cf = svc.record_cash_flow(
        account="paper",
        flow_date="2025-03-04",
        amount=10_000.0,
        note="web_test_deposit",
    )
    assert cf.amount == 10_000.0

    # 5. Apply manual corporate action (Web corporate action sync path)
    updated_pos = svc.apply_manual_corporate_action(
        account="paper",
        code=norm_code,
        trade_date="2025-03-05",
        cash_dividend_per_share=25.0,
        bonus_shares_ratio=0.0,
    )
    assert updated_pos is not None
    assert updated_pos.avg_cost == pytest.approx(1475.0, abs=0.01)

    # 6. Save & reload user settings (Web settings page path)
    svc.update_user_settings({"strategy": {"scoring_mode": "alpha_static"}})
    assert user_yaml.exists()
    reloaded = svc.reload_config()
    assert reloaded.strategy.scoring_mode == "alpha_static"

    # Cleanup watchlist symbol
    assert svc.remove_watchlist_symbol(norm_code) is True


def test_etf_rotation_audit_uses_release_tracked_codes_and_etf_benchmark(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.scoring_mode = "etf_rotation"
    db = QuantDB(cfg.database.path)

    # Legacy watchlist still has SH511010 enabled, while active etf_rotation release tracks SH510300 & SH510880
    db.upsert_watchlist(
        WatchlistItem(code="SH511010", name="国债ETF", asset_type=AssetType.ETF, enabled=True)
    )
    fresh_df = _make_bars(n_days=20, seed=11)
    stale_df = _make_bars(n_days=10, seed=12)

    def _to_bars(code: str, df: pd.DataFrame) -> list[DailyBar]:
        return [
            DailyBar(
                code=code,
                trade_date=str(r.trade_date),
                raw_open=float(r.raw_open),
                raw_high=float(r.raw_high),
                raw_low=float(r.raw_low),
                raw_close=float(r.raw_close),
                adj_open=float(r.adj_open),
                adj_high=float(r.adj_high),
                adj_low=float(r.adj_low),
                adj_close=float(r.adj_close),
                volume=float(r.volume),
                amount=float(r.amount),
                turnover=float(r.turnover),
                is_suspended=bool(r.is_suspended),
            )
            for r in df.itertuples(index=False)
        ]

    # SH510300 (ETF benchmark) is fresh; SH510880 (tracked in release) is stale;
    # SH000300 (legacy index benchmark) and SH511010 (legacy enabled watchlist) are stale.
    db.upsert_bars(_to_bars("SH510300", fresh_df), source="test")
    db.upsert_bars(_to_bars("SH510880", stale_df), source="test")
    db.upsert_bars(_to_bars("SH000300", stale_df), source="test")
    db.upsert_bars(_to_bars("SH511010", stale_df), source="test")
    latest_dt = str(fresh_df["trade_date"].iloc[-1])
    db.upsert_trading_calendar(
        [str(d) for d in fresh_df["trade_date"]] + ["2026-12-30", "2026-12-31"]
    )

    svc = QuantService(
        config=cfg,
        db=db,
        tracked_items=[
            WatchlistItem(code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF, enabled=True),
            WatchlistItem(code="SH510880", name="红利ETF", asset_type=AssetType.ETF, enabled=True),
        ],
        strategy_key="etf_rotation",
    )

    report = svc.audit_data_quality()
    stale_warn_codes = [i.code for i in report.issues if i.category == "stale_symbol"]
    untracked_infos = [i for i in report.issues if i.category == "stale_untracked_symbols"]

    assert stale_warn_codes == ["SH510880"]
    assert "SH000300" not in stale_warn_codes
    assert "SH511010" not in stale_warn_codes
    assert len(untracked_infos) == 1
    assert untracked_infos[0].count == 2

    # Preclose readiness checks SH510300 (fresh), so stale SH000300 does NOT trigger ERROR
    preclose_report = svc.audit_preclose_readiness(reference_date=latest_dt)
    assert not any(i.category == "stale_benchmark_preclose" for i in preclose_report.issues)

    # If reference_date moves beyond SH510300's next day, stale SH510300 triggers ERROR
    stale_preclose = svc.audit_preclose_readiness(reference_date="2026-12-31")
    stale_bm_issues = [i for i in stale_preclose.issues if i.category == "stale_benchmark_preclose"]
    assert len(stale_bm_issues) == 1
    assert stale_bm_issues[0].code == "SH510300"
