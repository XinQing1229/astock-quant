from __future__ import annotations

import importlib
import logging
from typing import Any

from astock_quant.config import register_model_default_overrides_provider

logger = logging.getLogger(__name__)

_BUILTIN_MODEL_MODULES: tuple[str, ...] = (
    "astock_quant.strategy.models.static_alpha",
    "astock_quant.strategy.models.ml_alpha_model",
    "astock_quant.strategy.models.etf_rotation",
)
_BOOTSTRAPPED = False


def _resolve_registry_overrides(scoring_mode: str) -> dict[str, Any]:
    from astock_quant.strategy.models.base import ALPHA_MODEL_REGISTRY

    if ALPHA_MODEL_REGISTRY.has(scoring_mode):
        return dict(ALPHA_MODEL_REGISTRY.get_spec(scoring_mode).default_overrides)
    return {}


def bootstrap_strategies(*, force: bool = False) -> list[str]:
    """Explicitly import and register built-in alpha models with visible error warnings (R1-3)."""
    global _BOOTSTRAPPED
    from astock_quant.strategy.models.base import ALPHA_MODEL_REGISTRY

    if _BOOTSTRAPPED and not force:
        return [spec.name for spec in ALPHA_MODEL_REGISTRY.list_specs()]

    for mod_name in _BUILTIN_MODEL_MODULES:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            logger.warning("Failed to register built-in strategy plugin %s: %s", mod_name, exc)

    register_model_default_overrides_provider(_resolve_registry_overrides)
    _BOOTSTRAPPED = True
    return [spec.name for spec in ALPHA_MODEL_REGISTRY.list_specs()]
