"""Unified platform-level StrategyPlugin protocol & StrategyPluginRegistry.

Layering boundary:
- `src/astock_quant/strategy/models/` (`AlphaModelSpec`) owns cross-sectional scoring models.
- `StrategyPluginRegistry` owns platform orchestration dispatch (decision, research backtest/study,
  UI schema, draft freeze validation, and diagnostics) across `alpha_static_pit`, `alpha_ml`,
  and `etf_rotation` without scattering `if strategy_key == ...` branches across services.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class StrategyPlugin(Protocol):
    """Platform orchestration contract hiding A-share factor/ML vs ETF dual-engine internals."""

    strategy_key: str
    display_name: str
    supported_asset_types: tuple[str, ...]
    supports_catchup: bool

    def build_ui_schema(self, config: Any) -> dict[str, Any]: ...
    def validate_and_freeze_draft(self, draft_strategy_json: dict[str, Any], db_path: str) -> dict[str, Any]: ...
    def generate_decision(self, svc: Any, **kwargs: Any) -> Any: ...
    def run_research_backtest(self, svc: Any, params: dict[str, Any]) -> dict[str, Any]: ...
    def run_research_study(self, svc: Any, study_kind: str, params: dict[str, Any]) -> dict[str, Any]: ...
    def run_diagnostics(self, svc: Any, account: str) -> dict[str, Any]: ...


@dataclass
class _BaseBuiltinPlugin:
    strategy_key: str
    display_name: str
    supported_asset_types: tuple[str, ...]
    supports_catchup: bool = False

    def build_ui_schema(self, config: Any) -> dict[str, Any]:
        return {
            "strategy_key": self.strategy_key,
            "display_name": self.display_name,
            "supported_asset_types": list(self.supported_asset_types),
            "supports_catchup": self.supports_catchup,
        }

    def validate_and_freeze_draft(self, draft_strategy_json: dict[str, Any], db_path: str) -> dict[str, Any]:
        return dict(draft_strategy_json)

    def generate_decision(self, svc: Any, **kwargs: Any) -> Any:
        return svc.generate_decision(**kwargs)

    def run_research_backtest(self, svc: Any, params: dict[str, Any]) -> dict[str, Any]:
        return svc.run_backtest(**params)

    def run_research_study(self, svc: Any, study_kind: str, params: dict[str, Any]) -> dict[str, Any]:
        fn = getattr(svc, study_kind, None)
        if fn is None:
            raise ValueError(f"策略 {self.strategy_key} 不支持研究类型 {study_kind!r}")
        return fn(**params)

    def run_diagnostics(self, svc: Any, account: str) -> dict[str, Any]:
        if hasattr(svc, "run_diagnostics"):
            return svc.run_diagnostics(account=account)
        return {"strategy_key": self.strategy_key, "account": account, "ok": True}


class EtfRotationPlatformPlugin(_BaseBuiltinPlugin):
    """Platform plugin for the isolated `etf_quant` dual-engine rotation strategy."""

    def __init__(self) -> None:
        super().__init__(
            strategy_key="etf_rotation",
            display_name="ETF 轮动与大类资产配置",
            supported_asset_types=("ETF",),
            supports_catchup=True,
        )

    def generate_decision(self, svc: Any, **kwargs: Any) -> Any:
        from astock_quant.services.etf_rotation_adapter import generate_etf_rotation_decision

        return generate_etf_rotation_decision(svc, **kwargs)

    def run_research_backtest(self, svc: Any, params: dict[str, Any]) -> dict[str, Any]:
        from astock_quant.services.etf_research_adapter import run_etf_research_backtest

        return run_etf_research_backtest(svc, **params)


class StrategyPluginRegistry:
    """Single-point registry mapping `strategy_key` -> `StrategyPlugin`."""

    def __init__(self) -> None:
        self._plugins: dict[str, StrategyPlugin] = {}

    def register(self, plugin: StrategyPlugin, *, overwrite: bool = False) -> StrategyPlugin:
        key = str(plugin.strategy_key or "").strip()
        if not key:
            raise ValueError("strategy_key 不能为空")
        if key in self._plugins and not overwrite and self._plugins[key] is not plugin:
            raise ValueError(f"StrategyPlugin '{key}' 已注册，请传入 overwrite=True 覆盖")
        self._plugins[key] = plugin
        return plugin

    def unregister(self, strategy_key: str) -> bool:
        return self._plugins.pop(str(strategy_key or "").strip(), None) is not None

    def get(self, strategy_key: str) -> StrategyPlugin:
        key = str(strategy_key or "").strip()
        if key not in self._plugins:
            raise KeyError(f"未知的 strategy_key: {key!r}（已注册: {', '.join(self.list_keys())}）")
        return self._plugins[key]

    def has(self, strategy_key: str) -> bool:
        return str(strategy_key or "").strip() in self._plugins

    def list_keys(self) -> list[str]:
        return sorted(self._plugins.keys())

    def list_plugins(self) -> list[StrategyPlugin]:
        return [self._plugins[k] for k in self.list_keys()]


def _resolve_model_label(strategy_key: str, fallback: str) -> str:
    """Reuse display label from existing `strategy/models/` registry to avoid dual metadata."""
    try:
        from astock_quant.strategy.models import get_alpha_model

        model = get_alpha_model(strategy_key)
        spec = getattr(model, "spec", None)
        if spec is not None and getattr(spec, "label", ""):
            return str(spec.label)
    except (ImportError, KeyError, AttributeError, ValueError) as exc:
        logger.debug("Fallback model label for %s: %s", strategy_key, exc)
    return fallback


_DEFAULT_REGISTRY = StrategyPluginRegistry()
_DEFAULT_REGISTRY.register(
    _BaseBuiltinPlugin(
        strategy_key="alpha_static_pit",
        display_name=_resolve_model_label("alpha_static_pit", "A 股静态多因子 (PIT)"),
        supported_asset_types=("STOCK", "ETF"),
        supports_catchup=False,
    )
)
_DEFAULT_REGISTRY.register(
    _BaseBuiltinPlugin(
        strategy_key="alpha_ml",
        display_name=_resolve_model_label("alpha_ml", "A 股滚动机器学习 (LightGBM + Ridge)"),
        supported_asset_types=("STOCK",),
        supports_catchup=False,
    )
)
_DEFAULT_REGISTRY.register(EtfRotationPlatformPlugin())


def register_strategy_plugin(plugin: StrategyPlugin, *, overwrite: bool = False) -> StrategyPlugin:
    return _DEFAULT_REGISTRY.register(plugin, overwrite=overwrite)


def unregister_strategy_plugin(strategy_key: str) -> bool:
    return _DEFAULT_REGISTRY.unregister(strategy_key)


def get_strategy_plugin(strategy_key: str) -> StrategyPlugin:
    return _DEFAULT_REGISTRY.get(strategy_key)


def list_strategy_plugins() -> list[StrategyPlugin]:
    return _DEFAULT_REGISTRY.list_plugins()
