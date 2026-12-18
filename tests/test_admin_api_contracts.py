from __future__ import annotations

import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from astock_quant.config import load_config
from astock_quant.data.symbol import normalize_code
from astock_quant.jobs.handlers import execute_job
from astock_quant.models import AssetType, AsyncJobRecord, WatchlistItem
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.app import create_app


@pytest.fixture()
def admin_client(tmp_path: Path):
    db_path = tmp_path / "quant.db"
    ops_db_path = tmp_path / "ops.db"
    cfg = load_config()
    db = QuantDB(db_path)

    # Seed three symbols in legacy watchlist and bootstrap v1 release
    items = [
        WatchlistItem(
            code=normalize_code("600519"),
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            limit_pct=0.10,
            use_market_regime=True,
        ),
        WatchlistItem(
            code=normalize_code("510300"),
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            limit_pct=0.10,
            use_market_regime=True,
        ),
        WatchlistItem(
            code=normalize_code("518880"),
            name="黄金ETF",
            asset_type=AssetType.ETF,
            limit_pct=0.10,
            use_market_regime=False,
        ),
    ]
    for it in items:
        db.upsert_watchlist(it)

    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()

    app = create_app(
        db_path=db_path,
        ops_db_path=ops_db_path,
        infra_config=cfg,
    )
    return TestClient(app), db, db_path, ops_db_path, cfg


def test_config_schema_and_draft_optimistic_lock(admin_client) -> None:
    client, _, _, _, _ = admin_client

    # 1. JSON Schema export
    resp = client.get("/api/admin/config/schema")
    assert resp.status_code == 200
    schema = resp.json()
    assert schema["schema_version"] == "v9"
    assert set(schema["sections"].keys()) == {"strategy", "risk_profile", "universe"}
    assert "ui_schema" in schema

    # 2. Fetch draft
    r_draft = client.get("/api/admin/draft")
    assert r_draft.status_code == 200
    draft = r_draft.json()
    assert draft["revision"] == 1
    assert draft["base_release_id"] == 1

    # 3. Update draft with correct expected_revision (change enter_rank_top_k to a different value)
    new_strategy = dict(draft["strategy_json"])
    orig_k = int(new_strategy.get("enter_rank_top_k", 12))
    new_k = orig_k + 3
    new_strategy["enter_rank_top_k"] = new_k
    r_upd = client.put(
        "/api/admin/draft",
        json={"expected_revision": 1, "strategy_json": new_strategy},
    )
    assert r_upd.status_code == 200
    updated = r_upd.json()
    assert updated["revision"] == 2
    assert updated["strategy_json"]["enter_rank_top_k"] == new_k

    # 4. Stale expected_revision must fail with 409 Conflict
    r_conflict = client.put(
        "/api/admin/draft",
        json={"expected_revision": 1, "strategy_json": new_strategy},
    )
    assert r_conflict.status_code == 409

    # 5. Diff reflects strategy change
    r_diff = client.get("/api/admin/draft/diff")
    assert r_diff.status_code == 200
    diff = r_diff.json()
    assert diff["total_changes"] >= 1
    assert any(it["path"] == "enter_rank_top_k" for it in diff["items"])

    # 6. Reset draft clears diff
    r_reset = client.post("/api/admin/draft/reset")
    assert r_reset.status_code == 200
    assert client.get("/api/admin/draft/diff").json()["total_changes"] == 0


def test_publish_rollback_and_audit_log(admin_client) -> None:
    client, _, _, _, _ = admin_client

    draft = client.get("/api/admin/draft").json()
    strat = dict(draft["strategy_json"])
    strat["enter_rank_top_k"] = 10
    draft2 = client.put(
        "/api/admin/draft",
        json={"expected_revision": draft["revision"], "strategy_json": strat},
    ).json()

    # Stale active release guard -> 409
    r_stale_act = client.post(
        "/api/admin/releases/publish",
        json={
            "note": "尝试发布",
            "expected_revision": draft2["revision"],
            "expected_active_release_id": 999,
        },
    )
    assert r_stale_act.status_code == 409

    # Valid publish -> v2
    r_pub = client.post(
        "/api/admin/releases/publish",
        json={
            "note": "调整入池排名前10",
            "expected_revision": draft2["revision"],
            "expected_active_release_id": 1,
        },
    )
    assert r_pub.status_code == 200
    rel2 = r_pub.json()
    assert rel2["release_id"] == 2
    assert rel2["version_tag"] == "v2"
    assert rel2["strategy_json"]["enter_rank_top_k"] == 10

    # Get specific release detail
    assert client.get("/api/admin/releases/2").status_code == 200
    assert client.get("/api/admin/releases/999").status_code == 404

    # Rollback with stale active release -> 409
    r_rb_stale = client.post(
        "/api/admin/releases/1/rollback",
        json={"note": "回滚测试", "expected_active_release_id": 1},
    )
    assert r_rb_stale.status_code == 409

    # Rollback to v1 -> 200
    r_rb = client.post(
        "/api/admin/releases/1/rollback",
        json={"note": "回退到 v1", "expected_active_release_id": 2},
    )
    assert r_rb.status_code == 200
    assert r_rb.json()["release_id"] == 1

    # Audit log contains both publish and rollback
    audit = client.get("/api/admin/releases/audit").json()
    actions = [a["action"] for a in audit]
    assert "publish" in actions
    assert "rollback" in actions


