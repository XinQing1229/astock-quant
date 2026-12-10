from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from astock_quant.config import (
    AppConfig,
    export_config_json_schema,
    load_config,
    load_infra_config,
    save_user_config,
)
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.universe import resolve_draft_universe_items
from astock_quant.jobs.queue import JobQueue, is_in_trading_yield_window
from astock_quant.jobs.worker import JobWorker
from astock_quant.models import (
    AccountSummary,
    AssetType,
    ConfirmOrderEntry,
    DailyBar,
    FactorBreakdown,
    JobLockClass,
    JobStatus,
    MarketRegime,
    OrderConfirmationRecord,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.scheduler.daily_runner import run_daily_workflow
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.maintenance import (
    acquire_maintenance_lock,
    prune_ephemeral_tables,
    restore_database_from_backup,
)
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION, bootstrap_initial_release
from astock_quant.storage.releases import (
    MissingActiveReleaseError,
    ReleaseRepository,
    ReleaseValidationError,
    RevisionConflictError,
)


def _make_bar(code: str, trade_date: str, close: float) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=close * 0.99,
        raw_high=close * 1.01,
        raw_low=close * 0.98,
        raw_close=close,
        adj_open=close * 0.99,
        adj_high=close * 1.01,
        adj_low=close * 0.98,
        adj_close=close,
        adj_factor=1.0,
        volume=10000.0,
        amount=10000.0 * 100.0 * close,
        turnover_rate=1.2,
        is_suspended=False,
        source="mock",
    )


