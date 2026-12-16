"""Deep integration tests for concurrency contention, crash recovery, worker/supervisor resilience, and daily runner fault paths."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astock_quant.config import FeeConfig, load_config, load_infra_config
from astock_quant.jobs.handlers import TradingWindowYield
from astock_quant.jobs.queue import JobQueue
from astock_quant.jobs.worker import JobWorker, main as worker_main
from astock_quant.models import (
    AssetType,
    ConfirmOrderEntry,
    DataQualityIssue,
    DataQualityReport,
    JobLockClass,
    JobStatus,
    OrderSide,
    WatchlistItem,
)
from astock_quant.scheduler.daily_runner import (
    _acquire_runner_lock,
    _parse_workflow_state,
    run_daily_workflow,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository, RevisionConflictError
from astock_quant.web_server.supervisor import ProcessSupervisor, SupervisorLockError

CN_TZ = timezone(timedelta(hours=8))


def test_job_queue_concurrent_claim_and_stale_reclamation(tmp_path: Path) -> None:
    """10 threads racing to claim 6 queued jobs must claim each job at most once, with stale recovery."""
    ops_db = tmp_path / "ops.db"
    q = JobQueue(ops_db, busy_timeout_ms=5000)
    enqueued_ids: set[str] = set()
    for i in range(6):
        rec, _ = q.enqueue(
            job_type="run_backtest",
            lock_class=JobLockClass.CPU_READONLY,
            payload={"idx": i},
            dedupe_key=f"race_bt_{i}",
        )
        enqueued_ids.add(rec.job_id)

    barrier = threading.Barrier(10)

    def _claim(worker_idx: int) -> str | None:
        local_q = JobQueue(ops_db, busy_timeout_ms=5000)
        barrier.wait()
        job = local_q.claim_next_job(worker_pid=10000 + worker_idx)
        return job.job_id if job is not None else None

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_claim, range(10)))

    claimed = [jid for jid in results if jid is not None]
    assert len(claimed) == 6
    assert len(set(claimed)) == 6  # Strictly unique, zero double-claims
    assert set(claimed) == enqueued_ids

    # Simulate dead workers by advancing clock beyond stale_timeout_sec -> stale jobs reclaimed
    future_dt = datetime.now(CN_TZ) + timedelta(seconds=180)
    reclaimed = q.reclaim_stale_jobs(timeout_sec=60.0, now_dt=future_dt)
    assert len(reclaimed) >= 6
    for jid in enqueued_ids:
        rec = q.get_job(jid)
        assert rec is not None
        assert rec.status in (JobStatus.QUEUED, JobStatus.FAILED)


def test_release_draft_optimistic_lock_concurrent_race(tmp_path: Path) -> None:
    """8 threads saving a draft with the same expected_revision: exactly 1 succeeds, 7 hit RevisionConflictError."""
    db_path = tmp_path / "quant.db"
    db = QuantDB(db_path, busy_timeout_ms=5000)
    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()
    initial_draft = repo.get_draft()
    base_rev = initial_draft.revision

    barrier = threading.Barrier(8)

    def _attempt_save(idx: int) -> str:
        thread_db = QuantDB(db_path, busy_timeout_ms=5000)
        thread_repo = ReleaseRepository(thread_db)
        d = thread_repo.get_draft()
        updated_strategy = dict(d.strategy_json or {})
        updated_strategy["max_positions"] = 5 + idx
        barrier.wait()
        try:
            thread_repo.save_draft(
                d.model_copy(update={"strategy_json": updated_strategy}),
                expected_revision=base_rev,
            )
            return "ok"
        except RevisionConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(_attempt_save, range(8)))

    assert outcomes.count("ok") == 1
    assert outcomes.count("conflict") == 7
    assert repo.get_draft().revision == base_rev + 1


def test_front_trade_confirm_concurrent_idempotency_race(tmp_path: Path) -> None:
    """6 threads concurrently confirming the same BUY with the same idempotency_key record exactly 1 trade."""
    db_path = tmp_path / "quant.db"
    cfg = load_config()
    db = QuantDB(db_path, busy_timeout_ms=5000)
    repo = ReleaseRepository(db)
    rel = repo.bootstrap_initial_release()
    db.ensure_account("paper", label="模拟盘", initial_capital=100000.0, fees=FeeConfig())
    db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )

    barrier = threading.Barrier(6)
    shared_key = "front:paper:2026-12-10:SH600519:BUY:batch-race-1"

    def _confirm(_idx: int) -> tuple[int, int]:
        t_db = QuantDB(db_path, busy_timeout_ms=5000)
        t_svc = QuantService.for_release(t_db, cfg, release_id=rel.release_id)
        entry = ConfirmOrderEntry(
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=100.0,
            idempotency_key=shared_key,
        )
        barrier.wait()
        res = t_svc.confirm_trades_batch(
            account="paper",
            trade_date="2026-12-10",
            entries=[entry],
            submission_batch_uuid="batch-race-1",
            expected_active_release_id=rel.release_id,
        )
        return len(res.trades), res.idempotent_reused_count

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_confirm, range(6)))

    assert all(n_trades == 1 for n_trades, _ in results)
    # Exactly 1 inserted fresh (reused=0), 5 reused idempotently (reused=1)
    reused_counts = [reused for _, reused in results]
    assert reused_counts.count(0) == 1
    assert reused_counts.count(1) == 5

    trades = db.list_trades("paper")
    assert len(trades) == 1
    pos = db.get_position("paper", "SH600519")
    assert pos is not None and pos.total_shares == 100
    acct = db.get_account("paper")
    assert acct is not None
    # Cash deducted exactly once (~10000 + fee), never 2x..6x
    assert 89900.0 < float(acct["cash"]) < 90000.0


def test_worker_trading_window_yield_maintenance_failure_and_subprocess_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify JobWorker trading-window yield, MAINTENANCE_EXCLUSIVE failure cleanup, CPU subprocess crash/cancel, and CLI main."""
    db_path = tmp_path / "quant.db"
    ops_db = tmp_path / "ops.db"
    infra = load_infra_config()
    QuantDB(db_path)
    q = JobQueue(ops_db)

    # 1. Pre-execution DATA_WRITE yield during 14:30 trading window
    in_window_dt = datetime(2026, 12, 10, 14, 30, 0, tzinfo=CN_TZ)
    worker_win = JobWorker(ops_db, db_path=db_path, infra_config=infra, now_fn=lambda: in_window_dt)
    j_yield, _ = q.enqueue(job_type="sync_market", lock_class=JobLockClass.DATA_WRITE, payload={})
    claimed = q.claim_next_job(worker_pid=os.getpid(), now_dt=in_window_dt)
    assert claimed is not None and claimed.job_id == j_yield.job_id
    after_yield = worker_win.execute_claimed_job(claimed)
    assert after_yield.status == JobStatus.QUEUED
    assert after_yield.stage == "yielded_for_trading_window"
    assert after_yield.not_before is not None
    q.cancel_job(j_yield.job_id)

    # 2. Mid-job TradingWindowYield preserves remaining_codes in payload
    out_window_dt = datetime(2026, 12, 10, 16, 0, 0, tzinfo=CN_TZ)
    worker = JobWorker(ops_db, db_path=db_path, infra_config=infra, now_fn=lambda: out_window_dt)
    j_mid, _ = q.enqueue(
        job_type="sync_market",
        lock_class=JobLockClass.DATA_WRITE,
        payload={"force_in_window": True},
        dedupe_key="mid_yield_job",
    )
    claimed_mid = q.claim_next_job(worker_pid=os.getpid(), now_dt=out_window_dt)
    assert claimed_mid is not None and claimed_mid.job_id == j_mid.job_id

    monkeypatch.setattr(
        "astock_quant.jobs.worker.execute_job",
        lambda *a, **kw: (_ for _ in ()).throw(
            TradingWindowYield("2026-12-10T15:10:00+08:00", remaining_codes=["SH600519", "SZ000858"])
        ),
    )
    after_mid = worker.execute_claimed_job(claimed_mid)
    assert after_mid.status == JobStatus.QUEUED
    assert after_mid.stage == "yielded_for_trading_window"
    assert after_mid.payload.get("remaining_codes") == ["SH600519", "SZ000858"]

    # 3. MAINTENANCE_EXCLUSIVE job that raises must fail_job AND always clear maintenance mode
    j_maint, _ = q.enqueue(job_type="data_vacuum", lock_class=JobLockClass.MAINTENANCE_EXCLUSIVE, payload={})
    claimed_maint = q.claim_next_job(
        worker_pid=os.getpid(),
        lock_classes=[JobLockClass.MAINTENANCE_EXCLUSIVE],
        now_dt=out_window_dt,
    )
    assert claimed_maint is not None and claimed_maint.job_id == j_maint.job_id
    monkeypatch.setattr(
        "astock_quant.jobs.worker.execute_job",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("disk full during vacuum")),
    )
    after_maint = worker.execute_claimed_job(claimed_maint)
    assert after_maint.status == JobStatus.FAILED
    assert "disk full" in after_maint.error_message
    assert q.get_maintenance_state()["in_maintenance"] is False

    # 4. CPU_READONLY subprocess crash (exit_code=137) marks running job failed
    worker_sub = JobWorker(
        ops_db,
        db_path=db_path,
        infra_config=infra,
        use_subprocess_for_cpu=True,
        now_fn=lambda: out_window_dt,
    )
    j_crash, _ = q.enqueue(
        job_type="run_backtest",
        lock_class=JobLockClass.CPU_READONLY,
        payload={},
        dedupe_key="cpu_crash_1",
    )
    claimed_crash = q.claim_next_job(
        worker_pid=os.getpid(),
        lock_classes=[JobLockClass.CPU_READONLY],
        now_dt=out_window_dt,
    )
    assert claimed_crash is not None and claimed_crash.job_id == j_crash.job_id

    class _CrashingProc:
        pid = 99999
        def poll(self) -> int:
            return 137

    monkeypatch.setattr("astock_quant.jobs.worker.subprocess.Popen", lambda *a, **kw: _CrashingProc())
    worker_sub._run_cpu_in_subprocess(claimed_crash)
    crashed_rec = q.get_job(j_crash.job_id)
    assert crashed_rec is not None
    assert crashed_rec.status == JobStatus.FAILED
    assert "137" in crashed_rec.error_message

    # 5. CPU_READONLY subprocess cancellation terminates process group cleanly
    j_cancel, _ = q.enqueue(
        job_type="run_backtest",
        lock_class=JobLockClass.CPU_READONLY,
        payload={},
        dedupe_key="cpu_cancel_1",
    )
    claimed_cancel = q.claim_next_job(
        worker_pid=os.getpid(),
        lock_classes=[JobLockClass.CPU_READONLY],
        now_dt=out_window_dt,
    )
    assert claimed_cancel is not None and claimed_cancel.job_id == j_cancel.job_id
    q.cancel_job(j_cancel.job_id)

    terminated: list[bool] = []

    class _RunningProc:
        pid = 99998
        def poll(self) -> int | None:
            return None

    monkeypatch.setattr("astock_quant.jobs.worker.subprocess.Popen", lambda *a, **kw: _RunningProc())
    monkeypatch.setattr(worker_sub, "_terminate_process_group", lambda _p: terminated.append(True))
    worker_sub._run_cpu_in_subprocess(claimed_cancel)
    assert terminated == [True]

    # 6. worker.main CLI entrypoint: missing job id returns 1; --once on empty queue returns 0
    assert worker_main(["--ops-db", str(ops_db), "--db", str(db_path), "--run-job-id", "does-not-exist"]) == 1
    assert worker_main(["--ops-db", str(ops_db), "--db", str(db_path), "--once"]) == 0