def test_draft_universe_mutations_never_touch_legacy_watchlist(admin_client) -> None:
    client, db, _, _, _ = admin_client

    code_wly = normalize_code("000858")
    code_300 = normalize_code("510300")
    code_gold = normalize_code("518880")
    legacy_before = {it.code for it in db.list_watchlist(enabled_only=False)}
    draft = client.get("/api/admin/draft").json()

    # Add 000858 to draft
    r_add = client.post(
        "/api/admin/draft/universe/add",
        json={"expected_revision": draft["revision"], "code": "000858", "name": "五粮液"},
    )
    assert r_add.status_code == 200
    draft = r_add.json()
    assert any(it["code"] == code_wly for it in draft["resolved_universe_json"])

    # Toggle regime
    r_tog = client.post(
        "/api/admin/draft/universe/toggle-regime",
        json={"expected_revision": draft["revision"], "code": code_wly, "use_market_regime": False},
    )
    assert r_tog.status_code == 200
    draft = r_tog.json()
    item_wly = next(it for it in draft["resolved_universe_json"] if it["code"] == code_wly)
    assert item_wly["use_market_regime"] is False

    # Decouple non-defensive ETFs (510300 removed, 518880 kept)
    r_dec = client.post(
        "/api/admin/draft/universe/decouple-etfs",
        json={"expected_revision": draft["revision"], "keep_defensive_only": True},
    )
    assert r_dec.status_code == 200
    dec_body = r_dec.json()
    assert dec_body["removed_count"] == 1
    assert dec_body["kept_defensive_count"] == 1
    draft = dec_body["draft"]
    codes = {it["code"] for it in draft["resolved_universe_json"]}
    assert code_300 not in codes
    assert code_gold in codes

    # Remove 000858
    r_rem = client.post(
        "/api/admin/draft/universe/remove",
        json={"expected_revision": draft["revision"], "code": code_wly},
    )
    assert r_rem.status_code == 200
    assert not any(it["code"] == code_wly for it in r_rem.json()["resolved_universe_json"])

    # Legacy watchlist must remain 100% untouched
    legacy_after = {it.code for it in db.list_watchlist(enabled_only=False)}
    assert legacy_after == legacy_before


def test_data_ops_and_corrupted_backup_rejection(admin_client, tmp_path: Path) -> None:
    client, _, db_path, ops_db_path, cfg = admin_client

    # Health & audit
    r_health = client.get("/api/admin/data/health")
    assert r_health.status_code == 200
    assert r_health.json()["quick_check_ok"] is True

    r_audit = client.get("/api/admin/data/audit")
    assert r_audit.status_code == 200
    assert "schema_version" in r_audit.json()

    # Create backup & list backups
    r_bk = client.post("/api/admin/data/backup")
    assert r_bk.status_code == 200
    bk_info = r_bk.json()
    assert Path(bk_info["path"]).exists()

    r_list = client.get("/api/admin/data/backups")
    assert r_list.status_code == 200
    assert any(b["filename"] == bk_info["filename"] for b in r_list.json())

    # Corrupted backup file must return 400 on both direct restore & async job submit
    corrupt_file = tmp_path / "corrupt.db"
    corrupt_file.write_bytes(b"not a valid sqlite database file!!!")

    r_corrupt_direct = client.post(
        "/api/admin/data/restore",
        json={"backup_path": str(corrupt_file)},
    )
    assert r_corrupt_direct.status_code == 400

    r_corrupt_job = client.post(
        "/api/admin/jobs",
        json={"job_type": "data_restore", "payload": {"backup_path": str(corrupt_file)}},
    )
    assert r_corrupt_job.status_code == 400

    # Empty SQLite DB (user_version=0) inside backups dir must also be rejected (400)
    import sqlite3

    empty_sqlite = Path(bk_info["path"]).parent / "empty_foreign.db"
    with sqlite3.connect(str(empty_sqlite)) as c:
        c.execute("CREATE TABLE foo (id INTEGER)")
    r_empty = client.post(
        "/api/admin/data/restore",
        json={"backup_path": str(empty_sqlite)},
    )
    assert r_empty.status_code == 400

    # Valid backup copied outside trusted backup dir must be rejected (400)
    outside_copy = tmp_path / "outside_valid.db"
    outside_copy.write_bytes(Path(bk_info["path"]).read_bytes())
    r_outside = client.post(
        "/api/admin/data/restore",
        json={"backup_path": str(outside_copy)},
    )
    assert r_outside.status_code == 400

    # Client cannot downgrade lock_class via POST /api/admin/jobs
    r_vac_job = client.post(
        "/api/admin/jobs",
        json={"job_type": "data_vacuum", "lock_class": "CPU_READONLY", "payload": {}},
    )
    assert r_vac_job.status_code == 200
    assert r_vac_job.json()["job"]["lock_class"] == "MAINTENANCE_EXCLUSIVE"

    # Valid backup restore succeeds and clears maintenance mode
    r_restore = client.post(
        "/api/admin/data/restore",
        json={"backup_path": bk_info["path"]},
    )
    assert r_restore.status_code == 200
    assert r_restore.json()["quick_check"] == "ok"
    assert client.get("/api/admin/health").json()["maintenance"]["in_maintenance"] is False

    # Verify new P2 async job handlers directly
    prune_job = AsyncJobRecord(job_id="j_prune", job_type="data_prune", payload={})
    prune_res = execute_job(prune_job, db_path=db_path, ops_db_path=ops_db_path, infra_config=cfg)
    assert "deleted_daily_signals" in prune_res

    vac_job = AsyncJobRecord(job_id="j_vac", job_type="data_vacuum", payload={})
    vac_res = execute_job(vac_job, db_path=db_path, ops_db_path=ops_db_path, infra_config=cfg)
    assert "size_after_bytes" in vac_res


