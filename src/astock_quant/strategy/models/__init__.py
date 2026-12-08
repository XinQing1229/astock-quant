from __future__ import annotations

from astock_quant.strategy.models.base import (
    ALPHA_MODEL_REGISTRY,
    AlphaContext,
    AlphaModelRegistry,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    ScoreCalibrator,
    register_alpha_model,
)

# Import built-in strategy plugins to trigger automatic registration
from astock_quant.strategy.models import icir_alpha, ml_alpha_model, static_alpha  # noqa: F401

__all__ = [
    "ALPHA_MODEL_REGISTRY",
    "AlphaContext",
    "AlphaModelRegistry",
    "AlphaModelSpec",
    "BaseAlphaModel",
    "EquityAlphaResult",
    "ScoreCalibrator",
    "register_alpha_model",
]
