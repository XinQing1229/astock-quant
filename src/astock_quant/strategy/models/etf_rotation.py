"""ETF 轮动与大类资产配置策略 (v1.6.0-aggressive) 插件注册。"""

from __future__ import annotations

from typing import Any

import pandas as pd

from astock_quant.models import AssetType, WatchlistItem
from astock_quant.strategy.models.base import (
    AlphaContext,
    AlphaModelSpec,
    BaseAlphaModel,
    EquityAlphaResult,
    register_alpha_model,
)

ETF_ROTATION_VERSION = "v1.6.0-aggressive"


@register_alpha_model(
    AlphaModelSpec(
        name="etf_rotation",
        label=f"ETF轮动大类配置 ({ETF_ROTATION_VERSION})",
        description=(
            "双引擎 0 重叠 ETF 独立量化策略（进取复利版）：Core 75%（红利+标普500+黄金，60日方差倒数+50%上限，月频3%死区）"
            " + Satellite 25%（中美港6只高弹性纯权益，20日斜率×R²+20%量价协同，MA30趋势过滤，周频Top1进1出2，纯现金避险）"
        ),
        supports_factor_lab=False,
        needs_all_factors=False,
        calibration_method="none",
        default_overrides={},
    )
)
class EtfRotationStrategyPlugin(BaseAlphaModel):
    """Plugin descriptor for etf_quant dual-engine strategy (executed via etf_rotation_adapter)."""

    def required_history_bars(self, config) -> int:
        del config
        return 260

    def compute_equity_z(self, ctx: AlphaContext) -> EquityAlphaResult:
        empty = pd.DataFrame(0.0, index=ctx.dates, columns=ctx.equity_codes, dtype=float)
        return EquityAlphaResult(
            raw_composite_z=empty,
            weights_by_date={dt: {} for dt in ctx.dates},
            component_z={},
            component_labels={},
        )


def build_etf_rotation_watchlist_items(
    etf_cfg: Any | None = None,
) -> list[WatchlistItem]:
    """Build WatchlistItem list covering all ETFs (Core + Satellite + fallbacks) from snapshot or YAML."""
    from etf_quant.config import load_etf_config

    cfg = etf_cfg if etf_cfg is not None else load_etf_config()
    core_set = set(cfg.core.active_codes())
    sat_set = set(cfg.satellite_pool_codes())
    items: list[WatchlistItem] = []
    for code in cfg.all_required_codes():
        role_tags: list[str] = []
        if code in core_set:
            role_tags.append("Core底仓")
        if code in sat_set:
            role_tags.append("Satellite轮动")
        if not role_tags:
            role_tags.append("溢价替代")
        items.append(
            WatchlistItem(
                code=code,
                name=cfg.instrument_name(code),
                asset_type=AssetType.ETF,
                limit_pct=0.10,
                use_market_regime=False,
                enabled=True,
                notes="/".join(role_tags),
                benchmark_code=cfg.meta.benchmark_code,
            )
        )
    return items
