"""SignalRecordStore & two-layer (Signal vs Execution/Risk) attribution.

Combines Qlib's `SignalRecord` caching (decoupling upstream factor/ML scoring from
downstream portfolio sweeps) with Lean's `InsightScore` two-layer attribution.
Uses safe compressed `.npz` + JSON metadata (never pickle) keyed by `bars_revision`.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from astock_quant.config import PROJECT_ROOT
from astock_quant.models import SignalInsight


@dataclass(frozen=True)
class SignalArtifactKey:
    scoring_mode: str
    bars_revision: int
    pit_fingerprint: str
    factor_config_hash: str
    model_config_hash: str = ""

    def digest(self) -> str:
        raw = json.dumps(
            {
                "scoring_mode": self.scoring_mode,
                "bars_revision": int(self.bars_revision),
                "pit_fingerprint": self.pit_fingerprint,
                "factor_config_hash": self.factor_config_hash,
                "model_config_hash": self.model_config_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class SignalRecordPayload:
    dates: list[str]
    codes: list[str]
    pred_z: np.ndarray
    metadata: dict[str, Any]


class SignalRecordStore:
    """Disk-backed signal artifact cache keyed by `SignalArtifactKey` (bars_revision-aware)."""

    def __init__(self, cache_dir: str | Path = "data/cache/signals") -> None:
        p = Path(cache_dir)
        self.cache_dir = p if p.is_absolute() else (PROJECT_ROOT / p)

    def _artifact_paths(self, key: SignalArtifactKey) -> tuple[Path, Path]:
        token = f"{key.scoring_mode}_rev{key.bars_revision}_{key.digest()}"
        return self.cache_dir / f"{token}.npz", self.cache_dir / f"{token}.json"

    def save(self, key: SignalArtifactKey, payload: SignalRecordPayload) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        npz_path, meta_path = self._artifact_paths(key)
        np.savez_compressed(npz_path, pred_z=np.asarray(payload.pred_z, dtype=np.float64))
        meta = {
            "scoring_mode": key.scoring_mode,
            "bars_revision": int(key.bars_revision),
            "pit_fingerprint": key.pit_fingerprint,
            "factor_config_hash": key.factor_config_hash,
            "model_config_hash": key.model_config_hash,
            "dates": list(payload.dates),
            "codes": list(payload.codes),
            "metadata": dict(payload.metadata or {}),
        }
        meta_path.write_text(json.dumps(meta, ensure_ascii=False, sort_keys=True), encoding="utf-8")
        return npz_path

    def load(self, key: SignalArtifactKey) -> SignalRecordPayload | None:
        npz_path, meta_path = self._artifact_paths(key)
        if not (npz_path.is_file() and meta_path.is_file()):
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if int(meta.get("bars_revision", -1)) != int(key.bars_revision):
                return None
            with np.load(npz_path, allow_pickle=False) as data:
                pred_z = np.array(data["pred_z"], dtype=np.float64, copy=True)
            return SignalRecordPayload(
                dates=[str(d) for d in meta.get("dates", [])],
                codes=[str(c) for c in meta.get("codes", [])],
                pred_z=pred_z,
                metadata=dict(meta.get("metadata", {})),
            )
        except Exception:
            return None

    def prune_stale(self, current_bars_revision: int) -> int:
        """Delete cached signal artifacts from older `bars_revision` snapshots."""
        if not self.cache_dir.is_dir():
            return 0
        removed = 0
        for meta_path in self.cache_dir.glob("*.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if int(meta.get("bars_revision", -1)) < int(current_bars_revision):
                    npz_path = meta_path.with_suffix(".npz")
                    meta_path.unlink(missing_ok=True)
                    npz_path.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                continue
        return removed


class TwoLayerAttributionReport(BaseModel):
    """Decomposes strategy outcome into frictionless Signal Layer vs Execution/Risk Layer."""

    insight_count: int = 0
    evaluated_count: int = 0
    signal_mean_return_bps: float = 0.0
    signal_direction_hit_rate: float = 0.0
    signal_rank_ic_mean: float = 0.0
    realized_portfolio_return_bps: float = 0.0
    implementation_gap_bps: float = 0.0
    gate_block_impact_bps: float = 0.0
    constraint_impact_bps: float = 0.0
    slippage_and_fee_impact_bps: float = 0.0
    unexplained_residual_bps: float = 0.0
    by_engine: dict[str, dict[str, float]] = Field(default_factory=dict)


def compute_two_layer_signal_attribution(
    insights: list[SignalInsight],
    forward_returns: dict[tuple[str, str], float],
    *,
    realized_portfolio_return_bps: float = 0.0,
    gate_block_impact_bps: float = 0.0,
    constraint_impact_bps: float = 0.0,
    slippage_and_fee_impact_bps: float = 0.0,
) -> TwoLayerAttributionReport:
    """Compute frictionless signal-layer quality vs realized execution/risk drag in bps.

    `forward_returns` maps `(as_of_date, code) -> realized forward return` (decimal, e.g. 0.02 = +200 bps).
    """
    if not insights:
        return TwoLayerAttributionReport(
            realized_portfolio_return_bps=realized_portfolio_return_bps,
            gate_block_impact_bps=gate_block_impact_bps,
            constraint_impact_bps=constraint_impact_bps,
            slippage_and_fee_impact_bps=slippage_and_fee_impact_bps,
        )

    weighted_rets: list[float] = []
    weights: list[float] = []
    hits = 0
    active_dir_count = 0
    by_date_scores: dict[str, list[tuple[float, float]]] = {}
    by_engine_rets: dict[str, list[float]] = {}

    for ins in insights:
        fwd = forward_returns.get((ins.as_of_date, ins.code))
        if fwd is None or not np.isfinite(fwd):
            continue
        dir_ret = float(ins.direction) * float(fwd)
        w = max(0.0, float(ins.confidence))
        weighted_rets.append(dir_ret)
        weights.append(w if w > 0.0 else 1.0)
        if ins.direction != 0:
            active_dir_count += 1
            if (ins.direction > 0 and fwd > 0) or (ins.direction < 0 and fwd < 0):
                hits += 1
        by_date_scores.setdefault(ins.as_of_date, []).append((float(ins.score), float(fwd)))
        by_engine_rets.setdefault(ins.source_engine, []).append(dir_ret * 1e4)

    if not weighted_rets:
        return TwoLayerAttributionReport(
            insight_count=len(insights),
            realized_portfolio_return_bps=realized_portfolio_return_bps,
        )

    w_arr = np.asarray(weights, dtype=np.float64)
    r_arr = np.asarray(weighted_rets, dtype=np.float64)
    ideal_bps = float(np.sum(w_arr * r_arr) / np.sum(w_arr) * 1e4)
    hit_rate = (hits / active_dir_count) if active_dir_count > 0 else 0.0

    rank_ics: list[float] = []
    for pairs in by_date_scores.values():
        if len(pairs) < 3:
            continue
        s = pd.Series([p[0] for p in pairs])
        y = pd.Series([p[1] for p in pairs])
        ic = s.corr(y, method="spearman")
        if pd.notna(ic) and np.isfinite(ic):
            rank_ics.append(float(ic))
    rank_ic_mean = float(np.mean(rank_ics)) if rank_ics else 0.0

    impl_gap = realized_portfolio_return_bps - ideal_bps
    explained = gate_block_impact_bps + constraint_impact_bps + slippage_and_fee_impact_bps
    residual = impl_gap - explained

    by_engine_summary = {
        eng: {
            "count": float(len(vals)),
            "mean_return_bps": round(float(np.mean(vals)), 3),
        }
        for eng, vals in by_engine_rets.items()
    }

    return TwoLayerAttributionReport(
        insight_count=len(insights),
        evaluated_count=len(weighted_rets),
        signal_mean_return_bps=round(ideal_bps, 3),
        signal_direction_hit_rate=round(hit_rate, 4),
        signal_rank_ic_mean=round(rank_ic_mean, 4),
        realized_portfolio_return_bps=round(realized_portfolio_return_bps, 3),
        implementation_gap_bps=round(impl_gap, 3),
        gate_block_impact_bps=round(gate_block_impact_bps, 3),
        constraint_impact_bps=round(constraint_impact_bps, 3),
        slippage_and_fee_impact_bps=round(slippage_and_fee_impact_bps, 3),
        unexplained_residual_bps=round(residual, 3),
        by_engine=by_engine_summary,
    )
