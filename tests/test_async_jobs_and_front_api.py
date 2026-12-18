from __future__ import annotations

import json
import uuid
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from astock_quant.config import load_infra_config
from astock_quant.jobs.queue import JobQueue, is_in_trading_yield_window
from astock_quant.jobs.worker import JobWorker
from astock_quant.models import (
    AssetType,
    DailyBar,
    DecisionReport,
    JobLockClass,
    JobStatus,
    OrderSide,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.core.time_utils import CN_TZ, today_cn_str
from astock_quant.web_server.app import create_app
from astock_quant.web_server.supervisor import ProcessSupervisor, SupervisorLockError


def _make_bars(code: str, n: int = 140, base_price: float = 12.0, seed: int = 42) -> list[DailyBar]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range(end="2026-12-08", periods=n)
    rets = rng.normal(0.0012, 0.014, size=n)
    closes = base_price * np.cumprod(1.0 + rets)
    bars: list[DailyBar] = []
    for dt, c in zip(dates, closes):
        o = float(c * 0.995)
        h = float(c * 1.015)
        lo = float(c * 0.985)
        cl = float(c)
        bars.append(
            DailyBar(
                code=code,
                trade_date=dt.strftime("%Y-%m-%d"),
                raw_open=round(o, 3),
                raw_high=round(h, 3),
                raw_low=round(lo, 3),
                raw_close=round(cl, 3),
                adj_open=round(o, 3),
                adj_high=round(h, 3),
                adj_low=round(lo, 3),
                adj_close=round(cl, 3),
                adj_factor=1.0,
                volume=50000.0,
                amount=round(cl * 5000000.0, 2),
                turnover_rate=1.8,
                is_suspended=False,
                source="test",
            )
        )
    return bars


@pytest.fixture()
def front_env(tmp_path: Path):
    db_path = tmp_path / "quant.db"
    ops_db_path = tmp_path / "ops.db"
    infra = load_infra_config()
    db = QuantDB(db_path)

    # Seed benchmark + 3 stocks
    bench_code = "SH000300"
    db.upsert_bars(_make_bars(bench_code, n=150, base_price=3800.0, seed=1))
    symbols = [
        ("SH600519", "贵州茅台", 1500.0, 2),
        ("SZ000858", "五粮液", 140.0, 3),
        ("SH601318", "中国平安", 48.0, 4),
    ]
    for code, name, px, sd in symbols:
        db.upsert_watchlist(
            WatchlistItem(
                code=code,
                name=name,
                asset_type=AssetType.STOCK,
                limit_pct=0.10,
                use_market_regime=True,
                enabled=True,
            )
        )
        db.upsert_bars(_make_bars(code, n=150, base_price=px, seed=sd))

    # Populate trading calendar from benchmark bars
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-12-08", periods=150)]
    db.upsert_trading_calendar(dates)

    repo = ReleaseRepository(db)
    rel = repo.bootstrap_initial_release()
    assert rel.release_id == 1

    app = create_app(
        db_path=db_path,
        ops_db_path=ops_db_path,
        infra_config=infra,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)
    return {
        "db_path": db_path,
        "ops_db_path": ops_db_path,
        "infra": infra,
        "db": db,
        "repo": repo,
        "app": app,
        "client": client,
    }


def test_ops_queue_reclaims_dead_pid_and_prioritizes_preclose(tmp_path: Path) -> None:
    ops_db = tmp_path / "ops.db"
    queue = JobQueue(ops_db)

    # 1. Enqueue sync_market first, then preclose_refresh -> preclose_refresh should be claimed first
    j_sync, created1 = queue.enqueue("sync_market", payload={"force_full": False})
    j_pre, created2 = queue.enqueue(
        "preclose_refresh",
        payload={"account": "paper"},
        dedupe_key="preclose:2026-12-08:1",
    )
    assert created1 and created2

    claimed = queue.claim_next_job(worker_pid=99999999)
    assert claimed is not None
    assert claimed.job_id == j_pre.job_id
    assert claimed.job_type == "preclose_refresh"

    # 2. Dead worker_pid is immediately reclaimed as worker_interrupted
    reclaimed = queue.reclaim_stale_jobs(timeout_sec=3600.0)
    assert j_pre.job_id in reclaimed
    after = queue.get_job(j_pre.job_id)
    assert after is not None
    assert after.status == JobStatus.FAILED
    assert after.error_message == "worker_interrupted"

    # 3. Sync job can now be claimed
    claimed2 = queue.claim_next_job(worker_pid=123456)
    assert claimed2 is not None
    assert claimed2.job_id == j_sync.job_id


def test_trading_window_yields_sync_but_allows_preclose_refresh(front_env) -> None:
    db_path = front_env["db_path"]
    ops_db_path = front_env["ops_db_path"]
    infra = front_env["infra"]
    queue = JobQueue(ops_db_path)

    # Tuesday 14:32 CN (inside 14:25-15:05 write protection window)
    win_dt = datetime(2026, 12, 8, 14, 32, 0, tzinfo=CN_TZ)
    assert is_in_trading_yield_window(win_dt)

    worker = JobWorker(
        ops_db_path=ops_db_path,
        db_path=db_path,
        infra_config=infra,
        now_fn=lambda: win_dt,
    )

    # Heavy DATA_WRITE sync_market yields until 15:05
    j_sync, _ = queue.enqueue("sync_market", payload={}, now_dt=win_dt)
    res_sync = worker.run_once()
    assert res_sync is not None
    assert res_sync.job_id == j_sync.job_id
    assert res_sync.status == JobStatus.QUEUED
    assert res_sync.stage == "yielded_for_trading_window"
    assert res_sync.not_before is not None and "15:05:00" in res_sync.not_before

    # preclose_refresh is EXEMPT from yielding during 14:25-15:05
    j_pre, _ = queue.enqueue(
        "preclose_refresh",
        payload={"account": "paper", "auto_sync_stale": False, "force_data_gate": True},
        dedupe_key="preclose:2026-12-08:1",
        now_dt=win_dt,
    )
    res_pre = worker.run_once()
    assert res_pre is not None
    assert res_pre.job_id == j_pre.job_id
    assert res_pre.status == JobStatus.SUCCEEDED
    assert res_pre.progress_pct == 100
    assert res_pre.result_ref is not None
    assert res_pre.result_ref["mode"] == "preclose"


def test_front_decision_dto_symbol_detail_and_refresh_single_flight(front_env) -> None:
    client: TestClient = front_env["client"]
    repo: ReleaseRepository = front_env["repo"]

    # 1. GET /api/front/decision returns slim DTO < 100 KB
    resp = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert resp.status_code == 200, resp.text
    assert len(resp.content) < 100_000
    dto = resp.json()
    assert dto["account"] == "paper"
    assert dto["mode"] == "review"
    assert dto["release_id"] == 1
    assert dto["version_tag"] == "v1"
    assert dto["has_newer_release"] is False
    assert len(dto["top_candidates"]) <= 15

    # 2. GET /api/front/decision/symbol/{code}
    sym_resp = client.get(
        "/api/front/decision/symbol/SH600519",
        params={"account": "paper", "mode": "review"},
    )
    assert sym_resp.status_code == 200, sym_resp.text
    sym = sym_resp.json()
    assert sym["code"] == "SH600519"
    assert "component_scores" in sym
    assert "reasons" in sym

    # 3. POST /api/front/decision/refresh single-flight dedupe bound to mode + account + active_release_id
    # Initially no active refresh job
    r_idle = client.get(
        "/api/front/decision/refresh/active",
        params={"account": "paper", "mode": "preclose"},
    )
    assert r_idle.status_code == 200
    assert r_idle.json() is None

    r1 = client.post("/api/front/decision/refresh", json={"account": "paper", "mode": "preclose"})
    assert r1.status_code == 200, r1.text
    d1 = r1.json()
    assert d1["reused"] is False
    assert d1["release_id"] == 1
    assert d1["dedupe_key"] == f"preclose:paper:{today_cn_str()}:1"

    # Create a second paper account to verify account-level refresh isolation
    r_mk = client.post(
        "/api/admin/accounts",
        json={"account": "paper_alt", "label": "模拟盘2", "initial_capital": 100000.0},
    )
    assert r_mk.status_code == 200, r_mk.text

    # Active refresh endpoint restores the in-flight job for paper, while paper_alt remains idle
    r_act_paper = client.get(
        "/api/front/decision/refresh/active",
        params={"account": "paper", "mode": "preclose"},
    )
    assert r_act_paper.status_code == 200
    assert r_act_paper.json() is not None
    assert r_act_paper.json()["job_id"] == d1["job_id"]

    r_act_alt_idle = client.get(
        "/api/front/decision/refresh/active",
        params={"account": "paper_alt", "mode": "preclose"},
    )
    assert r_act_alt_idle.status_code == 200
    assert r_act_alt_idle.json() is None

    r2 = client.post("/api/front/decision/refresh", json={"account": "paper", "mode": "preclose"})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["reused"] is True
    assert d2["job_id"] == d1["job_id"]

    # Switching account (paper_alt vs paper) must NOT reuse the other account's refresh job
    r_alt = client.post("/api/front/decision/refresh", json={"account": "paper_alt", "mode": "preclose"})
    assert r_alt.status_code == 200
    d_alt = r_alt.json()
    assert d_alt["reused"] is False
    assert d_alt["job_id"] != d1["job_id"]
    assert d_alt["dedupe_key"] == f"preclose:paper_alt:{today_cn_str()}:1"

    # Poll job endpoint
    jr = client.get(f"/api/front/jobs/{d1['job_id']}")
    assert jr.status_code == 200
    assert jr.json()["job_id"] == d1["job_id"]

    # Publish v2 -> refresh dedupe key switches to release 2 (unfreezes single-flight/cooldown)
    draft = repo.get_draft()
    v2 = repo.publish_draft("release v2", expected_revision=draft.revision, expected_active_release_id=1)
    assert v2.release_id == 2

    r3 = client.post("/api/front/decision/refresh", json={"account": "paper", "mode": "preclose"})
    assert r3.status_code == 200
    d3 = r3.json()
    assert d3["reused"] is False
    assert d3["release_id"] == 2
    assert d3["job_id"] != d1["job_id"]

    # Previous cached v1 decision now flags has_newer_release=True
    stale_resp = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert stale_resp.status_code == 200
    assert stale_resp.json()["has_newer_release"] is True


def test_front_trades_confirm_idempotency_partial_fill_guards_and_skip(front_env) -> None:
    client: TestClient = front_env["client"]
    db: QuantDB = front_env["db"]
    infra = front_env["infra"]

    svc = QuantService.for_release(db, infra)
    trade_date = "2026-12-08"

    # Seed a non-preview preclose order confirmation for SH601318 BUY 300 shares
    from astock_quant.models import OrderConfirmationRecord

    db.upsert_order_confirmation(
        OrderConfirmationRecord(
            account="paper",
            trade_date=trade_date,
            release_id=1,
            code="SH601318",
            side=OrderSide.BUY,
            suggested_shares=300,
            confirmed_shares=0,
            remaining_shares=300,
            status="pending",
        )
    )

    # 1. Non-100 lot BUY -> 409 Conflict
    bad_lot = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 1,
            "submission_batch_uuid": str(uuid.uuid4()),
            "entries": [{"code": "SH601318", "side": "BUY", "shares": 150, "price": 48.0}],
        },
    )
    assert bad_lot.status_code == 409
    assert bad_lot.headers.get("X-Error-Code") is None

    # 2. Overfill (> 300 suggested) -> 409 Conflict
    overfill = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 1,
            "submission_batch_uuid": str(uuid.uuid4()),
            "entries": [{"code": "SH601318", "side": "BUY", "shares": 400, "price": 48.0}],
        },
    )
    assert overfill.status_code == 409
    assert overfill.headers.get("X-Error-Code") is None

    # 3. Version mismatch -> 409 Conflict with RELEASE_CONFLICT header
    wrong_ver = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 999,
            "submission_batch_uuid": str(uuid.uuid4()),
            "entries": [{"code": "SH601318", "side": "BUY", "shares": 100, "price": 48.0}],
        },
    )
    assert wrong_ver.status_code == 409
    assert wrong_ver.headers.get("X-Error-Code") == "RELEASE_CONFLICT"

    # 4. Partial fill 100 shares with batch UUID -> succeeds; replay with SAME UUID is idempotent
    batch_1 = str(uuid.uuid4())
    payload_1 = {
        "account": "paper",
        "trade_date": trade_date,
        "expected_active_release_id": 1,
        "submission_batch_uuid": batch_1,
        "entries": [{"code": "SH601318", "side": "BUY", "shares": 100, "price": 48.0}],
    }
    ok1 = client.post("/api/front/trades/confirm", json=payload_1)
    assert ok1.status_code == 200, ok1.text
    res1 = ok1.json()
    assert len(res1["trades"]) == 1
    assert res1["idempotent_reused_count"] == 0
    assert res1["confirmations"][0]["status"] == "partial"
    assert res1["confirmations"][0]["remaining_shares"] == 200
    cash_after_1 = svc.get_account_summary("paper").cash

    # Replay exact same batch_1 (double-click protection)
    replay1 = client.post("/api/front/trades/confirm", json=payload_1)
    assert replay1.status_code == 200
    assert replay1.json()["idempotent_reused_count"] == 1
    assert abs(svc.get_account_summary("paper").cash - cash_after_1) <= 1e-6

    # 5. Second partial fill with NEW batch UUID completes remaining 200 shares
    batch_2 = str(uuid.uuid4())
    ok2 = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 1,
            "submission_batch_uuid": batch_2,
            "entries": [{"code": "SH601318", "side": "BUY", "shares": 200, "price": 48.2}],
        },
    )
    assert ok2.status_code == 200, ok2.text
    assert ok2.json()["confirmations"][0]["status"] == "filled"
    assert ok2.json()["confirmations"][0]["remaining_shares"] == 0

    # 6. Intraday preview lock -> 409 Conflict
    rep = svc.generate_decision(
        account="paper", mode="review", save_report=False, update_nav=False
    )
    preview_rep = rep.model_copy(
        update={"mode": "preclose", "as_of_date": "2026-12-09", "is_intraday_preview": True}
    )
    db.save_signal_report(
        "paper",
        "2026-12-09",
        "preclose",
        preview_rep.model_dump(),
        profile_name=rep.profile_name,
        release_id=1,
    )
    prev_resp = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": "2026-12-09",
            "expected_active_release_id": 1,
            "submission_batch_uuid": str(uuid.uuid4()),
            "entries": [{"code": "SZ000858", "side": "BUY", "shares": 100, "price": 140.0}],
        },
    )
    assert prev_resp.status_code == 409
    assert "预览态" in prev_resp.json()["detail"]

    # 7. Skip order idempotency
    skip_resp = client.post(
        "/api/front/orders/skip",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 1,
            "idempotency_key": "skip-1",
            "code": "SZ000858",
            "side": "BUY",
            "reason": "盘口价差过大跳过",
        },
    )
    assert skip_resp.status_code == 200
    assert skip_resp.json()["status"] == "skipped"


