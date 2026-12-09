from __future__ import annotations

from astock_quant.strategy.bootstrap import bootstrap_strategies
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

# Register built-in strategy plugins via explicit bootstrap with visible failure warnings.
bootstrap_strategies()

__all__ = [
    "ALPHA_MODEL_REGISTRY",
    "AlphaContext",
    "AlphaModelRegistry",
    "AlphaModelSpec",
    "BaseAlphaModel",
    "EquityAlphaResult",
    "ScoreCalibrator",
    "bootstrap_strategies",
    "register_alpha_model",
]
