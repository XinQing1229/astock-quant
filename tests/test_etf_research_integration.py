"""ETF 轮动策略草稿/发布配置闭环与主研究回测系统接入端到端测试。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import AppConfig, FeeConfig, export_config_json_schema
from astock_quant.models import AssetType, DailyBar, InstrumentMeta
from astock_quant.service import QuantService
from astock_quant.services.etf_research_adapter import build_etf_config_from_app_config
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository, ReleaseValidationError


def _seed_synthetic_etf_db(db_path: Path, n_days: int = 380) -> QuantDB:
    db = QuantDB(db_path)
    dates = pd.bdate_range("2022-01-04", periods=n_days)
    rng = np.random.default_rng(42)
    codes_drift = {
        "SH510880": (3.0, 0.0005, 0.009),
        "SH513500": (1.8, 0.0006, 0.011),
        "SZ159655": (1.5, 0.0006, 0.011),
        "SH518880": (4.5, 0.0004, 0.008),
        "SH510300": (4.0, 0.0002, 0.013),
        "SZ159915": (2.2, 0.0003, 0.017),
        "SH512100": (2.5, 0.0003, 0.016),
        "SH588000": (1.1, 0.0004, 0.019),
        "SH513100": (1.4, 0.0007, 0.015),
        "SZ159941": (1.2, 0.0007, 0.015),
        "SH513180": (0.7, 0.0002, 0.020),
        "SH513010": (0.75, 0.0002, 0.019),
    }

    with db.transaction():
        for code, (p0, mu, sig) in codes_drift.items():
            db.upsert_instrument(
                InstrumentMeta(
                    code=code,
                    name=f"ETF_{code}",
                    asset_type=AssetType.ETF,
                    limit_pct=0.10,
                )
            )
            rets = rng.normal(mu, sig, size=n_days)
            closes = p0 * np.cumprod(1.0 + rets)
            bars: list[DailyBar] = []
            for dt, cl in zip(dates, closes):
                op = float(cl * (1.0 + rng.normal(0.0, 0.002)))
                hi = max(op, float(cl)) * 1.005
                lo = min(op, float(cl)) * 0.995
                vol = 5_000_000.0
                bars.append(
                    DailyBar(
                        code=code,
                        trade_date=dt.strftime("%Y-%m-%d"),
                        raw_open=round(op, 4),
                        raw_high=round(hi, 4),
                        raw_low=round(lo, 4),
                        raw_close=round(float(cl), 4),
                        adj_open=round(op, 4),
                        adj_high=round(hi, 4),
                        adj_low=round(lo, 4),
                        adj_close=round(float(cl), 4),
                        volume=vol,
                        amount=vol * float(cl),
                        adj_factor=1.0,
                        source="synthetic",
                    )
                )
            db.upsert_bars(bars)
    return db


def test_build_etf_config_from_app_config_and_overrides() -> None:
    app_cfg = AppConfig()
    app_cfg.strategy.etf_core_weight = 0.70
    app_cfg.strategy.etf_satellite_weight = 0.30
    app_cfg.strategy.etf_core_max_asset_weight = 0.50
    app_cfg.strategy.etf_satellite_top_k = 3
    app_cfg.strategy.etf_slippage_rate = 0.0006

    etf_cfg = build_etf_config_from_app_config(app_cfg)
    assert etf_cfg.portfolio.core_weight == pytest.approx(0.70)
    assert etf_cfg.portfolio.satellite_weight == pytest.approx(0.30)
    assert etf_cfg.core.max_asset_weight == pytest.approx(0.50)
    assert etf_cfg.satellite.top_k == 3
    assert etf_cfg.execution.slippage_rate == pytest.approx(0.0006)

    ov_cfg = build_etf_config_from_app_config(
        app_cfg,
        overrides={"core_weight": 0.80, "allocation_mode": "static"},
    )
    assert ov_cfg.portfolio.core_weight == pytest.approx(0.80)
    assert ov_cfg.portfolio.satellite_weight == pytest.approx(0.20)
    assert ov_cfg.core.enabled is True
    assert ov_cfg.satellite.enabled is True

    pure_core = build_etf_config_from_app_config(
        app_cfg,
        overrides={"core_weight": 1.0, "satellite_weight": 0.0},
    )
    assert pure_core.core.enabled is True
    assert pure_core.satellite.enabled is False


def test_etf_schema_export_and_release_draft_publish_loop(tmp_path: Path) -> None:
    schema = export_config_json_schema()
    assert "etf_rotation" in schema["ui_schema"]
    etf_fields = {
        f for g in schema["ui_schema"]["etf_rotation"]["groups"] for f in g["fields"]
    }
    assert {"etf_core_weight", "etf_satellite_weight", "etf_allocation_mode"}.issubset(etf_fields)

    db = _seed_synthetic_etf_db(tmp_path / "etf_rel.db", n_days=120)
    repo = ReleaseRepository(db)
    app_cfg = AppConfig()
    app_cfg.database.path = str(db.db_path)
    repo.bootstrap_initial_release()
    repo.ensure_strategy_line("etf_rotation")

    draft = repo.get_draft(strategy_key="etf_rotation")
    assert draft.strategy_json["etf_core_weight"] == pytest.approx(0.75)
    assert draft.strategy_json["etf_satellite_weight"] == pytest.approx(0.25)

    # Zero-sum Core+Sat should be rejected on publish validation
    bad_strat = dict(draft.strategy_json)
    bad_strat["etf_core_weight"] = 0.0
    bad_strat["etf_satellite_weight"] = 0.0
    saved_bad = repo.save_draft(
        draft.model_copy(update={"strategy_json": bad_strat}),
        expected_revision=draft.revision,
    )
    with pytest.raises(ReleaseValidationError):
        repo.publish_draft(
            note="bad weights",
            expected_revision=saved_bad.revision,
            strategy_key="etf_rotation",
        )

    # Valid 70/30 update -> publish -> QuantService.for_release reflects 70/30
    draft2 = repo.get_draft(strategy_key="etf_rotation")
    good_strat = dict(draft2.strategy_json)
    good_strat["etf_core_weight"] = 0.70
    good_strat["etf_satellite_weight"] = 0.30
    saved_good = repo.save_draft(
        draft2.model_copy(update={"strategy_json": good_strat}),
        expected_revision=draft2.revision,
    )
    rel = repo.publish_draft(
        note="switch to 70/30",
        expected_revision=saved_good.revision,
        strategy_key="etf_rotation",
    )
    svc = QuantService.for_release(db, app_cfg, release_id=rel.release_id)
    etf_cfg = build_etf_config_from_app_config(svc.config, db_path=str(db.db_path))
    assert etf_cfg.portfolio.core_weight == pytest.approx(0.70)
    assert etf_cfg.portfolio.satellite_weight == pytest.approx(0.30)


def test_etf_research_backtest_compare_sweep_walkforward_and_save(tmp_path: Path) -> None:
    db = _seed_synthetic_etf_db(tmp_path / "etf_research.db", n_days=380)
    cfg = AppConfig()
    cfg.database.path = str(db.db_path)
    cfg.strategy.scoring_mode = "etf_rotation"
    svc = QuantService(config=cfg, db=db)

    # 1) Backtest + 10bps stress + 8-gate + experiment persistence
    bt = svc.run_backtest(
        start_date="2022-06-01",
        end_date="2023-06-15",
        scoring_mode="etf_rotation",
        etf_overrides={"core_weight": 0.70, "satellite_weight": 0.30},
    )
    assert bt.scoring_mode == "etf_rotation"
    assert len(bt.equity_curve) > 100
    assert all(pt["drawdown"] <= 0.0 for pt in bt.equity_curve)
    assert bt.etf_gate is not None
    assert bt.etf_gate["total_count"] >= 7
    assert bt.etf_summary is not None
    assert bt.etf_summary["config"]["core_weight"] == pytest.approx(0.70)
    assert len(bt.stress_scenarios) == 2

    exp = svc.save_experiment(bt, tag="etf_70_30_unit")
    assert exp.scoring_mode == "etf_rotation"
    assert exp.params["core_weight"] == pytest.approx(0.70)
    assert "etf_gate_score" in exp.params

    # 2) 4-variant execution & cost stress comparison
    gap = svc.compare_execution_modes(
        start_date="2022-06-01",
        end_date="2023-06-15",
        scoring_mode="etf_rotation",
    )
    assert len(gap.rows) == 4
    assert "10bps" in gap.summary

    # 3) Sweep / ablation preset
    rows = svc.run_sensitivity_check(
        start_date="2022-06-01",
        end_date="2023-06-15",
        scoring_mode="etf_rotation",
        sweep_preset="core_cap",
    )
    assert len(rows) == 6
    assert all("gate_score" in r and "etf_overrides" in r for r in rows)

    # 4) Walk-forward rolling validation
    wf = svc.run_walk_forward(
        start_date="2022-04-01",
        end_date="2023-06-15",
        train_days=120,
        test_days=60,
        step_days=60,
        scoring_mode="etf_rotation",
    )
    assert wf.scoring_mode == "etf_rotation"
    assert len(wf.windows) >= 2
    assert len(wf.stitched_equity_curve) > 50


def test_etf_release_yaml_snapshot_and_engine_version_isolation(tmp_path: Path) -> None:
    """Two paper accounts locked to v1.6 vs v1.7 releases remain 100% isolated in pools, core assets, fallbacks & engine dispatch."""
    import yaml

    from etf_quant.config import load_etf_config
    from etf_quant.engines import (
        ETF_ENGINE_REGISTRY,
        DualEngineCombiner,
        EwmaYzDualEngineCombiner,
        create_etf_combiner,
        register_etf_engine,
    )

    class _MockV17Combiner(DualEngineCombiner):
        engine_tag = "v1.7-test"

    register_etf_engine("v1.7-test", overwrite=True)(_MockV17Combiner)
    try:
        db = _seed_synthetic_etf_db(tmp_path / "etf_ver_iso.db", n_days=120)
        app_cfg = AppConfig()
        app_cfg.database.path = str(db.db_path)
        repo = ReleaseRepository(db)
        repo.bootstrap_initial_release()
        rel_v16 = repo.ensure_strategy_line("etf_rotation")
        assert rel_v16 is not None
        assert rel_v16.strategy_json["etf_engine_version"] == "v1.7"
        assert isinstance(rel_v16.strategy_json["etf_config_snapshot"], dict)

        # Build a mutated v1.7 YAML with different core overseas asset, custom pool, fallback, and engine_version
        v17_raw = load_etf_config().model_dump(mode="json")
        v17_raw["meta"]["version"] = "1.7.0-test"
        v17_raw["meta"]["engine_version"] = "v1.7-test"
        v17_raw["core"]["overseas_code"] = "SH513100"
        v17_raw["pools"]["P5_v17_custom"] = ["SH510300", "SZ159915", "SH588000"]
        v17_raw["satellite"]["pool_name"] = "P5_v17_custom"
        v17_raw["instruments"]["SH513100"]["fallback"] = "SH513180"
        v17_yaml = tmp_path / "etf_v17.yaml"
        v17_yaml.write_text(yaml.safe_dump(v17_raw, allow_unicode=True), encoding="utf-8")

        draft_v17 = repo.sync_etf_yaml_to_draft(
            strategy_key="etf_rotation",
            yaml_path=v17_yaml,
        )
        rel_v17 = repo.publish_draft(
            note="发布 v1.7-test 独立池与引擎",
            expected_revision=draft_v17.revision,
            strategy_key="etf_rotation",
        )
        assert rel_v17.strategy_json["etf_engine_version"] == "v1.7-test"

        # Bind two paper accounts to distinct releases
        db.create_paper_account(
            account="paper_v16",
            label="模拟盘 v1.6",
            initial_capital=100000.0,
            fees=FeeConfig(),
            strategy_key="etf_rotation",
            release_id=rel_v16.release_id,
        )
        db.create_paper_account(
            account="paper_v17",
            label="模拟盘 v1.7",
            initial_capital=100000.0,
            fees=FeeConfig(),
            strategy_key="etf_rotation",
            release_id=rel_v17.release_id,
        )

        svc_v16 = QuantService.for_account(db, app_cfg, account="paper_v16")
        svc_v17 = QuantService.for_account(db, app_cfg, account="paper_v17")
        cfg_v16 = build_etf_config_from_app_config(svc_v16.config, db_path=str(db.db_path))
        cfg_v17 = build_etf_config_from_app_config(svc_v17.config, db_path=str(db.db_path))

        # Base release account stays frozen on original snapshot (v1.7 production combiner)
        assert cfg_v16.core.overseas_code == "SH513500"
        assert cfg_v16.satellite.pool_name == "P3_cross_equity"
        assert cfg_v16.fallback_code("SH513100") == "SZ159941"
        assert cfg_v16.fallback_code("SH513500") == "SZ159655"
        assert type(create_etf_combiner(cfg_v16)) is EwmaYzDualEngineCombiner

        # v1.7 account runs new YAML snapshot + v1.7-test combiner subclass
        assert cfg_v17.core.overseas_code == "SH513100"
        assert cfg_v17.satellite.pool_name == "P5_v17_custom"
        assert cfg_v17.satellite_pool_codes() == ["SH510300", "SZ159915", "SH588000"]
        assert cfg_v17.fallback_code("SH513100") == "SH513180"
        assert type(create_etf_combiner(cfg_v17)) is _MockV17Combiner

        # Unknown engine_version must be rejected on publish validation
        cur_draft = repo.get_draft(strategy_key="etf_rotation")
        bad_strat = dict(cur_draft.strategy_json, etf_engine_version="v9.9")
        saved_bad = repo.save_draft(
            cur_draft.model_copy(update={"strategy_json": bad_strat}),
            expected_revision=cur_draft.revision,
        )
        with pytest.raises(ReleaseValidationError, match="etf_engine_version"):
            repo.publish_draft(
                note="bad engine version",
                expected_revision=saved_bad.revision,
                strategy_key="etf_rotation",
            )
    finally:
        ETF_ENGINE_REGISTRY.pop("v1.7-test", None)


def test_strategy_labels_decoupled_and_unpinned_paper_follows_new_release(tmp_path):
    """Strategy display names stay version-free, and unpinned paper accounts auto-follow new releases."""
    import re

    from astock_quant.config import AppConfig, FeeConfig
    from astock_quant.service import QuantService
    from astock_quant.storage.db import QuantDB
    from astock_quant.storage.releases import ReleaseRepository
    from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
    from astock_quant.strategy.plugin import get_strategy_plugin

    plugin = get_strategy_plugin("etf_rotation")
    spec = ALPHA_MODEL_REGISTRY.get_spec("etf_rotation")
    assert not re.search(r"v\d+\.\d+", plugin.display_name, re.IGNORECASE)
    assert not re.search(r"v\d+\.\d+", spec.label, re.IGNORECASE)

    db = QuantDB(tmp_path / "follow_latest.db")
    app_cfg = AppConfig()
    app_cfg.database.path = str(db.db_path)
    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()
    rel_1 = repo.get_active_release(strategy_key="etf_rotation")

    db.ensure_account(
        account="paper",
        label="ETF轮动模拟盘",
        initial_capital=100000.0,
        fees=FeeConfig(),
        strategy_key="etf_rotation",
        release_id=None,
    )
    svc = QuantService.for_account(db, app_cfg, account="paper")
    meta_before = next(m for m in svc.list_account_metas() if m.account == "paper")
    assert meta_before.label == "ETF轮动模拟盘"
    assert meta_before.release_id is None
    assert meta_before.resolved_release_id == rel_1.release_id
    assert meta_before.resolved_version_tag == rel_1.version_tag

    draft = repo.get_draft(strategy_key="etf_rotation")
    rel_2 = repo.publish_draft(
        note="test follow-latest upgrade",
        expected_revision=draft.revision,
        strategy_key="etf_rotation",
    )
    assert rel_2.release_id != rel_1.release_id
    assert rel_2.version_tag != rel_1.version_tag

    meta_after = next(m for m in svc.list_account_metas() if m.account == "paper")
    assert meta_after.label == "ETF轮动模拟盘"
    assert meta_after.release_id is None
    assert meta_after.resolved_release_id == rel_2.release_id
    assert meta_after.resolved_version_tag == rel_2.version_tag