def test_sse_stream_maintenance_503_and_supervisor_guards(front_env, tmp_path: Path) -> None:
    client: TestClient = front_env["client"]
    ops_db_path: Path = front_env["ops_db_path"]
    queue = JobQueue(ops_db_path)

    # 1. SSE streams terminal job cleanly
    job, _ = queue.enqueue("preclose_refresh", payload={"account": "paper"})
    queue.claim_next_job(worker_pid=123)
    queue.complete_job(job.job_id, result_ref={"ok": True})

    with client.stream("GET", f"/api/front/jobs/{job.job_id}/events") as sse_resp:
        assert sse_resp.status_code == 200
        body = "".join(sse_resp.iter_text())
        assert "succeeded" in body
        assert job.job_id in body

    # 2. Maintenance mode returns 503 on /api/front/* while /api/admin/health still works
    queue.set_maintenance_mode(True, reason="restore_db")
    try:
        r_maint = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
        assert r_maint.status_code == 503
        r_health = client.get("/api/admin/health")
        assert r_health.status_code == 200
        assert r_health.json()["maintenance"]["in_maintenance"] is True
    finally:
        queue.set_maintenance_mode(False, reason="")

    # 3. Supervisor rejects non-local host and enforces singleton lock
    with pytest.raises(ValueError):
        ProcessSupervisor(host="0.0.0.0", port=8000, db_path=tmp_path / "s.db")

    sup1 = ProcessSupervisor(host="127.0.0.1", port=8000, db_path=tmp_path / "s.db")
    sup2 = ProcessSupervisor(host="127.0.0.1", port=8001, db_path=tmp_path / "s.db")
    sup1.acquire_singleton_lock()
    try:
        with pytest.raises(SupervisorLockError):
            sup2.acquire_singleton_lock()
    finally:
        sup1.release_singleton_lock()


