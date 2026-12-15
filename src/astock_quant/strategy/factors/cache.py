"""Single-factor disk ExpressionCache keyed by `(factor_name, params, universe, bars_revision)`.

Inspired by Qlib's `ExpressionCache`, avoids recomputing unchanged factor panels across
walk-forward splits and ablation runs while automatically invalidating via `bars_repo.get_bars_revision()`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from astock_quant.config import PROJECT_ROOT


@dataclass(frozen=True)
class FactorCacheKey:
    factor_name: str
    params_hash: str
    universe_hash: str
    bars_revision: int
    adj_method: str = "multiplicative_ca"

    def digest(self) -> str:
        raw = json.dumps(
            {
                "factor_name": self.factor_name,
                "params_hash": self.params_hash,
                "universe_hash": self.universe_hash,
                "bars_revision": int(self.bars_revision),
                "adj_method": self.adj_method,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class FactorExpressionCache:
    """Safe compressed `.npz` (`float32`, `allow_pickle=False`) disk cache for factor panels."""

    def __init__(self, cache_dir: str | Path = "data/cache/factors", max_entries: int = 512) -> None:
        p = Path(cache_dir)
        self.cache_dir = p if p.is_absolute() else (PROJECT_ROOT / p)
        self.max_entries = max(16, int(max_entries))

    def _entry_path(self, key: FactorCacheKey) -> Path:
        safe_name = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in key.factor_name)
        return self.cache_dir / f"{safe_name}_rev{key.bars_revision}_{key.digest()}.npz"

    def load(self, key: FactorCacheKey) -> np.ndarray | None:
        path = self._entry_path(key)
        if not path.is_file():
            return None
        try:
            with np.load(path, allow_pickle=False) as data:
                return np.array(data["panel"], dtype=np.float32, copy=True)
        except Exception:
            return None

    def save(self, key: FactorCacheKey, panel: np.ndarray) -> Path:
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._entry_path(key)
        np.savez_compressed(path, panel=np.asarray(panel, dtype=np.float32))
        self._evict_if_needed()
        return path

    def get_or_compute(self, key: FactorCacheKey, compute_fn: Callable[[], np.ndarray]) -> np.ndarray:
        cached = self.load(key)
        if cached is not None:
            return cached
        panel = np.asarray(compute_fn(), dtype=np.float32)
        self.save(key, panel)
        return panel

    def prune_stale(self, current_bars_revision: int) -> int:
        if not self.cache_dir.is_dir():
            return 0
        removed = 0
        marker = f"_rev{int(current_bars_revision)}_"
        for path in self.cache_dir.glob("*.npz"):
            if marker not in path.name:
                try:
                    path.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        return removed

    def _evict_if_needed(self) -> None:
        if not self.cache_dir.is_dir():
            return
        files = sorted(self.cache_dir.glob("*.npz"), key=lambda p: p.stat().st_mtime)
        excess = len(files) - self.max_entries
        for p in files[: max(0, excess)]:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
