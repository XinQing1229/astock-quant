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