def test_sse_last_event_id_dedup_and_strict_release_guard(front_env) -> None:
    client: TestClient = front_env["client"]
    ops_db_path: Path = front_env["ops_db_path"]
    db: QuantDB = front_env["db"]
    repo: ReleaseRepository = front_env["repo"]
    queue = JobQueue(ops_db_path)

    # 1. SSE emits deterministic event id and skips duplicate emission on Last-Event-ID reconnect
    job, _ = queue.enqueue("preclose_refresh", payload={"account": "paper"})
    queue.claim_next_job(worker_pid=456)
    queue.complete_job(job.job_id, result_ref={"ok": True})

    with client.stream("GET", f"/api/front/jobs/{job.job_id}/events") as sse_resp:
        assert sse_resp.status_code == 200
        first_body = "".join(sse_resp.iter_text())
    event_id = ""
    for line in first_body.splitlines():
        if line.startswith("id:"):
            event_id = line.split(":", 1)[1].strip()
            break
    assert event_id

    with client.stream(
        "GET",
        f"/api/front/jobs/{job.job_id}/events",
        headers={"Last-Event-ID": event_id},
    ) as reconnect_resp:
        assert reconnect_resp.status_code == 200
        reconnect_body = "".join(reconnect_resp.iter_text())
        assert "event: progress" not in reconnect_body

    # 2. Never fall back to pre-governance release_id=0 sentinel reports; strict_release=True stays on active release
    rep_v1 = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert rep_v1.status_code == 200
    assert rep_v1.json()["release_id"] == 1

    draft = repo.get_draft()
    v2 = repo.publish_draft("release v2", expected_revision=draft.revision, expected_active_release_id=1)
    assert v2.release_id == 2

    # Non-strict mode allows governed v1 snapshot while flagging has_newer_release=True
    non_strict_v1 = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert non_strict_v1.status_code == 200
    assert non_strict_v1.json()["release_id"] == 1
    assert non_strict_v1.json()["has_newer_release"] is True

    # Inject a newer release_id=0 legacy report; it must be ignored (never served to front-desk)
    legacy_raw = db.get_latest_signal_report("paper", mode="review", release_id=1)
    assert legacy_raw is not None
    legacy_raw = dict(legacy_raw)
    legacy_raw["release_id"] = 0
    legacy_raw["version_tag"] = "v0-legacy"
    db.save_signal_report("paper", "2026-12-09", "review", legacy_raw, release_id=0)

    non_strict_after_legacy = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert non_strict_after_legacy.status_code == 200
    assert non_strict_after_legacy.json()["release_id"] == 2
    assert non_strict_after_legacy.json()["version_tag"] != "v0-legacy"

    # Strict release mode refuses cross-release fallback even when a newer release exists
    draft2 = repo.get_draft()
    v3 = repo.publish_draft("release v3", expected_revision=draft2.revision, expected_active_release_id=2)
    assert v3.release_id == 3

    strict = client.get(
        "/api/front/decision",
        params={"account": "paper", "mode": "review", "strict_release": True},
    )
    assert strict.status_code == 200
    assert strict.json()["release_id"] == 3
    assert strict.json()["has_newer_release"] is False