def _seed_v7_database(db_path: Path) -> None:
    """Create a minimal Schema v7 SQLite database with pre-existing signals, trades, and watchlist."""
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA user_version = 7;
        CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO app_meta (key, value) VALUES ('schema_version', '7');

        CREATE TABLE watchlist (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            limit_pct REAL NOT NULL DEFAULT 0.10,
            use_market_regime INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1,
            notes TEXT NOT NULL DEFAULT '',
            benchmark_code TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );
        INSERT INTO watchlist (code, name, asset_type, limit_pct, use_market_regime, enabled)
        VALUES ('SH600519', '贵州茅台', 'STOCK', 0.10, 1, 1);

        CREATE TABLE instruments (
            code TEXT PRIMARY KEY,
            name TEXT NOT NULL DEFAULT '',
            asset_type TEXT NOT NULL,
            exchange TEXT NOT NULL DEFAULT '',
            board TEXT NOT NULL DEFAULT 'MAIN',
            limit_pct REAL NOT NULL DEFAULT 0.10,
            price_tick REAL NOT NULL DEFAULT 0.01,
            is_st INTEGER NOT NULL DEFAULT 0,
            list_date TEXT NOT NULL DEFAULT '',
            delist_date TEXT NOT NULL DEFAULT '',
            industry TEXT NOT NULL DEFAULT '',
            benchmark_code TEXT NOT NULL DEFAULT '',
            float_mv REAL NOT NULL DEFAULT 0.0,
            fundamental_risk INTEGER NOT NULL DEFAULT 0,
            fundamental_risk_reason TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT ''
        );

        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            side TEXT NOT NULL,
            shares INTEGER NOT NULL,
            price REAL NOT NULL,
            gross_amount REAL NOT NULL,
            commission REAL NOT NULL,
            stamp_duty REAL NOT NULL,
            transfer_fee REAL NOT NULL,
            total_fee REAL NOT NULL,
            net_cash_flow REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        INSERT INTO trades (
            account, trade_date, code, name, asset_type, side, shares, price,
            gross_amount, commission, stamp_duty, transfer_fee, total_fee, net_cash_flow, note, created_at
        ) VALUES (
            'paper', '2026-03-01', 'SH600519', '贵州茅台', 'STOCK', 'BUY', 100, 1500.0,
            150000.0, 37.5, 0.0, 1.5, 39.0, -150039.0, 'v7 trade', '2026-03-01T14:40:00+08:00'
        );

        CREATE TABLE daily_signals (
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            mode TEXT NOT NULL,
            profile_name TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account, trade_date, mode, profile_name)
        );
        INSERT INTO daily_signals (account, trade_date, mode, profile_name, payload_json, created_at)
        VALUES ('paper', '2026-03-01', 'review', 'aggressive', '{"account":"paper","mode":"review"}', '2026-03-01T15:30:00+08:00');
        """
    )
    conn.commit()
    conn.close()


def test_v7_to_v8_migration_preserves_daily_signals_and_bootstraps_idempotently(tmp_path: Path) -> None:
    db_path = tmp_path / "v7_upgrade.db"
    _seed_v7_database(db_path)

    db = QuantDB(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 8

    with db._read_conn() as conn:
        tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert {
            "config_releases",
            "release_audit_log",
            "config_drafts",
            "order_confirmations",
        }.issubset(tables)

        sig_row = conn.execute(
            "SELECT account, trade_date, mode, profile_name, release_id FROM daily_signals"
        ).fetchone()
        assert sig_row is not None
        assert int(sig_row["release_id"]) == 0
        assert sig_row["account"] == "paper"

        trade_cols = {
            r["name"] for r in conn.execute("PRAGMA table_info(trades)").fetchall()
        }
        assert "idempotency_key" in trade_cols
        assert "release_id" in trade_cols

    rel1 = bootstrap_initial_release(db)
    rel2 = bootstrap_initial_release(db)
    assert rel1.release_id == rel2.release_id
    assert rel1.version_tag == "v1"
    assert len(rel1.resolved_universe_json) == 1
    assert rel1.resolved_universe_json[0]["code"] == "SH600519"

    repo = ReleaseRepository(db)
    assert repo.get_active_release_id() == rel1.release_id
    draft = repo.get_draft("default")
    assert draft.base_release_id == rel1.release_id
    assert draft.revision == 1
    assert len(repo.list_releases()) == 1


def test_release_repository_draft_optimistic_lock_diff_validation_publish_and_o1_rollback(
    tmp_path: Path,
) -> None:
    db = QuantDB(tmp_path / "releases.db")
    db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    v1 = bootstrap_initial_release(db)
    repo = ReleaseRepository(db)

    draft = repo.get_draft("default")
    assert draft.revision == 1

    # Optimistic lock save
    updated_strategy = dict(draft.strategy_json)
    updated_strategy["max_positions"] = 6
    updated_universe = list(draft.resolved_universe_json) + [
        {
            "code": "SZ000858",
            "name": "五粮液",
            "asset_type": "STOCK",
            "limit_pct": 0.10,
            "use_market_regime": True,
            "enabled": True,
            "notes": "",
            "benchmark_code": "",
        }
    ]
    saved = repo.save_draft(
        draft.model_copy(
            update={
                "strategy_json": updated_strategy,
                "resolved_universe_json": updated_universe,
            }
        ),
        expected_revision=1,
    )
    assert saved.revision == 2

    # Stale revision must conflict
    with pytest.raises(RevisionConflictError):
        repo.save_draft(saved, expected_revision=1)

    # Diff detects both strategy change and universe addition
    diffs = repo.compute_draft_diff(saved, v1)
    assert any(d.section == "strategy" and d.path == "max_positions" and d.new_value == 6 for d in diffs)
    assert any(d.section == "resolved_universe" and d.path == "SZ000858" and d.change_type == "added" for d in diffs)

    # Validation rejects empty universe & invalid active_profile
    bad_empty = repo.validate_release_payload(
        saved.strategy_json, saved.profiles_json, saved.universe_spec_json, []
    )
    assert any("空标的池" in e for e in bad_empty)
    bad_strat = dict(saved.strategy_json)
    bad_strat["active_profile"] = "nonexistent_profile"
    bad_prof = repo.validate_release_payload(
        bad_strat, saved.profiles_json, saved.universe_spec_json, saved.resolved_universe_json
    )
    assert any("nonexistent_profile" in e for e in bad_prof)

    # Publish v2
    v2 = repo.publish_draft(
        note="调整最大持仓并新增五粮液",
        expected_revision=saved.revision,
        expected_active_release_id=v1.release_id,
    )
    assert v2.version_tag == "v2"
    assert v2.parent_release_id == v1.release_id
    assert repo.get_active_release_id() == v2.release_id

    # Publish with empty universe fails with ReleaseValidationError
    cur_draft = repo.get_draft("default")
    empty_draft = repo.save_draft(
        cur_draft.model_copy(update={"resolved_universe_json": []}),
        expected_revision=cur_draft.revision,
    )
    with pytest.raises(ReleaseValidationError):
        repo.publish_draft(
            note="非法空池",
            expected_revision=empty_draft.revision,
            expected_active_release_id=v2.release_id,
        )

    # O(1) rollback to v1 does not insert new config_releases row, appends audit log
    releases_before = len(repo.list_releases())
    rolled = repo.rollback_to_release(
        v1.release_id,
        note="紧急回滚至 v1",
        expected_active_release_id=v2.release_id,
    )
    assert rolled.release_id == v1.release_id
    assert repo.get_active_release_id() == v1.release_id
    assert len(repo.list_releases()) == releases_before
    audits = repo.list_audit_log()
    assert audits[0].action == "rollback"
    assert audits[0].from_release_id == v2.release_id
    assert audits[0].to_release_id == v1.release_id


def test_infra_config_isolation_fail_closed_and_json_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTOCK_ACTIVE_PROFILE", "conservative")
    monkeypatch.setenv("ASTOCK_SCORING_MODE", "hacked_mode")
    monkeypatch.setenv("ASTOCK_CFG__STRATEGY__MAX_POSITIONS", "99")
    monkeypatch.setenv("ASTOCK_DB_PATH", str(tmp_path / "env_infra.db"))
    monkeypatch.setenv("ASTOCK_NOTIFY_ENABLED", "true")

    infra_cfg = load_infra_config()
    assert infra_cfg.database.path == str(tmp_path / "env_infra.db")
    assert infra_cfg.notify.enabled is True
    # Strategy env overrides must be ignored by load_infra_config
    assert infra_cfg.strategy.scoring_mode != "hacked_mode"
    assert infra_cfg.strategy.max_positions != 99

    # Production config/user.yaml write guard
    with pytest.raises(RuntimeError, match="save_user_config 已废弃"):
        save_user_config({"notify": {"enabled": True}})

    # Fail-Closed QuantService.for_release when no active release exists
    db = QuantDB(tmp_path / "fail_closed.db")
    with pytest.raises(MissingActiveReleaseError):
        QuantService.for_release(db, infra_cfg)

    # After bootstrap, for_release & for_draft work cleanly
    db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    rel = bootstrap_initial_release(db)
    svc_rel = QuantService.for_release(db, infra_cfg)
    assert svc_rel.release_id == rel.release_id
    assert svc_rel.release_version_tag == "v1"
    assert svc_rel.is_draft is False
    assert [it.code for it in svc_rel.list_watchlist()] == ["SH600519"]

    svc_draft = QuantService.for_draft(db, infra_cfg)
    assert svc_draft.is_draft is True
    assert svc_draft.release_id is None

    # JSON Schema export
    schema = export_config_json_schema()
    assert schema["schema_version"] == "v8"
    assert set(schema["sections"].keys()) == {"strategy", "risk_profile", "universe"}
    assert "groups" in schema["ui_schema"]["strategy"]


def test_universe_decoupled_from_watchlist_and_market_data_batch_yield(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "universe_batch.db")
    assert db.list_watchlist(enabled_only=False) == []

    resolved_items, _sync_res = resolve_draft_universe_items(
        db,
        presets=["hs300"],
        include_etfs=False,
        enrich_metadata=False,
        save_snapshot=False,
        constituent_fetcher=lambda _preset: [
            {"code": "600519", "name": "贵州茅台"},
            {"code": "000858", "name": "五粮液"},
        ],
    )
    assert len(resolved_items) == 2
    assert {r.code for r in resolved_items} == {"SH600519", "SZ000858"}
    # Must NOT write to deprecated watchlist table
    assert db.list_watchlist(enabled_only=False) == []

    # MarketDataService.sync_market_data batching + trading-window yield
    cfg = load_config()
    cfg.database.path = str(tmp_path / "universe_batch.db")
    cfg.market.request_delay_sec = 0.0
    cfg.market.sync_max_workers = 1

    class MockProvider:
        def fetch_history(self, code: str, asset_type: AssetType, start_date: str, end_date: str, **_: Any) -> list[DailyBar]:
            return [_make_bar(code, "2026-03-04", 10.0)]

    md = MarketDataService(db, cfg, provider=MockProvider())  # type: ignore[arg-type]
    items = [
        WatchlistItem(code=f"SH60000{i}", name=f"股票{i}", asset_type=AssetType.STOCK, limit_pct=0.10)
        for i in range(5)
    ]
    calls = {"n": 0}

    def yield_after_first_batch() -> bool:
        calls["n"] += 1
        return calls["n"] >= 2

    report = md.sync_market_data(
        items,
        include_benchmark=False,
        sync_calendar_online=False,
        batch_size=2,
        should_yield=yield_after_first_batch,
    )
    assert report.yielded_for_window is True
    assert report.batches_completed == 1
    assert len(report.counts) == 2
    assert len(report.remaining_codes) == 3


def test_protected_holding_exit_only_overlay_and_batch_confirmation(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "protected_confirm.db")
    db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    rel1 = bootstrap_initial_release(db)
    infra_cfg = load_infra_config()
    infra_cfg.database.auto_backup_enabled = False
    svc = QuantService.for_release(db, infra_cfg)

    # Seed position in SZ000001 which is NOT in release v1 universe -> protected_holding=True
    svc.import_position(
        account="paper",
        code="SZ000001",
        name="平安银行",
        asset_type=AssetType.STOCK,
        shares=1000,
        avg_cost=10.0,
        entry_date="2026-03-01",
        set_cash=5000.0,
        available_shares=1000,
    )
    tracked = svc._collect_tracked_items(account="paper")
    prot_item = next(it for it in tracked if it.code == "SZ000001")
    assert prot_item.protected_holding is True
    in_pool_item = next(it for it in tracked if it.code == "SH600519")
    assert in_pool_item.protected_holding is False

    # allocate_orders blocks BUY on protected_codes while allowing SELL
    regime = RegimeStatus(
        trade_date="2026-03-05",
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=4000.0,
        ma20=3900.0,
        ma60=3800.0,
        ret_10d=0.03,
        ret_20d=0.05,
        max_total_exposure=1.0,
        buy_threshold=55.0,
        summary="bull",
    )
    sig_prot = SignalResult(
        code="SZ000001",
        name="平安银行",
        asset_type=AssetType.STOCK,
        trade_date="2026-03-05",
        mode="preclose",
        price=10.5,
        prev_close=10.0,
        change_pct=0.05,
        action=SignalAction.BUY,
        score=90.0,
        breakdown=FactorBreakdown(total_score=90.0),
        risk=RiskEvaluation(),
        atr_raw=0.3,
    )
    summary = svc.ledger.get_account_summary("paper", {"SZ000001": 10.5})
    orders = allocate_orders(
        signals=[sig_prot],
        summary=summary,
        regime=regime,
        config=svc.config,
        fee_config=svc.ledger.get_account_fees("paper"),
        profile=svc.config.active_risk_profile,
        protected_codes={"SZ000001"},
    )
    o_prot = next(o for o in orders if o.code == "SZ000001")
    assert o_prot.side != OrderSide.BUY
    assert o_prot.delta_shares <= 0

    # confirm_trades_batch rejects BUY on protected holding
    with pytest.raises(ValueError, match="脱池保护态"):
        svc.confirm_trades_batch(
            account="paper",
            trade_date="2026-03-05",
            entries=[ConfirmOrderEntry(code="SZ000001", side=OrderSide.BUY, shares=100, price=10.5)],
            submission_batch_uuid="batch-prot-buy",
            expected_active_release_id=rel1.release_id,
        )

    # confirm_trades_batch rejects non-100-share BUY lot
    with pytest.raises(ValueError, match="100"):
        svc.confirm_trades_batch(
            account="paper",
            trade_date="2026-03-05",
            entries=[ConfirmOrderEntry(code="SH600519", side=OrderSide.BUY, shares=150, price=10.0)],
            submission_batch_uuid="batch-odd-lot",
            expected_active_release_id=rel1.release_id,
        )

    # SELL-first-then-BUY atomic execution: cash starts at 5000, selling 1000*10.5=10500 unlocks buying 100*100=10000
    resp1 = svc.confirm_trades_batch(
        account="paper",
        trade_date="2026-03-05",
        entries=[
            ConfirmOrderEntry(code="SH600519", side=OrderSide.BUY, shares=100, price=100.0),
            ConfirmOrderEntry(code="SZ000001", side=OrderSide.SELL, shares=1000, price=10.5),
        ],
        submission_batch_uuid="batch-atomic-001",
        expected_active_release_id=rel1.release_id,
    )
    assert len(resp1.trades) == 2
    assert resp1.trades[0].side == OrderSide.SELL
    assert resp1.trades[1].side == OrderSide.BUY
    assert resp1.idempotent_reused_count == 0
    cash_after_first = svc.db.get_account("paper")["cash"]

    # Idempotent retry with same submission_batch_uuid
    resp2 = svc.confirm_trades_batch(
        account="paper",
        trade_date="2026-03-05",
        entries=[
            ConfirmOrderEntry(code="SH600519", side=OrderSide.BUY, shares=100, price=100.0),
            ConfirmOrderEntry(code="SZ000001", side=OrderSide.SELL, shares=1000, price=10.5),
        ],
        submission_batch_uuid="batch-atomic-001",
        expected_active_release_id=rel1.release_id,
    )
    assert resp2.idempotent_reused_count == 2
    assert svc.db.get_account("paper")["cash"] == cash_after_first
    assert len(svc.db.list_trades("paper")) == 2

    # Superseding prior release order_confirmations
    db.upsert_order_confirmation(
        OrderConfirmationRecord(
            account="paper",
            trade_date="2026-03-06",
            release_id=rel1.release_id,
            code="SH600519",
            side=OrderSide.BUY,
            suggested_shares=100,
            confirmed_shares=0,
            remaining_shares=100,
            status="pending",
        )
    )
    superseded = db.mark_order_confirmations_superseded(
        "paper", "2026-03-06", active_release_id=rel1.release_id + 1
    )
    assert superseded == 1
    row = db.get_order_confirmation("paper", "2026-03-06", rel1.release_id, "SH600519", OrderSide.BUY)
    assert row is not None and row.status == "superseded"


def test_ops_db_job_queue_dedupe_cooldown_stale_reclaim_and_trading_window_yield(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops_db = tmp_path / "ops.db"
    queue = JobQueue(ops_db)

    # Deduplication on active job
    j1, created1 = queue.enqueue(
        "sync_data", {"scope": "all"}, lock_class=JobLockClass.DATA_WRITE, dedupe_key="sync:all"
    )
    j2, created2 = queue.enqueue(
        "sync_data", {"scope": "all"}, lock_class=JobLockClass.DATA_WRITE, dedupe_key="sync:all"
    )
    assert created1 is True and created2 is False
    assert j1.job_id == j2.job_id

    # Claim & lock-class serialization
    claimed = queue.claim_next_job(worker_pid=12345)
    assert claimed is not None and claimed.job_id == j1.job_id
    j3, _ = queue.enqueue(
        "sync_data", {"scope": "other"}, lock_class=JobLockClass.DATA_WRITE, dedupe_key="sync:other"
    )
    assert queue.claim_next_job(worker_pid=12346) is None  # DATA_WRITE already running

    # Complete j1 -> 30s cooldown prevents immediate duplicate enqueue with same dedupe_key
    queue.complete_job(j1.job_id, result_ref={"ok": True})
    j_cool, created_cool = queue.enqueue(
        "sync_data",
        {"scope": "all"},
        lock_class=JobLockClass.DATA_WRITE,
        dedupe_key="sync:all",
        cooldown_sec=30,
    )
    assert created_cool is False
    assert j_cool.job_id == j1.job_id

    # Reclaim stale job when heartbeat is old
    claimed3 = queue.claim_next_job(worker_pid=999999)
    assert claimed3 is not None and claimed3.job_id == j3.job_id
    stale_ts = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(minutes=10)).isoformat(timespec="seconds")
    with queue._connect(write=True) as conn:
        conn.execute(
            "UPDATE async_jobs SET heartbeat_at = ? WHERE job_id = ?",
            (stale_ts, j3.job_id),
        )
    reclaimed = queue.reclaim_stale_jobs(timeout_sec=60)
    assert j3.job_id in reclaimed
    assert queue.get_job(j3.job_id).status == JobStatus.FAILED  # type: ignore[union-attr]

    # Trading yield window check (Mon-Fri 14:25-15:05)
    tz = ZoneInfo("Asia/Shanghai")
    assert is_in_trading_yield_window(datetime(2026, 3, 4, 14, 30, tzinfo=tz)) is True  # Wed
    assert is_in_trading_yield_window(datetime(2026, 3, 4, 15, 10, tzinfo=tz)) is False
    assert is_in_trading_yield_window(datetime(2026, 3, 7, 14, 30, tzinfo=tz)) is False  # Sat

    # Worker yields DATA_WRITE job during trading window (Wed 14:30 CN)
    win_dt = datetime(2026, 3, 4, 14, 30, tzinfo=tz)
    j_win, _ = queue.enqueue("sync_market", {}, lock_class=JobLockClass.DATA_WRITE, dedupe_key="sync:win", now_dt=win_dt)
    worker = JobWorker(ops_db_path=ops_db, db_path=tmp_path / "quant.db", now_fn=lambda: win_dt)
    res_job = worker.run_once()
    assert res_job is not None and res_job.job_id == j_win.job_id
    requeued = queue.get_job(j_win.job_id)
    assert requeued is not None
    assert requeued.status == JobStatus.QUEUED
    assert requeued.not_before is not None and "15:05:00" in requeued.not_before


def test_maintenance_lock_wal_safe_restore_and_daily_runner_respects_exclusive_lock(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "maint.db"
    ops_db_path = tmp_path / "ops.db"
    db = QuantDB(db_path)
    db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    backup_file = db.backup_to(tmp_path / "backup_before.db")

    # Mutate live DB after backup
    db.upsert_watchlist(
        WatchlistItem(code="SZ000858", name="五粮液", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    assert len(db.list_watchlist()) == 2

    # WAL-safe restore brings DB back to 1 symbol cleanly
    restore_res = restore_database_from_backup(
        db_path, backup_file, safety_backup_dir=tmp_path / "safety"
    )
    assert restore_res["target_db"] == str(db_path)
    reopened = QuantDB(db_path)
    assert [it.code for it in reopened.list_watchlist()] == ["SH600519"]

    # Daily runner respects exclusive maintenance lock -> returns skipped_locked
    cfg = load_config()
    cfg.database.path = str(db_path)
    svc = QuantService(cfg, db=reopened)
    with acquire_maintenance_lock(db_path, exclusive=True, timeout_sec=1.0):
        wf_res = run_daily_workflow(svc, slot="preclose", run_date="2026-03-05", notify=False)
    assert wf_res.status == "skipped_locked"

    # prune_ephemeral_tables prunes expired async_jobs (>30d) in ops.db
    queue = JobQueue(ops_db_path)
    old_job, _ = queue.enqueue("backtest", {}, lock_class=JobLockClass.CPU_READONLY)
    queue.claim_next_job(worker_pid=4242)
    queue.complete_job(old_job.job_id, result_ref={"ok": True})
    old_ts = (datetime.now(ZoneInfo("Asia/Shanghai")) - timedelta(days=45)).isoformat(timespec="seconds")
    with queue._connect(write=True) as conn:
        conn.execute(
            "UPDATE async_jobs SET finished_at = ? WHERE job_id = ?",
            (old_ts, old_job.job_id),
        )
    prune_res = prune_ephemeral_tables(db_path, ops_db_path=ops_db_path, keep_async_jobs_days=30)
    assert prune_res["deleted_async_jobs"] == 1
    assert queue.get_job(old_job.job_id) is None
