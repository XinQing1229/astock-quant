from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from astock_quant.config import load_config
from astock_quant.data.symbol import normalize_code
from astock_quant.models import AssetType, WatchlistItem
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.storage.releases import ReleaseRepository, compute_release_content_hash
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


def test_schema_v11_to_v12_lossless_migration_and_idempotency(tmp_path: Path) -> None:
    """Verify v11 -> v12 lossless migration preserves v1/v2/v3 releases and default@r12 draft."""
    db_path = tmp_path / "legacy_v11.db"
    cfg = load_config()
    base_strat = cfg.strategy.model_dump(mode="json")
    profiles = {k: v.model_dump(mode="json") for k, v in cfg.profiles.items()}
    univ_spec = cfg.universe.model_dump(mode="json")
    resolved_u = [
        {
            "code": "SH600519",
            "name": "贵州茅台",
            "asset_type": "stock",
            "limit_pct": 0.1,
            "use_market_regime": True,
            "enabled": True,
            "notes": "",
            "benchmark_code": "SH000300",
        }
    ]

    # Create a v11 database directly via migrations up to v11 (start from fresh DB then simulate v11 tables)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE config_releases (
            release_id INTEGER PRIMARY KEY AUTOINCREMENT,
            version_tag TEXT NOT NULL UNIQUE,
            parent_release_id INTEGER,
            content_hash TEXT NOT NULL,
            strategy_json TEXT NOT NULL,
            profiles_json TEXT NOT NULL,
            universe_spec_json TEXT NOT NULL,
            resolved_universe_json TEXT NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE config_drafts (
            draft_id TEXT PRIMARY KEY,
            base_release_id INTEGER NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            strategy_json TEXT NOT NULL,
            profiles_json TEXT NOT NULL,
            universe_spec_json TEXT NOT NULL,
            resolved_universe_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE release_audit_log (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            from_release_id INTEGER,
            to_release_id INTEGER NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        """
    )

    strat_v1 = dict(base_strat, scoring_mode="alpha_static", enter_rank_top_k=8)
    strat_v2 = dict(base_strat, scoring_mode="alpha_static_pit", enter_rank_top_k=10)
    strat_v3 = dict(base_strat, scoring_mode="alpha_static_pit", enter_rank_top_k=12)
    strat_draft = dict(base_strat, scoring_mode="alpha_static_pit", enter_rank_top_k=15)

    for ver, parent_id, st in (("v1", None, strat_v1), ("v2", 1, strat_v2), ("v3", 2, strat_v3)):
        h = compute_release_content_hash(st, profiles, univ_spec, resolved_u)
        conn.execute(
            """
            INSERT INTO config_releases (
                version_tag, parent_release_id, content_hash,
                strategy_json, profiles_json, universe_spec_json,
                resolved_universe_json, note, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2026-12-01T10:00:00+08:00')
            """,
            (
                ver,
                parent_id,
                h,
                json.dumps(st, ensure_ascii=False),
                json.dumps(profiles, ensure_ascii=False),
                json.dumps(univ_spec, ensure_ascii=False),
                json.dumps(resolved_u, ensure_ascii=False),
                f"legacy {ver}",
            ),
        )

    conn.execute(
        """
        INSERT INTO config_drafts (
            draft_id, base_release_id, revision, strategy_json,
            profiles_json, universe_spec_json, resolved_universe_json, updated_at
        ) VALUES ('default', 3, 12, ?, ?, ?, ?, '2026-12-10T10:00:00+08:00')
        """,
        (
            json.dumps(strat_draft, ensure_ascii=False),
            json.dumps(profiles, ensure_ascii=False),
            json.dumps(univ_spec, ensure_ascii=False),
            json.dumps(resolved_u, ensure_ascii=False),
        ),
    )
    conn.execute("INSERT INTO app_meta (key, value) VALUES ('active_release_id', '3')")
    conn.execute(
        """
        INSERT INTO release_audit_log (action, from_release_id, to_release_id, note, created_at)
        VALUES ('publish', NULL, 1, 'v1', '2026-12-01T10:00:00+08:00'),
               ('publish', 1, 2, 'v2', '2026-12-02T10:00:00+08:00'),
               ('publish', 2, 3, 'v3', '2026-12-03T10:00:00+08:00')
        """
    )
    conn.execute("PRAGMA user_version = 11")
    conn.commit()
    conn.close()

    # Open with QuantDB to trigger automatic v11 -> v12 -> v13 migration
    db = QuantDB(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 13

    repo = ReleaseRepository(db)
    assert repo.get_active_strategy_key() == "alpha_static_pit"
    assert repo.get_active_release_id() == 3
    assert repo.get_active_release_id(strategy_key="alpha_static_pit") == 3
    assert repo.get_active_release_id(strategy_key="alpha_static") == 1
    assert repo.get_active_release_id(strategy_key="alpha_ml") is not None

    # Existing default@r12 draft must be preserved under alpha_static_pit (and aliased via 'default')
    pit_draft = repo.get_draft(strategy_key="alpha_static_pit")
    assert pit_draft.revision == 12
    assert pit_draft.base_release_id == 3
    assert pit_draft.strategy_json["enter_rank_top_k"] == 15
    assert repo.get_draft("default").draft_id == "alpha_static_pit"

    # Cross-strategy parent_release_id (v2 alpha_static_pit -> v1 alpha_static) must be cleared,
    # while same-strategy lineage (v3 -> v2) is preserved.
    rel_v2 = repo.get_release(2)
    rel_v3 = repo.get_release(3)
    assert rel_v2 is not None and rel_v2.parent_release_id is None
    assert rel_v3 is not None and rel_v3.parent_release_id == 2

    # Auto-seeded alpha_ml must have its own v1 release and clean draft
    ml_rel = repo.get_active_release(strategy_key="alpha_ml")
    assert ml_rel.version_tag == "v1"
    assert ml_rel.strategy_key == "alpha_ml"
    assert ml_rel.strategy_json["scoring_mode"] == "alpha_ml"

    # Re-opening DB must be completely idempotent
    db2 = QuantDB(db_path)
    assert db2.get_schema_version() == LATEST_SCHEMA_VERSION
    assert ReleaseRepository(db2).get_active_release_id() == 3


def test_cross_strategy_config_draft_release_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "iso.db"
    cfg = load_config()
    db = QuantDB(db_path)
    _seed_watchlist(db)
    repo = ReleaseRepository(db)
    pit_v1 = repo.bootstrap_initial_release()
    assert pit_v1.strategy_key == "alpha_static_pit"
    assert pit_v1.version_tag == "v1"

    # Edit alpha_ml draft independently
    ml_draft = repo.get_draft(strategy_key="alpha_ml")
    assert ml_draft.strategy_key == "alpha_ml"
    ml_strat = dict(ml_draft.strategy_json, enter_rank_top_k=7)
    ml_univ = [u for u in ml_draft.resolved_universe_json if u["code"] != "SZ000858"]
    ml_draft2 = repo.save_draft(
        ml_draft.model_copy(update={"strategy_json": ml_strat, "resolved_universe_json": ml_univ}),
        expected_revision=ml_draft.revision,
    )

    # Simulate stale scoring_mode written directly into config_drafts; publish_draft must normalize & sync it back
    with db.transaction() as conn:
        stale_strat = dict(ml_draft2.strategy_json, scoring_mode="alpha_static_pit")
        conn.execute(
            "UPDATE config_drafts SET strategy_json = ? WHERE draft_id = ?",
            (json.dumps(stale_strat, ensure_ascii=False), ml_draft2.draft_id),
        )

    # Publishing alpha_ml v2 must NOT affect alpha_static_pit or global active strategy
    ml_v2 = repo.publish_draft(
        note="ML 策略独立调参",
        expected_revision=ml_draft2.revision,
        strategy_key="alpha_ml",
    )
    assert ml_v2.strategy_key == "alpha_ml"
    assert ml_v2.version_tag == "v2"
    assert ml_v2.strategy_json["scoring_mode"] == "alpha_ml"
    assert ml_v2.strategy_json["enter_rank_top_k"] == 7
    assert len(ml_v2.resolved_universe_json) == 2
    assert repo.compute_draft_diff(repo.get_draft(strategy_key="alpha_ml"), ml_v2) == []

    assert repo.get_active_strategy_key() == "alpha_static_pit"
    assert repo.get_active_release().release_id == pit_v1.release_id
    assert len(repo.get_active_release(strategy_key="alpha_static_pit").resolved_universe_json) == 3

    # Switch global production strategy to alpha_ml
    switched = repo.set_active_strategy("alpha_ml", note="切换 ML 上线")
    assert switched.release_id == ml_v2.release_id
    assert repo.get_active_strategy_key() == "alpha_ml"
    assert repo.get_active_release_id() == ml_v2.release_id

    svc = QuantService.for_release(db=db, infra_config=cfg)
    assert svc.strategy_key == "alpha_ml"
    assert svc.config.strategy.scoring_mode == "alpha_ml"
    assert svc.config.strategy.enter_rank_top_k == 7

    # Rollback alpha_ml to v1 updates global active release too (since alpha_ml is global active)
    ml_v1_id = [r for r in repo.list_releases(strategy_key="alpha_ml") if r.version_tag == "v1"][0].release_id
    rb = repo.rollback_to_release(ml_v1_id, note="ML 回退 v1")
    assert rb.release_id == ml_v1_id
    assert repo.get_active_release_id() == ml_v1_id
    assert repo.get_active_release_id(strategy_key="alpha_static_pit") == pit_v1.release_id

    audit_actions = [a.action for a in repo.list_audit_log()]
    assert "switch_strategy" in audit_actions
    assert "rollback" in audit_actions


def test_admin_api_multi_strategy_contracts(tmp_path: Path) -> None:
    db_path = tmp_path / "api_iso.db"
    ops_db_path = tmp_path / "ops.db"
    cfg = load_config()
    db = QuantDB(db_path)
    _seed_watchlist(db)
    ReleaseRepository(db).bootstrap_initial_release()

    app = create_app(db_path=db_path, ops_db_path=ops_db_path, infra_config=cfg)
    client = TestClient(app)

    # 1. List strategies materializes all registered strategies
    r_strats = client.get("/api/admin/strategies")
    assert r_strats.status_code == 200
    lines = r_strats.json()
    keys = {s["strategy_key"] for s in lines}
    assert {"alpha_static_pit", "alpha_ml"}.issubset(keys)
    assert "alpha_static" not in keys
    assert lines[0]["strategy_key"] == "alpha_static_pit"
    assert lines[0]["is_active_strategy"] is True

    # 2. Edit alpha_ml draft only -> zero diff on alpha_static_pit
    ml_draft = client.get("/api/admin/draft", params={"strategy_key": "alpha_ml"}).json()
    assert ml_draft["strategy_key"] == "alpha_ml"
    ml_strat = dict(ml_draft["strategy_json"], enter_rank_top_k=6)
    r_put = client.put(
        "/api/admin/draft",
        params={"strategy_key": "alpha_ml"},
        json={"expected_revision": ml_draft["revision"], "strategy_json": ml_strat},
    )
    assert r_put.status_code == 200
    assert client.get("/api/admin/draft/diff", params={"strategy_key": "alpha_ml"}).json()["total_changes"] >= 1
    assert client.get("/api/admin/draft/diff", params={"strategy_key": "alpha_static_pit"}).json()["total_changes"] == 0

    # 3. Publish alpha_ml v2 without switching global active strategy
    r_pub = client.post(
        "/api/admin/releases/publish",
        params={"strategy_key": "alpha_ml"},
        json={"note": "发布 ML v2", "expected_revision": r_put.json()["revision"]},
    )
    assert r_pub.status_code == 200
    ml_v2 = r_pub.json()
    assert ml_v2["strategy_key"] == "alpha_ml"
    assert ml_v2["version_tag"] == "v2"
    assert client.get("/api/admin/health").json()["active_strategy_key"] == "alpha_static_pit"

    # 4. Switch production strategy to alpha_ml
    r_act = client.post(
        "/api/admin/strategies/alpha_ml/activate",
        json={"note": "启用 ML 生产"},
    )
    assert r_act.status_code == 200
    assert r_act.json()["release_id"] == ml_v2["release_id"]
    health = client.get("/api/admin/health").json()
    assert health["active_strategy_key"] == "alpha_ml"
    assert health["active_release"]["release_id"] == ml_v2["release_id"]

    # 5. Unknown strategy_key on /draft/universe/* endpoints must cleanly return 404 (not 500)
    for path, payload in (
        ("/api/admin/draft/universe/add", {"code": "601318", "expected_revision": 1}),
        ("/api/admin/draft/universe/remove", {"code": "600519", "expected_revision": 1}),
        ("/api/admin/draft/universe/toggle-regime", {"code": "600519", "expected_revision": 1}),
        ("/api/admin/draft/universe/decouple-etfs", {"keep_defensive_only": True, "expected_revision": 1}),
    ):
        resp = client.post(path, params={"strategy_key": "nonexistent_model"}, json=payload)
        assert resp.status_code == 404, f"{path} returned {resp.status_code}: {resp.text}"


def test_delete_strategy_line_persists_without_auto_reseeding(tmp_path: Path) -> None:
    import pytest

    db = QuantDB(tmp_path / "delete_line.db")
    _seed_watchlist(db)
    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()
    repo.ensure_strategy_line("etf_rotation")
    repo.set_active_strategy("etf_rotation", note="switch to etf")

    # Cannot delete active strategy
    with pytest.raises(ValueError, match="无法删除当前线上生产策略"):
        repo.delete_strategy_line("etf_rotation")

    res = repo.delete_strategy_line("alpha_static_pit")
    assert res["releases_deleted"] >= 1
    repo.delete_strategy_line("alpha_ml")

    lines = repo.list_strategy_lines(ensure_registered=True)
    keys = [line.strategy_key for line in lines]
    assert keys == ["etf_rotation"]
    assert "alpha_static_pit" in repo.get_deleted_strategy_keys()
    assert "alpha_ml" in repo.get_deleted_strategy_keys()
