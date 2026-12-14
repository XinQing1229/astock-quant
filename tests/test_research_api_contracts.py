from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from astock_quant.config import load_infra_config
from astock_quant.jobs.handlers import execute_job
from astock_quant.jobs.queue import JobQueue
from astock_quant.models import AssetType, DailyBar, JobStatus, WatchlistItem
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.app import create_app


def _seed_research_env(tmp_path: Path) -> tuple[Path, Path, TestClient]:
    db_path = tmp_path / "quant.db"
    ops_db_path = tmp_path / "ops.db"
    infra = load_infra_config()
    db = QuantDB(db_path)

    # Seed benchmark + 4 symbols with ~180 trading days of synthetic trending bars
    start = date(2024, 1, 2)
    trading_days: list[str] = []
    cur = start
    while len(trading_days) < 180:
        if cur.weekday() < 5:
            trading_days.append(cur.isoformat())
        cur += timedelta(days=1)

    db.upsert_trading_calendar(trading_days)

    symbols = [
        ("SH000300", "沪深300", AssetType.INDEX, 3500.0, 0.0005),
        ("SH600519", "贵州茅台", AssetType.STOCK, 1500.0, 0.0012),
        ("SZ000858", "五粮液", AssetType.STOCK, 130.0, 0.0008),
        ("SH601318", "中国平安", AssetType.STOCK, 42.0, 0.0004),
        ("SH510300", "沪深300ETF", AssetType.ETF, 3.8, 0.0006),
    ]
    wl_items: list[WatchlistItem] = []
    for code, name, atype, base_px, drift in symbols:
        bars: list[DailyBar] = []
        px = base_px
        for idx, td in enumerate(trading_days):
            osc = 0.008 * ((idx % 7) - 3) / 3.0
            o = round(px * (1.0 + osc * 0.3), 4)
            c = round(px * (1.0 + drift + osc), 4)
            h = round(max(o, c) * 1.012, 4)
            l = round(min(o, c) * 0.988, 4)
            bars.append(
                DailyBar(
                    code=code,
                    trade_date=td,
                    raw_open=o,
                    raw_high=h,
                    raw_low=l,
                    raw_close=c,
                    adj_open=o,
                    adj_high=h,
                    adj_low=l,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=100000.0 + idx * 500.0,
                    amount=c * (100000.0 + idx * 500.0) * 100.0,
                    turnover_rate=1.2,
                    source="synthetic",
                )
            )
            px = c
        db.upsert_bars(bars)
        if atype != AssetType.INDEX:
            item = WatchlistItem(
                code=code,
                name=name,
                asset_type=atype,
                limit_pct=0.10,
                use_market_regime=True,
                enabled=True,
            )
            db.upsert_watchlist(item)
            wl_items.append(item)

    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()
    # Ensure draft & active release contain our synthetic universe
    draft = repo.get_draft()
    saved_draft = repo.save_draft(
        draft.model_copy(
            update={"resolved_universe_json": [it.model_dump(mode="json") for it in wl_items]}
        ),
        expected_revision=draft.revision,
    )
    repo.publish_draft(
        note="seed research universe",
        expected_revision=saved_draft.revision,
    )

    app = create_app(db_path=db_path, ops_db_path=ops_db_path, infra_config=infra)
    client = TestClient(app)
    return db_path, ops_db_path, client


def test_alpha_models_and_diagnostics_api(tmp_path: Path) -> None:
    _, _, client = _seed_research_env(tmp_path)

    resp_models = client.get("/api/admin/alpha-models")
    assert resp_models.status_code == 200
    models_data = resp_models.json()["models"]
    names = [m["name"] for m in models_data]
    assert "alpha_static_pit" in names

    # Release diagnostics with 120d range
    resp_diag = client.get(
        "/api/admin/diagnostics/600519",
        params={"range": "120d", "source": "release", "account": "paper"},
    )
    assert resp_diag.status_code == 200
    diag = resp_diag.json()
    assert diag["code"] == "SH600519"
    assert diag["source"] == "release"
    assert diag["total_bars"] == 180
    assert len(diag["bars"]) == 120
    last_bar = diag["bars"][-1]
    assert last_bar["close"] > 0
    assert last_bar["ma20"] is not None
    assert last_bar["boll_upper"] is not None
    assert last_bar["macd_dif"] is not None
    assert last_bar["rsi14"] is not None
    assert diag["signal"] is not None
    assert diag["signal"]["code"] == "SH600519"

    # Draft diagnostics with all range
    resp_draft = client.get(
        "/api/admin/diagnostics/SH600519",
        params={"range": "all", "source": "draft", "account": "paper"},
    )
    assert resp_draft.status_code == 200
    diag_draft = resp_draft.json()
    assert diag_draft["source"] == "draft"
    assert diag_draft["version_tag"].startswith("draft:")
    assert len(diag_draft["bars"]) == 180


