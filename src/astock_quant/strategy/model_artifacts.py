"""Model Artifact lifecycle manager for rolling `alpha_ml` weight snapshots.

Inspired by Qlib `OnlineManager`: decouples immutable `config_releases` (code + hyperparams)
from periodic rolling-retrain weight snapshots, enforcing OOS ICIR quality gates and automatic
fallback to the last known good artifact if a retrain degrades or fails.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from astock_quant.config import PROJECT_ROOT


class ModelArtifactMeta(BaseModel):
    artifact_id: str
    release_id: int
    as_of_date: str
    train_start: str
    train_end: str
    val_icir: float
    min_icir_gate: float = 0.0
    passed_gate: bool = True
    active: bool = False
    weights_relpath: str = ""
    feature_importance: dict[str, float] = Field(default_factory=dict)
    created_at: str = ""
    note: str = ""


class ModelArtifactStore:
    """JSON manifest + JSON/NPZ weight storage with atomic gate-checked promotion & rollback."""

    def __init__(self, store_dir: str | Path = "data/cache/model_artifacts") -> None:
        p = Path(store_dir)
        self.store_dir = p if p.is_absolute() else (PROJECT_ROOT / p)
        self.manifest_path = self.store_dir / "manifest.json"

    def _load_manifest(self) -> list[ModelArtifactMeta]:
        if not self.manifest_path.is_file():
            return []
        try:
            raw = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            return [ModelArtifactMeta.model_validate(item) for item in raw]
        except Exception:
            return []

    def _save_manifest(self, items: list[ModelArtifactMeta]) -> None:
        self.store_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps([i.model_dump() for i in items], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.manifest_path)

    def register_and_maybe_promote(
        self,
        *,
        release_id: int,
        as_of_date: str,
        train_start: str,
        train_end: str,
        val_icir: float,
        weights_payload: dict[str, Any],
        min_icir_gate: float = 0.0,
        feature_importance: dict[str, float] | None = None,
        note: str = "",
    ) -> tuple[ModelArtifactMeta, bool]:
        """Persist a new model snapshot and promote it only if `val_icir >= min_icir_gate`.

        If the gate fails, the previously active artifact for `release_id` remains active.
        Returns `(artifact_meta, promoted)`.
        """
        self.store_dir.mkdir(parents=True, exist_ok=True)
        artifact_id = f"mdl_{release_id}_{as_of_date.replace('-', '')}_{uuid.uuid4().hex[:8]}"
        relpath = f"{artifact_id}.json"
        (self.store_dir / relpath).write_text(
            json.dumps(weights_payload, ensure_ascii=False, sort_keys=True),
            encoding="utf-8",
        )

        passed = float(val_icir) >= float(min_icir_gate)
        items = self._load_manifest()
        if passed:
            for item in items:
                if item.release_id == int(release_id):
                    item.active = False

        meta = ModelArtifactMeta(
            artifact_id=artifact_id,
            release_id=int(release_id),
            as_of_date=str(as_of_date),
            train_start=str(train_start),
            train_end=str(train_end),
            val_icir=float(val_icir),
            min_icir_gate=float(min_icir_gate),
            passed_gate=passed,
            active=passed,
            weights_relpath=relpath,
            feature_importance=dict(feature_importance or {}),
            created_at=datetime.now(timezone.utc).isoformat(),
            note=note or ("门禁通过并晋级生效" if passed else "未通过 ICIR 门禁，保留上一有效快照"),
        )
        items.append(meta)
        self._save_manifest(items)
        return meta, passed

    def get_active(self, release_id: int) -> tuple[ModelArtifactMeta, dict[str, Any]] | None:
        items = self._load_manifest()
        for item in reversed(items):
            if item.release_id == int(release_id) and item.active:
                w_path = self.store_dir / item.weights_relpath
                if w_path.is_file():
                    return item, json.loads(w_path.read_text(encoding="utf-8"))
        return None

    def list_artifacts(self, release_id: int | None = None) -> list[ModelArtifactMeta]:
        items = self._load_manifest()
        if release_id is None:
            return items
        return [i for i in items if i.release_id == int(release_id)]
