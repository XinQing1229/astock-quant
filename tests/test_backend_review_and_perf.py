from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

from astock_quant.config import AppConfig
from astock_quant.jobs.queue import JobQueue
from astock_quant.jobs.worker import JobWorker
from astock_quant.models import AssetType, DailyBar, JobLockClass, JobStatus, Position
from astock_quant.portfolio.risk_model import build_portfolio_risk_snapshot
from astock_quant.storage.db import QuantDB, clear_verified_schema_cache
from astock_quant.storage.maintenance import restore_database_from_backup
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.strategy.alpha_engine import (
    _FACTOR_MATRIX_CACHE,
    _FACTOR_MATRIX_CACHE_MAX,
    clear_factor_matrix_cache,
    get_cached_factor_matrix,
    set_cached_factor_matrix,
)
from astock_quant.strategy.ml_alpha import run_rolling_ml_alpha
from astock_quant.web_server.app import create_app
from astock_quant.web_server.routes_front import _COLD_START_LOCKS, _get_cold_start_lock


def _make_daily_bars(code: str, n_days: int = 30, start_price: float = 10.0) -> list[DailyBar]:
    dates = pd.bdate_range("2025-01-02", periods=n_days)
    bars: list[DailyBar] = []
    px = start_price
    for idx, dt in enumerate(dates):
        px = round(px * (1.0 + 0.005 * ((idx % 5) - 2)), 4)
        bars.append(
            DailyBar(
                code=code,
                trade_date=dt.strftime("%Y-%m-%d"),
                raw_open=px,
                raw_high=px * 1.01,
                raw_low=px * 0.99,
                raw_close=px,
                adj_open=px,
                adj_high=px * 1.01,
                adj_low=px * 0.99,
                adj_close=px,
                adj_factor=1.0,
                volume=100000.0 + idx * 100.0,
                amount=(100000.0 + idx * 100.0) * px,
                turnover_rate=1.2,
                is_suspended=False,
                source="test",
            )
        )
    return bars


def test_quantdb_pooled_read_conn_epoch_and_restore_cleanup(tmp_path: Path) -> None:
    db_path = tmp_path / "quant.db"
    db = QuantDB(db_path, pool_read_conns=True)
    db.set_meta("marker", "v1")

    # Backup v1 before mutating
    backup_path = tmp_path / "backup_v1.db"
    shutil.copy2(db_path, backup_path)

    # Pooled read connection should be reused on the same thread
    with db._read_conn() as c1:
        id1 = id(c1)
    with db._read_conn() as c2:
        id2 = id(c2)
    assert id1 == id2

    # Mutate DB, create dummy Parquet sidecar and populate factor matrix cache
    db.set_meta("marker", "v2")
    assert db.get_meta("marker") == "v2"
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    dummy_sidecar = cache_dir / f"{db_path.stem}_bars_rev_999.parquet"
    dummy_sidecar.write_bytes(b"stale-parquet")
    set_cached_factor_matrix("dummy", "k1", {"cached": True})
    assert ("dummy", "k1") in _FACTOR_MATRIX_CACHE

    # Restore v1 -> sidecar deleted, in-memory cache cleared, pooled read conn epoch bumped
    restore_database_from_backup(
        target_db_path=db_path,
        backup_path=backup_path,
        safety_backup_dir=tmp_path / "pre_restore",
    )
    assert not dummy_sidecar.exists()
    assert ("dummy", "k1") not in _FACTOR_MATRIX_CACHE

    with db._read_conn() as c3:
        id3 = id(c3)
    assert id3 != id1
    assert db.get_meta("marker") == "v1"

    # Explicit clear_verified_schema_cache + close() work cleanly
    clear_verified_schema_cache(db_path)
    db.close()