def test_research_async_jobs_and_experiments_api(tmp_path: Path) -> None:
    db_path, ops_db_path, client = _seed_research_env(tmp_path)
    infra = load_infra_config()
    queue = JobQueue(ops_db_path)

    # 1. Submit & run backtest job with save_experiment=True
    submit_bt = client.post(
        "/api/admin/jobs",
        json={
            "job_type": "run_backtest",
            "payload": {
                "source": "draft",
                "start_date": "2024-04-01",
                "fill_mode": "next_open",
                "scoring_mode": "alpha_static_pit",
                "use_pit_snapshots": False,
                "save_experiment": True,
                "exp_tag": "p3_contract_bt",
            },
        },
    )
    assert submit_bt.status_code == 200
    bt_job_id = submit_bt.json()["job"]["job_id"]
    claimed = queue.claim_next_job(worker_pid=99999)
    assert claimed is not None and claimed.job_id == bt_job_id
    bt_res = execute_job(claimed, db_path=db_path, ops_db_path=ops_db_path, infra_config=infra)
    queue.complete_job(bt_job_id, bt_res)

    got_bt = client.get(f"/api/admin/jobs/{bt_job_id}").json()
    assert got_bt["status"] == JobStatus.SUCCEEDED.value
    ref = got_bt["result_ref"]
    assert ref["kind"] == "backtest"
    assert ref["source"] == "draft"
    assert "metrics" in ref and "sharpe_ratio" in ref["metrics"]
    assert isinstance(ref["equity_curve"], list) and len(ref["equity_curve"]) > 10
    assert ref["saved_experiment"] is not None
    exp_id = ref["saved_experiment"]["id"]

    # 2. Submit & run compare_fills job
    submit_cmp = client.post(
        "/api/admin/jobs",
        json={
            "job_type": "compare_fills",
            "payload": {
                "source": "release",
                "start_date": "2024-04-01",
                "scoring_mode": "alpha_static_pit",
                "use_pit_snapshots": False,
            },
        },
    )
    assert submit_cmp.status_code == 200
    cmp_job = queue.claim_next_job(worker_pid=99999)
    assert cmp_job is not None
    cmp_res = execute_job(cmp_job, db_path=db_path, ops_db_path=ops_db_path, infra_config=infra)
    queue.complete_job(cmp_job.job_id, cmp_res)
    assert cmp_res["kind"] == "compare_fills"
    assert len(cmp_res["rows"]) >= 2

    # 3. Submit & run factor_lab job
    submit_fl = client.post(
        "/api/admin/jobs",
        json={
            "job_type": "run_factor_lab",
            "payload": {
                "source": "release",
                "start_date": "2024-04-01",
                "scoring_mode": "alpha_static_pit",
                "include_zoo": False,
            },
        },
    )
    assert submit_fl.status_code == 200
    fl_job = queue.claim_next_job(worker_pid=99999)
    assert fl_job is not None
    fl_res = execute_job(fl_job, db_path=db_path, ops_db_path=ops_db_path, infra_config=infra)
    queue.complete_job(fl_job.job_id, fl_res)
    assert fl_res["kind"] == "factor_lab"
    assert "factor_metrics" in fl_res

    # 4. List & delete experiments grouped by dataset_hash
    resp_exps = client.get("/api/admin/experiments", params={"limit": 20})
    assert resp_exps.status_code == 200
    exp_payload = resp_exps.json()
    assert exp_payload["total"] >= 1
    assert len(exp_payload["groups"]) >= 1
    assert any(e["id"] == exp_id for e in exp_payload["experiments"])

    resp_del = client.delete(f"/api/admin/experiments/{exp_id}")
    assert resp_del.status_code == 200
    assert resp_del.json()["deleted"] is True

    resp_del_again = client.delete(f"/api/admin/experiments/{exp_id}")
    assert resp_del_again.status_code == 404
