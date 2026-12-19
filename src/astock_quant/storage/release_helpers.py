from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from astock_quant.config import (
    AppConfig,
    StrategyConfig,
    UniverseConfig,
)

_VERSION_NUM_RE = re.compile(r"^v(\d+)$")


class MissingActiveReleaseError(RuntimeError):
    """Raised in Fail-Closed production paths when no active release is configured."""


class RevisionConflictError(RuntimeError):
    """Raised when optimistic lock expected_revision or expected_active_release_id mismatches."""


class ReleaseValidationError(ValueError):
    """Raised when a draft fails validation before publishing."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def compute_release_content_hash(
    strategy_json: dict[str, Any],
    profiles_json: dict[str, Any],
    universe_spec_json: dict[str, Any],
    resolved_universe_json: list[dict[str, Any]],
) -> str:
    """Compute deterministic SHA-256 hex digest over normalized release payload."""
    canonical = {
        "strategy": strategy_json,
        "profiles": profiles_json,
        "universe_spec": universe_spec_json,
        "resolved_universe": sorted(
            resolved_universe_json,
            key=lambda x: str(x.get("code", "")),
        ),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _flatten_dict(data: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(data, dict):
        for k in sorted(data.keys()):
            key_path = f"{prefix}.{k}" if prefix else str(k)
            val = data[k]
            if isinstance(val, dict):
                out.update(_flatten_dict(val, key_path))
            else:
                out[key_path] = val
    else:
        out[prefix] = data
    return out


def _get_registered_strategy_specs() -> list[tuple[str, str, dict[str, Any]]]:
    try:
        from astock_quant.strategy.bootstrap import bootstrap_strategies
        from astock_quant.strategy.models.base import ALPHA_MODEL_REGISTRY

        bootstrap_strategies()
        return [
            (spec.name, spec.label, dict(spec.default_overrides))
            for spec in ALPHA_MODEL_REGISTRY.list_specs()
        ]
    except Exception:
        return [
            ("alpha_static_pit", "PIT基本面静态 (alpha_static_pit)", {}),
            ("alpha_ml", "机器学习 (alpha_ml)", {}),
        ]


def _apply_model_overrides_to_payload(
    strategy_json: dict[str, Any],
    universe_spec_json: dict[str, Any],
    strategy_key: str,
    spec_overrides: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    strat_copy = json.loads(json.dumps(strategy_json))
    univ_copy = json.loads(json.dumps(universe_spec_json))
    merged_ov: dict[str, Any] = dict(spec_overrides or {})
    raw_model_ov = (strategy_json.get("model_overrides") or {}).get(strategy_key)
    if isinstance(raw_model_ov, dict):
        merged_ov.update(raw_model_ov)
    strat_fields = set(StrategyConfig.model_fields.keys())
    univ_fields = set(UniverseConfig.model_fields.keys())
    for k, v in merged_ov.items():
        if k in strat_copy or k in strat_fields:
            strat_copy[k] = v
        elif k in univ_copy or k in univ_fields:
            univ_copy[k] = v
    strat_copy["scoring_mode"] = strategy_key
    strat_copy["model_overrides"] = {}
    return strat_copy, univ_copy


def _build_frozen_etf_snapshot(
    strat_payload: dict[str, Any],
    *,
    refresh_from_yaml: bool = False,
    yaml_path: str | Path | None = None,
) -> dict[str, Any]:
    """Freeze full EtfStrategyConfig (core assets, pools, instruments/fallbacks, etc.) synced with scalar strategy_json."""
    from astock_quant.services.etf_research_adapter import build_etf_config_from_app_config
    from etf_quant.config import EtfStrategyConfig, load_etf_config

    existing_snap = strat_payload.get("etf_config_snapshot")
    if refresh_from_yaml or not (isinstance(existing_snap, dict) and existing_snap):
        base_cfg = load_etf_config(yaml_path)
        base_snap = base_cfg.model_dump(mode="json")
    else:
        base_cfg = EtfStrategyConfig.model_validate(existing_snap)
        base_snap = base_cfg.model_dump(mode="json")

    tmp_strat = dict(strat_payload)
    tmp_strat["etf_config_snapshot"] = base_snap
    app_cfg = AppConfig(strategy=StrategyConfig.model_validate(tmp_strat))
    merged_cfg = build_etf_config_from_app_config(app_cfg, db_path="data/quant.db")
    return merged_cfg.model_dump(mode="json")