def test_get_tail_bars_batch_df_window_function_correctness(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "bars.db")
    db.upsert_bars(_make_daily_bars("600001.SH", n_days=25, start_price=10.0), source="test")
    db.upsert_bars(_make_daily_bars("600002.SH", n_days=4, start_price=20.0), source="test")
    db.upsert_bars(_make_daily_bars("600003.SH", n_days=12, start_price=30.0), source="test")

    res = db.get_tail_bars_batch_df(
        ["600001.SH", "600002.SH", "600003.SH", "999999.SH"],
        limit=5,
    )
    assert set(res.keys()) == {"600001.SH", "600002.SH", "600003.SH", "999999.SH"}
    assert res["999999.SH"].empty
    assert len(res["600001.SH"]) == 5
    assert len(res["600002.SH"]) == 4
    assert len(res["600003.SH"]) == 5

    # Exact match against single-symbol get_tail_bars_df and ascending trade_date order
    for code in ("600001.SH", "600002.SH", "600003.SH"):
        single = db.get_tail_bars_df(code, limit=5)
        batch_df = res[code]
        assert list(batch_df["trade_date"]) == list(single["trade_date"])
        assert list(batch_df["trade_date"]) == sorted(batch_df["trade_date"])
        assert np.allclose(batch_df["adj_close"].to_numpy(), single["adj_close"].to_numpy())

    assert db.get_tail_bars_batch_df([], limit=5) == {}


def test_factor_matrix_cache_thread_safety() -> None:
    clear_factor_matrix_cache(clear_disk=False)

    def _worker(tid: int) -> None:
        for i in range(40):
            ds_hash, cfg_sig = f"ns_{tid % 3}", f"key_{i % 12}"
            set_cached_factor_matrix(ds_hash, cfg_sig, {"tid": tid, "i": i})
            val = get_cached_factor_matrix(ds_hash, cfg_sig)
            if val is not None:
                assert "tid" in val

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker, t) for t in range(8)]
        for f in futs:
            f.result()

    assert len(_FACTOR_MATRIX_CACHE) <= _FACTOR_MATRIX_CACHE_MAX
    clear_factor_matrix_cache(clear_disk=False)


def test_worker_cpu_subprocess_nonzero_exit_fails_job_immediately(tmp_path: Path) -> None:
    ops_db = tmp_path / "ops.db"
    quant_db = tmp_path / "quant.db"
    QuantDB(quant_db)
    queue = JobQueue(ops_db)

    job, created = queue.enqueue(
        "backtest_run",
        payload={"profile": "balanced"},
        lock_class=JobLockClass.CPU_READONLY,
    )
    assert created
    claimed = queue.claim_next_job(worker_pid=12345)
    assert claimed is not None

    worker = JobWorker(
        ops_db_path=ops_db,
        db_path=quant_db,
    )

    real_popen = subprocess.Popen

    def _crashing_popen(*args, **kwargs):
        # Spawn a tiny python process that exits non-zero immediately without updating ops.db
        return real_popen(
            [sys.executable, "-c", "import sys; sys.exit(42)"],
            start_new_session=kwargs.get("start_new_session", True),
        )

    with patch("astock_quant.jobs.worker.subprocess.Popen", side_effect=_crashing_popen):
        worker._run_cpu_in_subprocess(claimed)

    updated = queue.get_job(claimed.job_id)
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    assert "42" in updated.error_message