def test_cli_get_service_fail_closed_without_release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import importlib
    from astock_quant.storage.releases import MissingActiveReleaseError

    cli_mod = importlib.import_module("astock_quant.cli.app")
    empty_db_path = tmp_path / "empty.db"
    QuantDB(empty_db_path)
    monkeypatch.setenv("ASTOCK_DB_PATH", str(empty_db_path))

    with pytest.raises(MissingActiveReleaseError):
        cli_mod._get_service(use_draft=False)


def test_front_symbol_search_and_lookup_limit_prices(front_env) -> None:
    client: TestClient = front_env["client"]

    # Prime latest decision report so search & lookup can enrich score/rank/action
    dec = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert dec.status_code == 200, dec.text

    # 1. Search by Chinese name
    s_name = client.get(
        "/api/front/symbols/search",
        params={"q": "茅台", "account": "paper", "mode": "review"},
    )
    assert s_name.status_code == 200, s_name.text
    items = s_name.json()
    assert len(items) >= 1
    assert items[0]["code"] == "SH600519"
    assert items[0]["name"] == "贵州茅台"
    assert items[0]["score"] is not None
    assert items[0]["rank"] is not None
    assert items[0]["suggested_limit_price"] is not None

    # 2. Search by 6-digit code
    s_code = client.get(
        "/api/front/symbols/search",
        params={"q": "000858", "account": "paper", "mode": "review"},
    )
    assert s_code.status_code == 200, s_code.text
    code_items = s_code.json()
    assert any(it["code"] == "SZ000858" for it in code_items)

    # 3. Lookup detail by 6-digit code returns score, rank, and suggested/buy/sell limit prices
    detail_resp = client.get(
        "/api/front/decision/symbol/600519",
        params={"account": "paper", "mode": "review"},
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["code"] == "SH600519"
    assert detail["name"] == "贵州茅台"
    assert detail["score"] is not None
    assert detail["rank"] is not None
    assert detail["universe_size"] == 3
    assert detail["suggested_limit_price"] is not None and detail["suggested_limit_price"] > 0
    assert detail["buy_limit_price"] is not None and detail["buy_limit_price"] > 0
    assert detail["sell_limit_price"] is not None and detail["sell_limit_price"] > 0
    assert detail["limit_price_note"]

    # 4. Lookup detail directly by exact Chinese name
    by_name = client.get(
        "/api/front/decision/symbol/贵州茅台",
        params={"account": "paper", "mode": "review"},
    )
    assert by_name.status_code == 200, by_name.text
    assert by_name.json()["code"] == "SH600519"


def test_front_decision_reflects_live_holdings_immediately_after_confirm(front_env) -> None:
    """Confirming a buy on front-desk immediately updates holdings, cash, and stops without snapshot refresh."""
    client: TestClient = front_env["client"]
    db: QuantDB = front_env["db"]
    from astock_quant.models import OrderConfirmationRecord

    # 1. Prime cached decision snapshot while account is empty
    before_resp = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert before_resp.status_code == 200, before_resp.text
    before = before_resp.json()
    assert before["holdings"] == []
    initial_cash = float(before["account_summary"]["cash"])
    trade_date = before["as_of_date"]

    # 2. Seed an order confirmation and confirm BUY 100 shares of SH601318
    db.upsert_order_confirmation(
        OrderConfirmationRecord(
            account="paper",
            trade_date=trade_date,
            release_id=1,
            code="SH601318",
            side=OrderSide.BUY,
            suggested_shares=100,
            confirmed_shares=0,
            remaining_shares=100,
            status="pending",
        )
    )
    confirm_resp = client.post(
        "/api/front/trades/confirm",
        json={
            "account": "paper",
            "trade_date": trade_date,
            "expected_active_release_id": 1,
            "submission_batch_uuid": str(uuid.uuid4()),
            "entries": [{"code": "SH601318", "side": "BUY", "shares": 100, "price": 48.0}],
        },
    )
    assert confirm_resp.status_code == 200, confirm_resp.text

    # 3. Re-fetching /api/front/decision reflects the new holding & updated cash immediately
    after_resp = client.get("/api/front/decision", params={"account": "paper", "mode": "review"})
    assert after_resp.status_code == 200, after_resp.text
    after = after_resp.json()
    assert len(after["holdings"]) == 1
    h = after["holdings"][0]
    assert h["code"] == "SH601318"
    assert h["total_shares"] == 100
    assert h["hard_stop_price"] is not None and h["hard_stop_price"] > 0
    assert float(after["account_summary"]["cash"]) < initial_cash
    assert float(after["account_summary"]["position_ratio"]) > 0.0
    assert all(c["code"] != "SH601318" for c in after["top_candidates"])


def test_front_decision_etf_rotation_endpoint(front_env) -> None:
    """GET /api/front/decision works end-to-end for an etf_rotation bound account."""
    from astock_quant.config import FeeConfig
    from astock_quant.models import (
        AccountSummary,
        FactorBreakdown,
        MarketRegime,
        RegimeStatus,
        RiskEvaluation,
        SignalAction,
        SignalResult,
    )

    client: TestClient = front_env["client"]
    db: QuantDB = front_env["db"]
    repo: ReleaseRepository = front_env["repo"]

    rel = repo.ensure_strategy_line("etf_rotation")
    db.create_paper_account(
        account="etf_paper",
        label="ETF轮动模拟盘",
        initial_capital=100000.0,
        fees=FeeConfig(),
        strategy_key="etf_rotation",
        release_id=rel.release_id,
    )

    report = DecisionReport(
        account="etf_paper",
        mode="preclose",
        release_id=rel.release_id,
        version_tag=rel.version_tag,
        content_hash=rel.content_hash,
        as_of_date="2026-12-08",
        generated_at="2026-12-08T14:55:00+08:00",
        is_intraday_preview=True,
        strategy_key="etf_rotation",
        regime=RegimeStatus(
            trade_date="2026-12-08",
            benchmark_code="SH000300",
            regime=MarketRegime.NEUTRAL,
            close=3800.0,
            ma20=3780.0,
            ma60=3700.0,
            ret_10d=0.01,
            ret_20d=0.02,
            max_total_exposure=0.8,
            buy_threshold=60.0,
            summary="neutral",
        ),
        summary=AccountSummary(
            account="etf_paper",
            label="ETF轮动模拟盘",
            initial_capital=100000.0,
            cash=100000.0,
            market_value=0.0,
            total_equity=100000.0,
            total_pnl=0.0,
            total_pnl_pct=0.0,
            position_ratio=0.0,
            strategy_key="etf_rotation",
            release_id=rel.release_id,
        ),
        signals=[
            SignalResult(
                code="SH510300",
                name="沪深300ETF",
                asset_type=AssetType.ETF,
                trade_date="2026-12-08",
                mode="preclose",
                price=4.0,
                prev_close=3.98,
                change_pct=0.5,
                score=55.0,
                action=SignalAction.HOLD,
                atr_raw=0.05,
                risk=RiskEvaluation(can_buy_today=True),
                breakdown=FactorBreakdown(
                    total_score=55.0,
                    component_scores={"core_inv_var": 0.5},
                    metrics={"engine_code": 1.0, "core_weight_pct": 40.0},
                    reasons=["Core 底仓"],
                ),
                scoring_mode="etf_rotation",
            ),
            SignalResult(
                code="SH512480",
                name="半导体ETF",
                asset_type=AssetType.ETF,
                trade_date="2026-12-08",
                mode="preclose",
                price=1.2,
                prev_close=1.18,
                change_pct=1.8,
                score=82.0,
                action=SignalAction.BUY,
                atr_raw=0.03,
                risk=RiskEvaluation(can_buy_today=True),
                breakdown=FactorBreakdown(
                    total_score=82.0,
                    component_scores={"momentum_slope_r2": 1.4},
                    metrics={"engine_code": 2.0, "sat_zscore": 1.65},
                    reasons=["Satellite 动量"],
                ),
                scoring_mode="etf_rotation",
            ),
        ],
        orders=[],
    )
    db.save_signal_report(
        account="etf_paper",
        trade_date="2026-12-08",
        mode="preclose",
        payload=report.model_dump(mode="json"),
        release_id=rel.release_id,
    )

    resp = client.get("/api/front/decision", params={"account": "etf_paper", "mode": "preclose"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["strategy_key"] == "etf_rotation"
    assert len(body["top_candidates"]) == 2
    assert body["top_candidates"][0]["code"] == "SH512480"
    assert body["top_candidates"][0]["etf_engine_type"] == "satellite"
    assert body["top_candidates"][1]["code"] == "SH510300"
    assert body["top_candidates"][1]["etf_engine_type"] == "core"

