from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from astock_quant.config import load_config
from astock_quant.data.symbol import normalize_code
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DecisionReport,
    MarketRegime,
    OrderPlan,
    OrderSide,
    RegimeStatus,
    SignalAction,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.app import create_app


def _seed_watchlist(db: QuantDB) -> None:
    for code, name, atype in (
        ("600519", "贵州茅台", AssetType.STOCK),
        ("000858", "五粮液", AssetType.STOCK),
        ("518880", "黄金ETF", AssetType.ETF),
    ):
        db.upsert_watchlist(
            WatchlistItem(
                code=normalize_code(code),
                name=name,
                asset_type=atype,
                limit_pct=0.10,
                use_market_regime=(atype == AssetType.STOCK),
            )
        )


def _make_stub_report(
    *,
    account: str,
    mode: str,
    as_of_date: str = "2026-12-11",
    is_intraday_preview: bool = False,
    release_id: int | None = 1,
    orders: list[OrderPlan] | None = None,
) -> DecisionReport:
    return DecisionReport(
        account=account,
        mode=mode,
        profile_name="balanced",
        state_fingerprint="testfp",
        release_id=release_id,
        version_tag="v1",
        content_hash="testhash",
        as_of_date=as_of_date,
        generated_at=f"{as_of_date}T14:40:00+08:00",
        is_intraday_preview=is_intraday_preview,
        regime=RegimeStatus(
            trade_date=as_of_date,
            benchmark_code="SH000300",
            regime=MarketRegime.BULL,
            close=4000.0,
            ma20=3900.0,
            ma60=3800.0,
            ret_10d=0.02,
            ret_20d=0.05,
            max_total_exposure=0.95,
            buy_threshold=60.0,
            summary="test",
        ),
        summary=AccountSummary(
            account=account,
            label=account,
            initial_capital=200000.0,
            cash=200000.0,
            market_value=0.0,
            total_equity=200000.0,
            total_pnl=0.0,
            total_pnl_pct=0.0,
            position_ratio=0.0,
        ),
        signals=[],
        orders=orders or [],
    )