def test_routes_front_malformed_preclose_report_409_and_bounded_cold_start_locks(tmp_path: Path) -> None:
    db_path = tmp_path / "quant.db"
    ops_db = tmp_path / "ops.db"
    db = QuantDB(db_path)
    cfg = AppConfig()
    repo = ReleaseRepository(db)
    rel = repo.bootstrap_initial_release()

    # Save a malformed preclose report JSON (valid JSON dict, invalid DecisionReport schema, no is_intraday_preview)
    from astock_quant.core.time_utils import now_cn

    today_str = now_cn().strftime("%Y-%m-%d")
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO daily_signals(account, trade_date, mode, profile_name, payload_json, created_at, release_id)
            VALUES (?, ?, 'preclose', 'balanced', ?, ?, ?)
            """,
            ("paper", today_str, json.dumps({"corrupted": True}), now_cn().isoformat(), rel.release_id),
        )

    app = create_app(db_path=db_path, ops_db_path=ops_db, infra_config=cfg)
    client = TestClient(app)

    # Confirming trades must be conservatively rejected with 409 when preclose report fails schema validation
    resp = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": today_str,
            "expected_active_release_id": rel.release_id,
            "submission_batch_uuid": "batch-malformed-guard-test",
            "entries": [
                {
                    "code": "600519.SH",
                    "side": "BUY",
                    "shares": 100,
                    "price": 1500.0,
                }
            ],
        },
    )
    assert resp.status_code == 409

    # _COLD_START_LOCKS key space is bounded to (db_path, account, mode) regardless of release_id
    _COLD_START_LOCKS.clear()
    l1 = _get_cold_start_lock(str(db_path), "paper", "review", release_id=1)
    l2 = _get_cold_start_lock(str(db_path), "paper", "review", release_id=999)
    l3 = _get_cold_start_lock(str(db_path), "live", "review", release_id=1)
    assert l1 is l2
    assert l1 is not l3
    assert len(_COLD_START_LOCKS) == 2

    db.close()
    app.state.db.close()


def test_risk_model_vectorized_beta_exact_parity() -> None:
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2025-01-02", periods=90)
    date_strs = [d.strftime("%Y-%m-%d") for d in dates]

    bench_ret = rng.normal(0.0005, 0.012, size=len(dates))
    bench_close = 3000.0 * np.cumprod(1.0 + bench_ret)
    bench_df = pd.DataFrame({"trade_date": date_strs, "adj_close": bench_close})

    bars_map: dict[str, pd.DataFrame] = {}
    weights = {"600001.SH": 0.4, "600002.SH": 0.35, "600003.SH": 0.25}
    true_betas = {"600001.SH": 1.35, "600002.SH": 0.75, "600003.SH": 1.10}
    total_equity = 100000.0
    positions: list[Position] = []
    for code, b_val in true_betas.items():
        eps = rng.normal(0.0, 0.006, size=len(dates))
        r_s = b_val * bench_ret + eps
        close_s = 20.0 * np.cumprod(1.0 + r_s)
        bars_map[code] = pd.DataFrame({"trade_date": date_strs, "adj_close": close_s})
        mv = total_equity * weights[code]
        last_px = float(close_s[-1])
        positions.append(
            Position(
                account="paper",
                code=code,
                name=code,
                asset_type=AssetType.STOCK,
                total_shares=int(round(mv / last_px)),
                available_shares=int(round(mv / last_px)),
                avg_cost=last_px,
                entry_date=date_strs[0],
                last_price=last_px,
                market_value=mv,
            )
        )

    snap = build_portfolio_risk_snapshot(
        positions=positions,
        total_equity=total_equity,
        as_of_date=date_strs[-1],
        bars_by_code=bars_map,
        benchmark_df=bench_df,
        lookback=60,
    )

    # Compute expected portfolio Beta via manual OLS on the same 60-day causal window
    bench_s = bench_df.set_index("trade_date")["adj_close"].pct_change().dropna().tail(60)
    expected_beta = 0.0
    for code, w in weights.items():
        s_ret = bars_map[code].set_index("trade_date")["adj_close"].pct_change().dropna()
        joined = pd.concat([s_ret.rename("s"), bench_s.rename("b")], axis=1, join="inner").tail(60)
        b_var = float(joined["b"].var(ddof=1))
        cov = float(joined["s"].cov(joined["b"], ddof=1))
        beta_i = cov / b_var
        expected_beta += w * beta_i

    assert abs(snap.stress_bench_drop_5pct_pnl_pct - (-0.05 * expected_beta)) < 1e-5


def test_ml_alpha_dual_horizon_concurrent_determinism() -> None:
    rng = np.random.default_rng(7)
    n_dates = 110
    n_syms = 12
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-02", periods=n_dates)]
    syms = [f"6000{i:02d}.SH" for i in range(n_syms)]

    f1 = rng.normal(0.0, 1.0, size=(n_dates, n_syms))
    f2 = rng.normal(0.0, 1.0, size=(n_dates, n_syms))
    f3 = rng.normal(0.0, 1.0, size=(n_dates, n_syms))
    f1[5, 2] = np.nan
    f2[20, 4] = np.inf
    feature_panels = {
        "f1": pd.DataFrame(f1, index=dates, columns=syms),
        "f2": pd.DataFrame(f2, index=dates, columns=syms),
        "f3": pd.DataFrame(f3, index=dates, columns=syms),
    }
    daily_ret = rng.normal(0.0005, 0.015, size=(n_dates, n_syms))
    close_df = pd.DataFrame(20.0 * np.cumprod(1.0 + daily_ret, axis=0), index=dates, columns=syms)
    valid_mask = pd.DataFrame(True, index=dates, columns=syms)

    kwargs = dict(
        feature_panels=feature_panels,
        close_df=close_df,
        valid_mask=valid_mask,
        horizon_days=5,
        secondary_horizon_days=10,
        retrain_interval_days=15,
        train_window_days=60,
        lgbm_weight=0.0,
        min_train_rows=100,
        n_jobs=2,
    )
    out_a = run_rolling_ml_alpha(**kwargs)
    out_b = run_rolling_ml_alpha(**kwargs)

    assert out_a.pred_z.shape == (n_dates, n_syms)
    assert np.allclose(
        out_a.pred_z.to_numpy(dtype=float),
        out_b.pred_z.to_numpy(dtype=float),
        equal_nan=True,
    )
    assert out_a.pred_z.iloc[-1].notna().any()
    assert out_a.retrain_dates == out_b.retrain_dates
    assert len(out_a.retrain_dates) >= 1
    assert "dual_h=5+10" in out_a.backend


def test_job_registry_matches_handlers_and_runs_bias_audit(tmp_path: Path) -> None:
    from astock_quant.jobs.handlers import JOB_HANDLERS, execute_job
    from astock_quant.jobs.registry import JOB_SPECS, JobType
    from astock_quant.models import AsyncJobRecord, WatchlistItem

    assert set(JobType) == set(JOB_HANDLERS.keys())
    assert {spec.canonical_type for spec in JOB_SPECS} == set(JOB_HANDLERS.keys())

    db_path = tmp_path / "bias.db"
    ops_db_path = tmp_path / "ops.db"
    db = QuantDB(db_path)
    try:
        db.upsert_watchlist(
            WatchlistItem(code="600519.SH", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
        )
        db.upsert_bars(_make_daily_bars("600519.SH", n_days=80, start_price=100.0), source="test")
        ReleaseRepository(db).bootstrap_initial_release()
    finally:
        db.close()

    job = AsyncJobRecord(
        job_id="j_bias_1",
        job_type="bias_audit",
        payload={"warmup_windows": [20, 40], "max_symbols": None, "atol": None, "rtol_warn": None},
    )
    res = execute_job(job, db_path=db_path, ops_db_path=ops_db_path, infra_config=AppConfig())
    assert res["kind"] == "bias_audit"
    assert res["lookahead"]["passed"] is True
    assert res["warmup_symbol"] == "600519.SH"


def test_maintenance_lock_does_not_unlink_held_inode(tmp_path: Path) -> None:
    from astock_quant.storage.maintenance import acquire_maintenance_lock

    db_path = tmp_path / "lock_test.db"
    lock_path = db_path.parent / ".maintenance.lock"
    # Spawn a subprocess that acquires LOCK_EX and writes an already-expired TTL payload
    holder_code = (
        "import fcntl, json, os, sys, time; "
        f"fh = open({str(lock_path)!r}, 'a+'); "
        "fcntl.flock(fh.fileno(), fcntl.LOCK_EX); "
        "fh.seek(0); fh.truncate(); "
        "fh.write(json.dumps({'pid': os.getpid(), 'acquired_at': time.time() - 9999, 'ttl_sec': 30})); "
        "fh.flush(); "
        "print('LOCKED', flush=True); "
        "time.sleep(5)"
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", holder_code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        line = holder.stdout.readline().strip()
        assert line == "LOCKED"
        orig_ino = lock_path.stat().st_ino
        try:
            with acquire_maintenance_lock(db_path, exclusive=True, ttl_sec=30, timeout_sec=0.35):
                raise AssertionError("Should not acquire exclusive lock while holder is alive")
        except TimeoutError as exc:
            assert str(holder.pid) in str(exc)
        # Lock file inode must remain intact (never unlinked while held)
        assert lock_path.stat().st_ino == orig_ino
    finally:
        holder.terminate()
        holder.wait(timeout=3.0)


def test_backup_and_restore_enforce_trusted_directory_boundary(tmp_path: Path) -> None:
    import pytest
    from astock_quant.jobs.handlers import execute_job
    from astock_quant.models import AsyncJobRecord
    from astock_quant.web_server.supervisor import ProcessSupervisor

    db_path = tmp_path / "quant.db"
    ops_db_path = tmp_path / "ops.db"
    cfg = AppConfig()
    db = QuantDB(db_path)
    ReleaseRepository(db).bootstrap_initial_release()
    outside_backup = tmp_path / "outside_backup.db"
    db.backup_to(outside_backup)
    db.close()

    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    app = create_app(db_path=db_path, ops_db_path=ops_db_path, infra_config=cfg)
    with TestClient(app) as client:
        # 1. HTTP POST /api/admin/jobs rejects data_backup outside trusted backup dir or pointing to dir itself
        r_bad_bk = client.post(
            "/api/admin/jobs",
            json={"job_type": "data_backup", "payload": {"dest_path": str(tmp_path / "evil.db")}},
        )
        assert r_bad_bk.status_code == 400
        r_dir_bk = client.post(
            "/api/admin/jobs",
            json={"job_type": "data_backup", "payload": {"dest_path": str(backup_dir)}},
        )
        assert r_dir_bk.status_code == 400

    # 2. execute_job rejects data_backup (outside or directory itself) and data_restore outside trusted backup dir
    with pytest.raises(ValueError, match="安全限制"):
        execute_job(
            AsyncJobRecord(
                job_id="j_bk_bad",
                job_type="data_backup",
                payload={"dest_path": str(tmp_path / "evil.db")},
            ),
            db_path=db_path,
            ops_db_path=ops_db_path,
            infra_config=cfg,
        )

    with pytest.raises(ValueError, match="安全限制"):
        execute_job(
            AsyncJobRecord(
                job_id="j_bk_dir",
                job_type="data_backup",
                payload={"dest_path": str(backup_dir)},
            ),
            db_path=db_path,
            ops_db_path=ops_db_path,
            infra_config=cfg,
        )

    with pytest.raises(ValueError, match="安全限制"):
        execute_job(
            AsyncJobRecord(
                job_id="j_rs_bad",
                job_type="data_restore",
                payload={"backup_path": str(outside_backup)},
            ),
            db_path=db_path,
            ops_db_path=ops_db_path,
            infra_config=cfg,
        )

    # 3. ProcessSupervisor also blocks data_restore outside trusted backup dir
    q = JobQueue(ops_db_path)
    j_sup, _ = q.enqueue("data_restore", payload={"backup_path": str(outside_backup)})
    sup = ProcessSupervisor(db_path=db_path, ops_db_path=ops_db_path)
    sup_res = sup.orchestrate_pending_maintenance(q)
    assert sup_res is not None and sup_res.job_id == j_sup.job_id
    assert sup_res.status == JobStatus.FAILED
    assert "安全限制" in sup_res.error_message


def test_job_queue_pooled_read_conn_refreshes_on_inode_replace(tmp_path: Path) -> None:
    ops_db = tmp_path / "ops.db"
    q = JobQueue(ops_db, pool_read_conns=True)
    try:
        q.set_maintenance_mode(True, reason="before_replace")
        assert q.get_maintenance_state()["in_maintenance"] is True
        assert len(q._pooled_conns) == 1

        # Simulate external replacement of ops.db with a fresh file (new inode)
        replacement = tmp_path / "ops_fresh.db"
        q_fresh = JobQueue(replacement)
        q_fresh.set_maintenance_mode(False, reason="after_replace")
        replacement.replace(ops_db)

        state = q.get_maintenance_state()
        assert state["in_maintenance"] is False
        assert state["reason"] == "after_replace"
    finally:
        q.close()
        assert len(q._pooled_conns) == 0


def test_worker_cpu_subprocess_sigkill_escalation_and_timeout(tmp_path: Path) -> None:
    ops_db = tmp_path / "ops.db"
    quant_db = tmp_path / "quant.db"
    QuantDB(quant_db).close()
    q = JobQueue(ops_db)

    job, _ = q.enqueue(
        "run_backtest",
        lock_class=JobLockClass.CPU_READONLY,
        payload={},
        dedupe_key="cpu_timeout_sigkill",
    )
    claimed = q.claim_next_job(worker_pid=12345)
    assert claimed is not None

    worker = JobWorker(
        ops_db_path=ops_db,
        db_path=quant_db,
        cpu_job_timeout_sec=0.4,
    )
    # Child ignores SIGTERM so SIGKILL escalation is required to terminate it
    stubborn_code = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)"
    )
    real_popen = subprocess.Popen

    def _stubborn_popen(*args, **kwargs):
        return real_popen(
            [sys.executable, "-c", stubborn_code],
            start_new_session=kwargs.get("start_new_session", True),
        )

    with patch("astock_quant.jobs.worker.subprocess.Popen", side_effect=_stubborn_popen):
        worker._run_cpu_in_subprocess(claimed)

    updated = q.get_job(claimed.job_id)
    assert updated is not None
    assert updated.status == JobStatus.FAILED
    assert "超时" in updated.error_message


def test_open_db_closes_replaced_instance_and_pools_reads(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from astock_quant.web_server.common import open_db

    db1_path = tmp_path / "db1.db"
    db2_path = tmp_path / "db2.db"
    old_db = QuantDB(db1_path, pool_read_conns=True)
    with old_db._read_conn():
        pass
    assert len(old_db._pooled_conns) == 1

    fake_req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                db_path=db2_path,
                db=old_db,
                infra_config=AppConfig(),
            )
        )
    )
    new_db = open_db(fake_req)  # type: ignore[arg-type]
    try:
        assert new_db is not old_db
        assert new_db._pool_read_conns is True
        assert len(old_db._pooled_conns) == 0
    finally:
        new_db.close()


def test_pooled_read_conns_closed_across_threads(tmp_path: Path) -> None:
    import sqlite3
    import threading
    import pytest

    quant_db = QuantDB(tmp_path / "quant.db", pool_read_conns=True)
    job_queue = JobQueue(tmp_path / "ops.db", pool_read_conns=True)
    captured: list[sqlite3.Connection] = []

    def _worker() -> None:
        with quant_db._read_conn() as c1:
            c1.execute("SELECT 1").fetchone()
            captured.append(c1)
        with job_queue._read_conn() as c2:
            c2.execute("SELECT 1").fetchone()
            captured.append(c2)

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    assert len(captured) == 2

    quant_db.close()
    job_queue.close()
    assert len(quant_db._pooled_conns) == 0
    assert len(job_queue._pooled_conns) == 0

    for conn in captured:
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            conn.execute("SELECT 1")

    # Subsequent reads on another thread after close() must reopen fresh connections via _pool_epoch
    reopened_ok: list[int] = []

    def _reuse_worker() -> None:
        with quant_db._read_conn() as c1:
            reopened_ok.append(int(c1.execute("SELECT 1").fetchone()[0]))
        with job_queue._read_conn() as c2:
            reopened_ok.append(int(c2.execute("SELECT 1").fetchone()[0]))

    t2 = threading.Thread(target=_reuse_worker)
    t2.start()
    t2.join()
    assert reopened_ok == [1, 1]
    quant_db.close()
    job_queue.close()


def test_job_queue_statuses_filter_finds_active_beyond_20_completed(tmp_path: Path) -> None:
    from astock_quant.jobs.queue import JobQueue
    from astock_quant.models import JobStatus

    q = JobQueue(tmp_path / "ops.db", pool_read_conns=True)
    try:
        active_job, _ = q.enqueue(
            "preclose_refresh",
            payload={"account": "paper", "mode": "preclose"},
            dedupe_key="active-1",
            cooldown_sec=0.0,
        )
        claimed = q.claim_next_job(worker_pid=1001)
        assert claimed is not None and claimed.job_id == active_job.job_id

        for i in range(25):
            j, _ = q.enqueue(
                "preclose_refresh",
                payload={"account": "paper", "mode": "preclose"},
                dedupe_key=f"done-{i}",
                cooldown_sec=0.0,
            )
            q.cancel_job(j.job_id)

        # Without status filter, top 20 would miss active_job; with statuses filter it is found
        active_list = q.list_jobs(
            job_type="preclose_refresh",
            statuses=(JobStatus.QUEUED, JobStatus.RUNNING),
            limit=50,
        )
        assert [j.job_id for j in active_list] == [active_job.job_id]
        assert q.list_jobs(job_type="preclose_refresh", statuses=[], limit=50) == []
    finally:
        q.close()


def test_open_queue_caches_instance_on_app_state(tmp_path: Path) -> None:
    from types import SimpleNamespace
    from astock_quant.config import load_infra_config
    from astock_quant.web_server.common import open_queue

    req = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(
                ops_db_path=tmp_path / "ops.db",
                infra_config=load_infra_config(),
            )
        )
    )
    q1 = open_queue(req)  # type: ignore[arg-type]
    q2 = open_queue(req)  # type: ignore[arg-type]
    assert q1 is q2
    assert req.app.state.job_queue is q1
    q1.close()