def test_dual_ledger_admin_endpoints(admin_client) -> None:
    client, _, _, _, _ = admin_client

    # Initial summary
    r_sum = client.get("/api/admin/accounts/paper/summary")
    assert r_sum.status_code == 200
    body = r_sum.json()
    assert body["summary"]["account"] == "paper"
    assert "fees" in body
    assert "hard_stops" in body

    # Import position
    r_imp = client.post(
        "/api/admin/accounts/paper/import-pos",
        json={
            "code": "600519",
            "name": "贵州茅台",
            "shares": 100,
            "avg_cost": 1500.0,
            "entry_date": "2026-01-05",
            "set_cash": 100000.0,
        },
    )
    assert r_imp.status_code == 200
    assert r_imp.json()["total_shares"] == 100

    # Cashflow
    r_cf = client.post(
        "/api/admin/accounts/paper/cashflow",
        json={"flow_date": "2026-01-06", "amount": 20000.0, "note": "追加资金"},
    )
    assert r_cf.status_code == 200
    assert len(client.get("/api/admin/accounts/paper/cashflows").json()) >= 1

    # Record manual trade
    r_tr = client.post(
        "/api/admin/accounts/paper/trade",
        json={
            "trade_date": "2026-01-07",
            "code": "600519",
            "side": "SELL",
            "shares": 100,
            "price": 1550.0,
            "note": "测试卖出",
        },
    )
    assert r_tr.status_code == 200
    assert len(client.get("/api/admin/accounts/paper/trades").json()) >= 1

    # Adjust cash & update fees
    r_cash = client.post(
        "/api/admin/accounts/paper/adjust-cash",
        json={"new_cash": 250000.0, "new_initial_capital": 250000.0},
    )
    assert r_cash.status_code == 200
    assert r_cash.json()["cash"] == 250000.0

    r_fees = client.post(
        "/api/admin/accounts/paper/fees",
        json={
            "stock_commission_rate": 0.0002,
            "stock_min_commission": 5.0,
            "stock_stamp_duty_rate": 0.0005,
            "stock_transfer_fee_rate": 0.00001,
            "etf_commission_rate": 0.0001,
            "etf_min_commission": 5.0,
            "etf_exempt_min5": True,
        },
    )
    assert r_fees.status_code == 200
    assert r_fees.json()["stock_commission_rate"] == 0.0002
    assert r_fees.json()["etf_exempt_min5"] is True

    # Pending CA & NAV
    assert client.get("/api/admin/accounts/paper/pending-ca").status_code == 200
    assert client.get("/api/admin/accounts/paper/nav").status_code == 200

    # Reset account
    r_rst = client.post(
        "/api/admin/accounts/paper/reset",
        json={"initial_capital": 200000.0},
    )
    assert r_rst.status_code == 200
    assert r_rst.json()["cash"] == 200000.0
    assert r_rst.json()["positions"] == []