def test_schema_v12_to_v13_migration_and_idempotency(tmp_path: Path) -> None:
    """Verify v12 -> v13 migration adds multi-paper columns for paper accounts."""
    db_path = tmp_path / "legacy_v12.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE accounts (
            account TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            initial_capital REAL NOT NULL,
            cash REAL NOT NULL,
            total_shares REAL NOT NULL DEFAULT 0.0,
            fees_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        INSERT INTO accounts (account, label, initial_capital, cash, total_shares, fees_json, created_at, updated_at)
        VALUES ('paper', '模拟盘', 200000.0, 200000.0, 200000.0, '{}', '2026-01-01T00:00:00+08:00', '2026-01-01T00:00:00+08:00');
        PRAGMA user_version = 12;
        """
    )
    conn.commit()
    conn.close()

    db = QuantDB(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 13

    paper = db.get_account("paper")
    assert paper is not None
    assert paper["account_type"] == "paper"
    assert paper["auto_fill_mode"] == "manual"
    assert paper["status"] == "active"

    # Re-opening DB must be idempotent
    db2 = QuantDB(db_path)
    assert db2.get_schema_version() == LATEST_SCHEMA_VERSION


def test_paper_account_crud_binding_and_live_guards(tmp_path: Path) -> None:
    db_path = tmp_path / "crud.db"
    cfg = load_config()
    db = QuantDB(db_path)
    _seed_watchlist(db)
    ReleaseRepository(db).bootstrap_initial_release()
    svc = QuantService.for_release(db=db, infra_config=cfg)

    # Create dedicated paper accounts for alpha_ml and alpha_static
    ml_meta = svc.create_paper_account(
        account="paper_ml",
        label="ML 模拟盘",
        initial_capital=250000.0,
        strategy_key="alpha_ml",
        profile_name="balanced",
        auto_fill_mode="preclose_ref",
    )
    assert ml_meta.account == "paper_ml"
    assert ml_meta.account_type == "paper"
    assert ml_meta.strategy_key == "alpha_ml"
    assert ml_meta.auto_fill_mode == "preclose_ref"
    assert ml_meta.status == "active"
    assert ml_meta.initial_capital == pytest.approx(250000.0)

    # QuantService.for_account resolves bound strategy release independently
    svc_ml = QuantService.for_account(db=db, infra_config=cfg, account="paper_ml")
    assert svc_ml.strategy_key == "alpha_ml"
    assert svc_ml.config.strategy.scoring_mode == "alpha_ml"

    svc_paper = QuantService.for_account(db=db, infra_config=cfg, account="paper")
    assert svc_paper.strategy_key == "alpha_static_pit"

    # Update paper_ml config
    updated = svc.update_account_config(
        "paper_ml",
        label="ML 策略验证盘",
        auto_fill_mode="review_close",
        status="archived",
    )
    assert updated.label == "ML 策略验证盘"
    assert updated.auto_fill_mode == "review_close"
    assert updated.status == "archived"

    # Active-only listing excludes archived paper_ml and does not contain removed live account
    active_ids = [a.account for a in svc.list_account_metas(active_only=True)]
    assert "paper_ml" not in active_ids
    assert "paper" in active_ids and "live" not in active_ids

    # Removed live account & built-in paper account guards
    with pytest.raises(ValueError):
        svc.create_paper_account(account="live", label="实盘")
    with pytest.raises(ValueError):
        svc.update_account_config("live", auto_fill_mode="preclose_ref")
    assert svc.delete_paper_account("live") is False
    with pytest.raises(ValueError):
        svc.delete_paper_account("paper")

    # Invalid slug / duplicate slug / invalid auto_fill_mode
    with pytest.raises(ValueError):
        svc.create_paper_account(account="paper_ml", label="重复")
    with pytest.raises(ValueError):
        svc.create_paper_account(account="Bad Slug!", label="非法")
    with pytest.raises(ValueError):
        svc.create_paper_account(account="paper_bad", label="坏模式", auto_fill_mode="invalid")

    # Compare accounts returns paper accounts (including paper_ml when include_archived=True)
    rows = svc.compare_accounts(include_archived=True)
    assert {r.account for r in rows} >= {"paper", "paper_ml"}

    # Delete custom paper account
    svc.delete_paper_account("paper_ml")
    assert db.get_account("paper_ml") is None


def test_auto_fill_paper_orders_modes_and_idempotency(tmp_path: Path) -> None:
    db_path = tmp_path / "autofill.db"
    cfg = load_config()
    db = QuantDB(db_path)
    _seed_watchlist(db)
    rel = ReleaseRepository(db).bootstrap_initial_release()
    svc = QuantService.for_release(db=db, infra_config=cfg)

    svc.create_paper_account(
        account="paper_preclose",
        label="尾盘自动盘",
        initial_capital=200000.0,
        strategy_key="alpha_static_pit",
        auto_fill_mode="preclose_ref",
    )
    svc.create_paper_account(
        account="paper_close",
        label="收盘自动盘",
        initial_capital=200000.0,
        strategy_key="alpha_static_pit",
        auto_fill_mode="review_close",
    )

    buy_order = OrderPlan(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        action=SignalAction.BUY,
        side=OrderSide.BUY,
        score=85.0,
        current_shares=0,
        available_shares=0,
        target_shares=100,
        delta_shares=100,
        ref_price=1500.0,
        suggested_limit_price=1505.0,
        est_gross_amount=150000.0,
        est_fee=50.0,
        est_net_cash=-150050.0,
        current_weight=0.0,
        target_weight=0.75,
        executable=True,
        reasons=["test buy"],
    )

    # 1. preclose_ref blocked when is_intraday_preview=True
    preview_rep = _make_stub_report(
        account="paper_preclose",
        mode="preclose",
        is_intraday_preview=True,
        release_id=rel.release_id,
        orders=[buy_order],
    )
    assert svc.auto_fill_paper_orders("paper_preclose", preview_rep, mode="preclose") == []
    assert svc.list_trades("paper_preclose") == []

    # 2. preclose_ref executes at suggested_limit_price when is_intraday_preview=False
    real_preclose_rep = _make_stub_report(
        account="paper_preclose",
        mode="preclose",
        is_intraday_preview=False,
        release_id=rel.release_id,
        orders=[buy_order],
    )
    svc._sync_preclose_order_confirmations(
        account="paper_preclose",
        trade_date="2026-12-11",
        release_id=rel.release_id,
        orders=[buy_order],
    )
    filled = svc.auto_fill_paper_orders("paper_preclose", real_preclose_rep, mode="preclose")
    assert len(filled) == 1
    assert filled[0].price == pytest.approx(1505.0)
    assert filled[0].shares == 100

    confs = db.list_order_confirmations("paper_preclose", "2026-12-11", release_id=rel.release_id)
    assert len(confs) == 1 and confs[0].status == "filled"

    # Idempotency: calling again produces zero duplicate trades
    assert svc.auto_fill_paper_orders("paper_preclose", real_preclose_rep, mode="preclose") == []
    assert len(svc.list_trades("paper_preclose")) == 1

    # 3. review_close executes at ref_price (close) and refreshes nav_history
    review_rep = _make_stub_report(
        account="paper_close",
        mode="review",
        is_intraday_preview=False,
        release_id=rel.release_id,
        orders=[buy_order],
    )
    filled_close = svc.auto_fill_paper_orders("paper_close", review_rep, mode="review")
    assert len(filled_close) == 1
    assert filled_close[0].price == pytest.approx(1500.0)
    assert len(db.list_nav("paper_close")) >= 1
    # Idempotency
    assert svc.auto_fill_paper_orders("paper_close", review_rep, mode="review") == []

    # 4. manual (built-in paper) NEVER auto-fills
    for acct, mode in (("paper", "preclose"), ("paper", "review")):
        rep = _make_stub_report(
            account=acct,
            mode=mode,
            is_intraday_preview=False,
            release_id=rel.release_id,
            orders=[buy_order],
        )
        assert svc.auto_fill_paper_orders(acct, rep, mode=mode) == []
        assert svc.list_trades(acct) == []


def test_web_api_multi_paper_accounts_endpoints(tmp_path: Path) -> None:
    db_path = tmp_path / "web_multi.db"
    ops_db_path = tmp_path / "ops.db"
    cfg = load_config()
    db = QuantDB(db_path)
    _seed_watchlist(db)
    ReleaseRepository(db).bootstrap_initial_release()

    app = create_app(db_path=db_path, ops_db_path=ops_db_path, infra_config=cfg)
    client = TestClient(app)

    # 1. Create a new paper account via admin API
    r_create = client.post(
        "/api/admin/accounts",
        json={
            "account": "paper_ml_v1",
            "label": "ML 策略模拟盘",
            "initial_capital": 300000.0,
            "strategy_key": "alpha_ml",
            "profile_name": "balanced",
            "auto_fill_mode": "preclose_ref",
        },
    )
    assert r_create.status_code == 200, r_create.text
    created = r_create.json()
    assert created["account"] == "paper_ml_v1"
    assert created["strategy_key"] == "alpha_ml"
    assert created["auto_fill_mode"] == "preclose_ref"

    # 2. Front accounts endpoint lists active paper accounts including paper_ml_v1 (no live)
    r_front = client.get("/api/front/accounts")
    assert r_front.status_code == 200
    front_ids = [a["account"] for a in r_front.json()]
    assert "paper" in front_ids
    assert "paper_ml_v1" in front_ids
    assert "live" not in front_ids

    # 3. Admin compare endpoint includes paper & paper_ml_v1
    r_cmp = client.get("/api/admin/accounts/compare")
    assert r_cmp.status_code == 200
    cmp_ids = {row["account"] for row in r_cmp.json()}
    assert {"paper", "paper_ml_v1"}.issubset(cmp_ids)

    # 4. PATCH paper_ml_v1 auto_fill_mode -> review_close
    r_patch = client.patch(
        "/api/admin/accounts/paper_ml_v1",
        json={"auto_fill_mode": "review_close", "label": "ML 收盘自动盘"},
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["auto_fill_mode"] == "review_close"
    assert r_patch.json()["label"] == "ML 收盘自动盘"

    # 5. PATCH removed live account must fail with 400/404
    r_live_bad = client.patch("/api/admin/accounts/live", json={"auto_fill_mode": "preclose_ref"})
    assert r_live_bad.status_code in (400, 404)

    # 6. DELETE built-in paper must fail with 400; DELETE custom paper_ml_v1 succeeds
    r_del_builtin = client.delete("/api/admin/accounts/paper")
    assert r_del_builtin.status_code == 400

    r_del_custom = client.delete("/api/admin/accounts/paper_ml_v1")
    assert r_del_custom.status_code == 200
    assert r_del_custom.json()["deleted"] is True

    # Confirm removed from front accounts
    front_ids_after = [a["account"] for a in client.get("/api/front/accounts").json()]
    assert "paper_ml_v1" not in front_ids_after