def test_supervisor_lifecycle_backoff_maintenance_failure_and_kill_escalation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify ProcessSupervisor cross-process lock, SIGKILL escalation, maintenance failure recovery, and worker restart cap."""
    db_path = tmp_path / "quant.db"
    ops_db = tmp_path / "ops.db"
    QuantDB(db_path)
    q = JobQueue(ops_db)

    sup = ProcessSupervisor(db_path=db_path, ops_db_path=ops_db, shutdown_timeout_sec=0.6)
    env = sup._build_child_env()
    assert env["ASTOCK_WEB_DB_PATH"] == str(db_path)
    assert env["ASTOCK_WEB_OPS_DB_PATH"] == str(ops_db)
    assert "PYTHONPATH" in env

    # 1. Real cross-process singleton lock contention via subprocess
    lock_holder_code = (
        "import fcntl, sys, time; "
        f"fh = open({str(sup.lock_path)!r}, 'a+'); "
        "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); "
        "print('LOCKED', flush=True); "
        "time.sleep(10)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", lock_holder_code],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        with pytest.raises(SupervisorLockError):
            sup.acquire_singleton_lock()
    finally:
        sup._terminate_proc_group(holder, timeout_sec=1.0)

    # After holder exits, lock can be acquired and released cleanly
    sup.acquire_singleton_lock()
    sup.release_singleton_lock()

    # 2. SIGKILL escalation when a child process ignores SIGTERM
    stubborn_code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('READY', flush=True); "
        "time.sleep(30)"
    )
    stubborn = subprocess.Popen(
        [sys.executable, "-c", stubborn_code],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    assert stubborn.stdout is not None
    assert stubborn.stdout.readline().strip() == "READY"
    sup._terminate_proc_group(stubborn, timeout_sec=0.5)
    assert stubborn.poll() is not None  # Force-killed by SIGKILL

    # 3. orchestrate_pending_maintenance failure still clears maintenance mode and respawns API + Worker
    j_maint, _ = q.enqueue(job_type="data_vacuum", lock_class=JobLockClass.MAINTENANCE_EXCLUSIVE, payload={})
    spawned: list[str] = []

    class _FakeAliveProc:
        def __init__(self, name: str) -> None:
            self.name = name
            self.returncode: int | None = None
        def poll(self) -> int | None:
            return self.returncode

    sup._api_proc = _FakeAliveProc("api0")  # type: ignore[assignment]
    sup._worker_proc = _FakeAliveProc("worker0")  # type: ignore[assignment]
    monkeypatch.setattr(sup, "_terminate_proc_group", lambda proc, timeout_sec=10.0: setattr(proc, "returncode", 0) if proc else None)
    monkeypatch.setattr(sup, "_spawn_api", lambda: spawned.append("api") or _FakeAliveProc("api_new"))
    monkeypatch.setattr(sup, "_spawn_worker", lambda: spawned.append("worker") or _FakeAliveProc("worker_new"))
    monkeypatch.setattr(
        "astock_quant.web_server.supervisor.execute_job",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("simulated vacuum crash")),
    )

    res_job = sup.orchestrate_pending_maintenance(q)
    assert res_job is not None and res_job.job_id == j_maint.job_id
    assert res_job.status == JobStatus.FAILED
    assert q.get_maintenance_state()["in_maintenance"] is False
    assert spawned == ["api", "worker"]

    # 4. run() loop: repeated worker crashes trigger backoff restarts and stop cleanly at _MAX_WORKER_RESTARTS
    sup2 = ProcessSupervisor(db_path=db_path, ops_db_path=ops_db, shutdown_timeout_sec=0.5)
    worker_spawn_count = 0

    class _AlwaysCrashWorker:
        returncode = 1
        def poll(self) -> int:
            return 1

    def _spawn_crashing_worker() -> Any:
        nonlocal worker_spawn_count
        worker_spawn_count += 1
        return _AlwaysCrashWorker()

    monkeypatch.setattr("astock_quant.web_server.supervisor._BACKOFF_SECONDS", (0.0, 0.0, 0.0, 0.0, 0.0))
    monkeypatch.setattr("astock_quant.web_server.supervisor.time.sleep", lambda _s: None)
    monkeypatch.setattr(sup2, "_spawn_api", lambda: _FakeAliveProc("api_ok"))
    monkeypatch.setattr(sup2, "_spawn_worker", _spawn_crashing_worker)
    monkeypatch.setattr(sup2, "_terminate_proc_group", lambda *a, **kw: None)

    rc = sup2.run()
    assert rc == 0
    assert worker_spawn_count == 6  # 1 initial + 5 restarts
    assert sup2._lock_fh is None  # Singleton lock released in finally


def test_daily_runner_crash_recovery_lock_skip_quality_gate_and_failure_persistence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify daily_runner lock skip, empty calendar fallback, crash recovery, quality gate blocking, and failure webhooks."""
    cfg = load_config()
    cfg.notify.enabled = True
    cfg.notify.webhook_url = "https://example.invalid/hook"
    db = QuantDB(tmp_path / "daily.db")
    db.ensure_account("paper", label="模拟盘", initial_capital=100000.0, fees=FeeConfig())
    svc = QuantService(config=cfg, db=db)

    # Helper checks: _parse_workflow_state legacy & invalid JSON handling
    assert _parse_workflow_state(None) == ("", {})
    assert _parse_workflow_state("not-json") == ("completed", {})
    assert _parse_workflow_state('["list"]') == ("completed", {})
    assert _parse_workflow_state('{"finished_at": "x"}') == ("completed", {"finished_at": "x"})

    # 1. Invalid slot raises ValueError
    with pytest.raises(ValueError, match="Unsupported daily workflow slot"):
        run_daily_workflow(svc, "intraday", run_date="2026-12-10", notify=False)

    # 2. Runner file lock held -> returns skipped_locked
    lock_path = db.db_path.parent / ".daily_runner.lock"
    with _acquire_runner_lock(lock_path) as held:
        assert held is True
        res_locked = run_daily_workflow(svc, "review", run_date="2026-12-10", accounts=["paper"], notify=False)
        assert res_locked.status == "skipped_locked"

    # 3. Empty trading calendar falls back to weekday heuristic (Sunday 2026-12-13 -> skipped_non_trading_day)
    monkeypatch.setattr(svc.market_data, "ensure_trading_calendar", lambda reference_date=None: (False, []))
    res_sun = run_daily_workflow(svc, "review", run_date="2026-12-13", accounts=["paper"], notify=False)
    assert res_sun.status == "skipped_non_trading_day"
    assert res_sun.is_trading_day is False

    # Seed trading day 2026-12-10 (Thursday)
    db.upsert_trading_calendar(["2026-12-10"])
    sent_webhooks: list[tuple[str, str]] = []

    def fake_send_webhook(_cfg, title, _md, template_color="blue"):
        sent_webhooks.append((title, template_color))
        return True, "ok"

    monkeypatch.setattr("astock_quant.scheduler.daily_runner.send_webhook", fake_send_webhook)

    # 4. Pre-seeded stuck "running" state -> recovers & retries; preclose quality gate ERROR -> blocked_data_quality
    db.set_meta(
        "daily_workflow:preclose:2026-12-10",
        json.dumps({"status": "running", "started_at": "2026-12-10T14:30:00+08:00"}),
    )
    monkeypatch.setattr(
        svc,
        "audit_preclose_readiness",
        lambda reference_date=None: DataQualityReport(
            checked_at="2026-12-10T14:30:00+08:00",
            schema_version=13,
            total_symbols=1,
            total_bars=10,
            issues=[
                DataQualityIssue(
                    severity="ERROR",
                    category="missing_benchmark",
                    message="SH000300 missing bar",
                )
            ],
        ),
    )
    res_pre_blk = run_daily_workflow(svc, "preclose", run_date="2026-12-10", accounts=["paper"], notify=True)
    assert res_pre_blk.status == "blocked_data_quality"
    assert any("已自动恢复重试" in w for w in res_pre_blk.warnings)
    assert any("门禁阻断" in title and color == "red" for title, color in sent_webhooks)

    # 5. Review workflow: sync_errors + reconcile mismatch + unhandled exception -> persists failed & sends red alerts
    sent_webhooks.clear()
    monkeypatch.setattr(svc, "sync_market_data", lambda **kw: ({"SH600519": 1}, {"SZ000858": "timeout"}))
    monkeypatch.setattr(
        svc.market_data,
        "reconcile_batch",
        lambda *a, **kw: {"mismatched_symbols": ["SH600519"]},
    )
    monkeypatch.setattr(
        svc,
        "audit_data_quality",
        lambda: DataQualityReport(
            checked_at="2026-12-10T15:35:00+08:00",
            schema_version=13,
            total_symbols=1,
            total_bars=10,
            issues=[],
        ),
    )
    monkeypatch.setattr(
        svc,
        "generate_dual_decisions",
        lambda **kw: (_ for _ in ()).throw(RuntimeError("simulated decision crash")),
    )

    res_fail = run_daily_workflow(svc, "review", run_date="2026-12-10", accounts=["paper"], notify=True)
    assert res_fail.status == "failed"
    assert any("同步告警" in t and c == "red" for t, c in sent_webhooks)
    assert any("对账告警" in t and c == "orange" for t, c in sent_webhooks)
    assert any("执行异常" in t and c == "red" for t, c in sent_webhooks)
    persisted_status, _ = _parse_workflow_state(db.get_meta("daily_workflow:review:2026-12-10"))
    assert persisted_status == "failed"

    # 6. Retry after "failed" succeeds when decision engine recovers, and next run is idempotently skipped
    monkeypatch.setattr(svc, "generate_dual_decisions", lambda **kw: {})
    res_ok = run_daily_workflow(svc, "review", run_date="2026-12-10", accounts=["paper"], notify=False)
    assert res_ok.status == "completed"
    assert any("已自动恢复重试" in w for w in res_ok.warnings)

    res_dup = run_daily_workflow(svc, "review", run_date="2026-12-10", accounts=["paper"], notify=False)
    assert res_dup.status == "skipped_already_run"