def test_supervisor_cold_maintenance_clock_jump_and_job_registry(admin_client, tmp_path: Path) -> None:
    from datetime import datetime, timedelta
    from astock_quant.jobs.queue import JobQueue
    from astock_quant.jobs.registry import JobType, get_default_lock_class, resolve_job_spec
    from astock_quant.jobs.worker import JobWorker
    from astock_quant.models import JobLockClass, JobStatus
    from astock_quant.service import QuantService
    from astock_quant.core.time_utils import CN_TZ
    from astock_quant.web_server.supervisor import ProcessSupervisor

    _, db, db_path, ops_db_path, cfg = admin_client
    svc = QuantService(config=cfg, db=db)
    queue = JobQueue(ops_db_path)

    # 1. Job registry resolves canonical types and legacy aliases consistently
    assert resolve_job_spec("backtest").canonical_type == JobType.RUN_BACKTEST
    assert resolve_job_spec("vacuum_db").canonical_type == JobType.DATA_VACUUM
    assert resolve_job_spec("restore_db").canonical_type == JobType.DATA_RESTORE
    assert get_default_lock_class("restore_db") == JobLockClass.MAINTENANCE_EXCLUSIVE
    assert get_default_lock_class("run_backtest") == JobLockClass.CPU_READONLY

    # 2. Managed worker must skip MAINTENANCE_EXCLUSIVE jobs
    bk_file = svc.backup_database(dest_path=tmp_path / "backups" / "sup_bk.db")
    j_bad, _ = queue.enqueue("data_restore", payload={"backup_path": str(tmp_path / "missing.db")})
    managed_worker = JobWorker(
        ops_db_path=ops_db_path,
        db_path=db_path,
        infra_config=cfg,
        managed_by_supervisor=True,
    )
    assert managed_worker.run_once() is None
    assert queue.get_job(j_bad.job_id).status == JobStatus.QUEUED

    # 3. Supervisor fails corrupted/missing backup restore WITHOUT entering 503 or restarting children
    sup = ProcessSupervisor(host="127.0.0.1", port=8000, db_path=db_path, ops_db_path=ops_db_path)

    class _DummyProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.returncode = None

        def poll(self):
            return None

    events: list[str] = []
    sup._api_proc = _DummyProc(1001)  # type: ignore[assignment]
    sup._worker_proc = _DummyProc(1002)  # type: ignore[assignment]
    sup._terminate_proc_group = lambda proc, timeout_sec=10.0: events.append(f"stop:{proc.pid}")  # type: ignore[method-assign]
    sup._spawn_api = lambda: (events.append("spawn:api"), _DummyProc(2001))[1]  # type: ignore[method-assign]
    sup._spawn_worker = lambda: (events.append("spawn:worker"), _DummyProc(2002))[1]  # type: ignore[method-assign]

    res_bad = sup.orchestrate_pending_maintenance(queue)
    assert res_bad is not None
    assert res_bad.status == JobStatus.FAILED
    assert events == []
    assert queue.get_maintenance_state()["in_maintenance"] is False

    # 4. Valid restore executes under 503 maintenance -> stop worker -> restore -> clear 503 -> restart API & Worker
    j_ok, _ = queue.enqueue("data_restore", payload={"backup_path": str(bk_file)})
    res_ok = sup.orchestrate_pending_maintenance(queue)
    assert res_ok is not None
    assert res_ok.status == JobStatus.SUCCEEDED
    assert res_ok.result_ref is not None
    assert res_ok.result_ref["quick_check"] == "ok"
    assert queue.get_maintenance_state()["in_maintenance"] is False
    assert events == ["stop:1002", "stop:1001", "spawn:api", "spawn:worker"]

    # 5. Clock-jump guard refreshes alive running heartbeat and cancels stale queued preclose job past 14:55
    pre_win = datetime(2026, 12, 9, 14, 40, 0, tzinfo=CN_TZ)
    post_win = datetime(2026, 12, 9, 15, 2, 0, tzinfo=CN_TZ)

    j_run, _ = queue.enqueue("sync_market", payload={}, now_dt=pre_win)
    queue.claim_next_job(worker_pid=os.getpid(), now_dt=pre_win)
    j_stale_pre, _ = queue.enqueue(
        "preclose_refresh",
        payload={"account": "paper"},
        dedupe_key="preclose:2026-12-09:clockjump",
        now_dt=pre_win,
    )

    sup._last_wall = sup._last_wall - 180.0
    jumped = sup._check_clock_jump(queue, now_dt=post_win)
    assert jumped is True

    refreshed_run = queue.get_job(j_run.job_id)
    assert refreshed_run is not None
    assert refreshed_run.heartbeat_at == post_win.isoformat()

    expired_pre = queue.get_job(j_stale_pre.job_id)
    assert expired_pre is not None
    assert expired_pre.status == JobStatus.CANCELLED
    assert expired_pre.stage == "expired_after_clock_jump"
