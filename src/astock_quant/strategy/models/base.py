from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

import numpy as np
import pandas as pd

from astock_quant.config import AppConfig


class ScoreCalibrator:
    """Calibrate raw cross-sectional alpha signals into unified [0, 100] trading scores."""

    @staticmethod
    def logistic(z_df: pd.DataFrame, slope: float = 1.15) -> pd.DataFrame:
        arr = np.clip(z_df.to_numpy(dtype=float), -6.0, 6.0)
        mapped = 100.0 / (1.0 + np.exp(-float(slope) * arr))
        return pd.DataFrame(np.round(mapped, 2), index=z_df.index, columns=z_df.columns)

    @staticmethod
    def rank_percentile(
        z_df: pd.DataFrame,
        valid_mask: pd.DataFrame | None = None,
    ) -> pd.DataFrame:
        if z_df.empty:
            return z_df.copy()
        work = z_df.where(valid_mask) if valid_mask is not None else z_df
        pct = work.rank(axis=1, pct=True) * 100.0
        return pct.fillna(50.0).clip(0.0, 100.0).round(2)

    @classmethod
    def calibrate(
        cls,
        z_df: pd.DataFrame,
        *,
        method: str = "logistic",
        valid_mask: pd.DataFrame | None = None,
        slope: float = 1.15,
    ) -> pd.DataFrame:
        eff_method = str(method or "logistic").strip().lower()
        if eff_method == "rank_percentile":
            return cls.rank_percentile(z_df, valid_mask=valid_mask)
        return cls.logistic(z_df.fillna(0.0), slope=slope)


@dataclass(frozen=True)
class AlphaModelSpec:
    """Metadata and capability declaration for a pluggable Alpha strategy model."""

    name: str
    label: str
    description: str
    supports_factor_lab: bool = True
    needs_all_factors: bool = False
    calibration_method: str = "logistic"
    default_overrides: dict[str, Any] = field(default_factory=dict)


@dataclass
class AlphaContext:
    """Strictly causal cross-sectional inputs passed into every Alpha strategy model."""

    dates: list[str]
    equity_codes: list[str]
    config: AppConfig
    equity_close: pd.DataFrame
    equity_mask: pd.DataFrame
    equity_atomic_z: dict[str, pd.DataFrame]
    equity_family_z: dict[str, pd.DataFrame]
    prior_weights: dict[str, float]
    log_float_mv: pd.DataFrame | None = None
    log_adv20: pd.DataFrame | None = None
    industry_map: dict[str, str] | pd.DataFrame = field(default_factory=dict)
    neutralize_strength: float = 0.70


@dataclass
class EquityAlphaResult:
    """Standardized raw output returned by an Alpha strategy model."""

    raw_composite_z: pd.DataFrame
    weights_by_date: dict[str, dict[str, float]] = field(default_factory=dict)
    component_z: dict[str, pd.DataFrame] = field(default_factory=dict)
    component_labels: dict[str, str] = field(default_factory=dict)
    feature_importance: dict[str, float] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


class BaseAlphaModel(ABC):
    """Abstract base class for pluggable cross-sectional Alpha strategy models."""

    spec: AlphaModelSpec

    def required_history_bars(self, config: AppConfig) -> int:
        """Minimum historical trading bars required for live/review scoring parity with backtest."""
        return int(getattr(config.strategy, "min_history_bars", 65)) + 60

    @abstractmethod
    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        """Compute strictly causal raw cross-sectional composite Z-scores for equities."""


_ModelT = TypeVar("_ModelT", bound=type[BaseAlphaModel])


class AlphaModelRegistry:
    """Central plugin registry for Alpha strategy models (Single Source of Truth)."""

    def __init__(self) -> None:
        self._models: dict[str, type[BaseAlphaModel]] = {}

    def register(self, model_cls: type[BaseAlphaModel]) -> type[BaseAlphaModel]:
        spec = getattr(model_cls, "spec", None)
        if not isinstance(spec, AlphaModelSpec):
            raise TypeError(f"{model_cls.__name__} must define a class attribute `spec: AlphaModelSpec`")
        self._models[spec.name] = model_cls
        return model_cls

    def unregister(self, name: str) -> None:
        self._models.pop(name, None)

    def has(self, name: str) -> bool:
        return name in self._models

    def get_class(self, name: str) -> type[BaseAlphaModel]:
        if name not in self._models:
            raise KeyError(f"Unknown alpha model in registry: {name!r}")
        return self._models[name]

    def create(self, name: str) -> BaseAlphaModel:
        return self.get_class(name)()

    def required_history_bars(self, name: str, config: AppConfig) -> int:
        """Resolve minimum historical bars needed by the named model (falls back safely if unknown)."""
        floor = int(getattr(config.strategy, "min_history_bars", 65)) + 60
        if not self.has(name):
            return floor
        return max(floor, int(self.create(name).required_history_bars(config)))

    def get_spec(self, name: str) -> AlphaModelSpec:
        return self.get_class(name).spec

    def list_specs(self, *, factor_lab_only: bool = False) -> list[AlphaModelSpec]:
        specs = [cls.spec for cls in self._models.values()]
        if factor_lab_only:
            specs = [s for s in specs if s.supports_factor_lab]
        return specs

    def all_names(self, *, factor_lab_only: bool = False) -> list[str]:
        return [s.name for s in self.list_specs(factor_lab_only=factor_lab_only)]

    def labels_map(self, *, factor_lab_only: bool = False) -> dict[str, str]:
        return {s.name: f"{s.label} ({s.name})" for s in self.list_specs(factor_lab_only=factor_lab_only)}


ALPHA_MODEL_REGISTRY = AlphaModelRegistry()


def register_alpha_model(spec: AlphaModelSpec) -> Callable[[_ModelT], _ModelT]:
    """Class decorator to register a BaseAlphaModel implementation."""

    def _decorator(cls: _ModelT) -> _ModelT:
        cls.spec = spec
        ALPHA_MODEL_REGISTRY.register(cls)
        return cls

    return _decorator
