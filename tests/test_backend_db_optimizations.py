"""Regression tests for P0-P2 backend architecture & SQLite optimization plan."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from astock_quant.cli.app import app as cli_app
from astock_quant.config import load_infra_config
from astock_quant.models import AssetType, CorporateAction, DailyBar, OrderSide, WatchlistItem
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.maintenance import analyze_sqlite_database
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.app import create_app


def _make_bar(code: str, trade_date: str, price: float = 10.0) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=price,
        raw_high=price * 1.01,
        raw_low=price * 0.99,
        raw_close=price,
        adj_open=price,
        adj_high=price * 1.01,
        adj_low=price * 0.99,
        adj_close=price,
        adj_factor=1.0,
        volume=10000.0,
        amount=price * 1000000.0,
        turnover_rate=1.0,
        is_suspended=False,
        source="test",
    )


def test_p0_read_only_apis_and_service_init_trigger_zero_write_transactions(
    tmp_path: Path,
    monkeypatch,
) -> None:
    db_path = tmp_path / "quant.db"
    ops_db_path = tmp_path / "ops.db"
    infra = load_infra_config()

    # Bootstrap DB, default accounts, and active release
    svc = QuantService(config=infra, db_path=db_path)
    svc.init_workspace(seed_watchlist=False)
    svc.db.upsert_bars([_make_bar("SH600519", "2026-12-08", 1500.0)])

    app = create_app(
        db_path=db_path,
        ops_db_path=ops_db_path,
        infra_config=infra,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)

    tx_calls: list[str] = []
    orig_tx = QuantDB.transaction

    @contextmanager
    def _counting_tx(self: QuantDB):
        tx_calls.append(str(self.db_path))
        with orig_tx(self) as conn:
            yield conn

    monkeypatch.setattr(QuantDB, "transaction", _counting_tx)

    # 1. Constructing QuantService & LedgerManager must not open write transactions
    db = QuantDB(db_path)
    _ = LedgerManager(db, infra)
    _ = QuantService.for_release(db, infra)
    assert tx_calls == []

    # 2. ensure_account() short-circuits when account already exists
    acct_cfg = infra.get_account_config("paper")
    db.ensure_account("paper", acct_cfg.label, acct_cfg.initial_capital, acct_cfg.fees)
    assert tx_calls == []

    # 3. Read-only admin endpoints trigger zero write transactions
    for path in (
        "/api/admin/accounts/paper/summary",
        "/api/admin/accounts/paper/trades",
        "/api/admin/accounts/paper/pending-ca",
        "/api/admin/data-range",
        "/api/admin/experiments",
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path}: {resp.text}"
    assert tx_calls == []


def test_p0_empty_db_lazily_creates_default_account_on_first_access(tmp_path: Path) -> None:
    db_path = tmp_path / "empty_lazy.db"
    infra = load_infra_config()
    db = QuantDB(db_path)
    ledger = LedgerManager(db, infra)

    # Constructor does not write to accounts table
    assert db.list_accounts() == []

    # First read via LedgerManager._require_account lazily ensures paper account
    summary = ledger.get_account_summary("paper")
    assert summary.account == "paper"
    assert db.get_account("paper") is not None


def test_p1_list_pending_corporate_actions_public_service_and_route(tmp_path: Path) -> None:
    db_path = tmp_path / "ca.db"
    ops_db_path = tmp_path / "ops.db"
    infra = load_infra_config()
    svc = QuantService(config=infra, db_path=db_path)
    svc.init_workspace(seed_watchlist=False)

    svc.db.upsert_bars([_make_bar("SH600519", "2026-12-08", 1500.0)])
    svc.record_trade(
        account="paper",
        trade_date="2026-12-01",
        code="SH600519",
        side=OrderSide.BUY,
        shares=100,
        price=1500.0,
        name="贵州茅台",
        _skip_auto_backup=True,
    )
    svc.db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600519",
                ex_date="2026-12-05",
                cash_dividend_per_share=25.0,
                bonus_shares_ratio=0.0,
                source="provider",
            )
        ]
    )

    pending = svc.list_pending_corporate_actions("paper", as_of_date="2026-12-10")
    assert len(pending) == 1
    assert pending[0].code == "SH600519"
    assert pending[0].ex_date == "2026-12-05"

    app = create_app(
        db_path=db_path,
        ops_db_path=ops_db_path,
        infra_config=infra,
        frontend_dist_dir=tmp_path / "no_dist",
    )
    client = TestClient(app)
    resp = client.get("/api/admin/accounts/paper/pending-ca")
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["code"] == "SH600519"
    assert rows[0]["ex_date"] == "2026-12-05"


def test_p1_analyze_sqlite_database_populates_sqlite_stat1_and_sync_hook(
    tmp_path: Path,
    monkeypatch,
) -> None:
    db_path = tmp_path / "analyze.db"
    db = QuantDB(db_path)
    bars = [_make_bar("SH600519", f"2026-01-{d:02d}", 100.0 + d) for d in range(1, 25)]
    db.upsert_bars(bars)

    res = analyze_sqlite_database(db_path, analysis_limit=400)
    assert res["analysis_limit"] == 400
    assert res["stat1_rows"] >= 1

    conn = sqlite3.connect(str(db_path))
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT tbl FROM sqlite_stat1").fetchall()
        }
        assert "daily_bars" in tables
    finally:
        conn.close()

    # QuantDB.analyze() also works directly and bulk sync triggers it when >= 500 rows synced
    assert db.analyze(analysis_limit=400) >= 1

    infra = load_infra_config()
    svc = QuantService(config=infra, db=db)
    analyze_calls: list[int] = []
    monkeypatch.setattr(db, "analyze", lambda analysis_limit=400: analyze_calls.append(analysis_limit) or 1)
    monkeypatch.setattr(
        svc.market_data,
        "sync_all",
        lambda *args, **kwargs: {"SH600519": 600},
    )
    svc.sync_market_data(sync_calendar_online=False)
    assert analyze_calls == [400]


def test_p2_cli_split_preserves_all_command_groups() -> None:
    runner = CliRunner()
    root_res = runner.invoke(cli_app, ["--help"])
    assert root_res.exit_code == 0, root_res.output
    for expected in (
        "init",
        "sync",
        "review",
        "preclose",
        "daily",
        "backtest",
        "walk-forward",
        "factor-lab",
        "experiments",
        "release-l5",
        "conditional-orders",
        "ui",
        "watchlist",
        "account",
        "trade",
        "data",
        "ops",
    ):
        assert expected in root_res.output

    for group in ("watchlist", "account", "trade", "data", "ops"):
        sub_res = runner.invoke(cli_app, [group, "--help"])
        assert sub_res.exit_code == 0, f"{group}: {sub_res.output}"
