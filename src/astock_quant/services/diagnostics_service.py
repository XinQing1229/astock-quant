"""个股诊断、止损线批量计算与前台精简 DTO 投影服务（兼容门面）。"""

from __future__ import annotations

import logging
import math
from typing import Any

import pandas as pd

from astock_quant.data.symbol import (
    default_limit_pct,
    detect_asset_type,
    normalize_code,
)
from astock_quant.models import (
    Position,
    SignalResult,
    WatchlistItem,
)
from astock_quant.services.etf_pool_overview import (
    EtfEngineType,
    _build_etf_pool_overview,
    _resolve_etf_engine_info,
)
from astock_quant.services.front_dto_service import (
    POST_CLOSE_SETTLE_HM,
    FrontDtoServiceMixin,
    _DecisionLookupIndex,
    _evaluate_decision_freshness,
    _previous_weekday_str,
    clear_report_index_cache,
)
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.pipeline import DecisionPipeline

logger = logging.getLogger(__name__)

__all__ = [
    "DiagnosticsAndDtoServiceMixin",
    "EtfEngineType",
    "FrontDtoServiceMixin",
    "POST_CLOSE_SETTLE_HM",
    "_DecisionLookupIndex",
    "_build_etf_pool_overview",
    "_evaluate_decision_freshness",
    "_previous_weekday_str",
    "_resolve_etf_engine_info",
    "clear_report_index_cache",
]


class DiagnosticsAndDtoServiceMixin(FrontDtoServiceMixin):
    """Symbol diagnostics, hard-stop calculations, and front-desk DTO projections."""

    def list_tracked_items(self, account: str | None = None) -> list[WatchlistItem]:
        """Public facade for listing enabled watchlist items plus held account positions (R1-6)."""
        return self._collect_tracked_items(account=account)

    def resolve_item_benchmark(self, item: WatchlistItem) -> str:
        """Public facade for resolving an item's effective style benchmark code (R1-6)."""
        return self._resolve_item_benchmark(item)

    def list_alpha_models(self, *, factor_lab_only: bool = False) -> tuple[list[str], dict[str, str]]:
        """Return (model_names, labels_map) from the strategy registry without leaking strategy internals (R1-6)."""
        bootstrap_strategies()
        return (
            ALPHA_MODEL_REGISTRY.all_names(factor_lab_only=factor_lab_only),
            ALPHA_MODEL_REGISTRY.labels_map(factor_lab_only=factor_lab_only),
        )

    def diagnose_symbol(
        self,
        code: str,
        *,
        account: str = "paper",
        profile_name: str | None = None,
    ) -> tuple[pd.DataFrame, SignalResult | None, Position | None]:
        """Compute full technical bars, signal, and current position for a single symbol (R1-6)."""
        norm_code = normalize_code(code)
        items = self._collect_tracked_items(account=account)
        selected_item = next((it for it in items if it.code == norm_code), None)
        if selected_item is None:
            wl_item = self.db.get_watchlist_item(norm_code)
            if wl_item is not None:
                selected_item = wl_item
            else:
                atype = detect_asset_type(norm_code)
                selected_item = WatchlistItem(
                    code=norm_code,
                    name=norm_code,
                    asset_type=atype,
                    limit_pct=default_limit_pct(norm_code, atype, norm_code),
                )

        df = self.get_symbol_bars(selected_item.code, include_indicators=True)
        if df.empty:
            return df, None, None

        eff_config = self.config.resolve_effective_config()
        is_etf_rotation = (
            str(getattr(self, "strategy_key", "") or "").strip() == "etf_rotation"
            or str(eff_config.strategy.scoring_mode or "").strip() == "etf_rotation"
        )
        summary = self.get_account_summary(account)
        pos = next((p for p in summary.positions if p.code == selected_item.code), None)

        if is_etf_rotation:
            try:
                from astock_quant.services.etf_rotation_adapter import diagnose_etf_rotation_symbol

                etf_sig = diagnose_etf_rotation_symbol(
                    self,
                    selected_item.code,
                    account=account,
                )
                if etf_sig is not None:
                    return df, etf_sig, pos
            except Exception as exc:
                logger.warning("ETF diagnostics adapter fallback for %s: %s", selected_item.code, exc)

        pipeline = DecisionPipeline.from_config(eff_config)
        resolved_profile = self.resolve_profile_name(profile_name)
        profile = eff_config.profiles.get(resolved_profile, eff_config.active_risk_profile)
        bench_code = self._resolve_item_benchmark(selected_item)
        bench_df = self.market_data.get_bars(bench_code)
        if bench_df.empty:
            bench_code = normalize_code(eff_config.market.benchmark_code, is_index=True)
            bench_df = self.market_data.get_bars(bench_code)
        regime = pipeline.evaluate_regime(bench_df, profile, benchmark_code=bench_code)

        bootstrap_strategies()
        all_codes = list(dict.fromkeys([it.code for it in items] + [selected_item.code]))
        model_required_bars = ALPHA_MODEL_REGISTRY.required_history_bars(
            eff_config.strategy.scoring_mode,
            eff_config,
        )
        tail_limit = max(
            220,
            int(getattr(eff_config.strategy, "preclose_tail_bars", 260)),
            model_required_bars,
        )
        cross_bars = self.db.get_tail_bars_batch_df(all_codes, limit=tail_limit)
        cross_bars[selected_item.code] = df
        inst_map = self.db.get_instruments_batch(all_codes)

        sig = pipeline.score_single_symbol(
            item=selected_item,
            bars_df=df,
            benchmark_df=bench_df if not bench_df.empty else None,
            regime=regime,
            position=pos,
            profile=profile,
            mode="review",
            compute_triggers=not is_etf_rotation,
            scoring_mode=eff_config.strategy.scoring_mode,
            cross_section_bars=cross_bars,
            cross_section_items=items,
            instruments_by_code=inst_map,
        )
        if is_etf_rotation and sig is not None:
            sig.risk.hard_stop_price = None
            sig.risk.trailing_stop_price = None
            sig.next_buy_trigger_price = None
            sig.next_sell_trigger_price = None
        return df, sig, pos

    def compute_positions_hard_stops(
        self,
        positions: list[Position],
        *,
        profile_name: str | None = None,
    ) -> dict[str, float | None]:
        """Batch-compute hard stop prices for held positions without N+1 DB queries (R1-6)."""
        if not positions:
            return {}
        eff_config = self.config.resolve_effective_config()
        if (
            str(getattr(self, "strategy_key", "") or "").strip() == "etf_rotation"
            or str(eff_config.strategy.scoring_mode or "").strip() == "etf_rotation"
        ):
            return {}
        pipeline = DecisionPipeline.from_config(eff_config)
        resolved_profile = self.resolve_profile_name(profile_name)
        profile = eff_config.profiles.get(resolved_profile, eff_config.active_risk_profile)
        codes = [p.code for p in positions]
        bars_map = self.db.get_tail_bars_batch_df(codes, limit=120)
        wl_map = {it.code: it for it in self.db.list_watchlist(enabled_only=False)}

        result: dict[str, float | None] = {}
        for p in positions:
            raw_df = bars_map.get(p.code)
            if raw_df is not None and not raw_df.empty:
                bars = compute_indicators(raw_df)
                latest_row = bars.iloc[-1]
                prev_row = bars.iloc[-2] if len(bars) >= 2 else None
                atr_raw = float(latest_row["atr_raw"]) if pd.notna(latest_row.get("atr_raw")) else 0.0
                wl_item = wl_map.get(p.code) or WatchlistItem(
                    code=p.code,
                    name=p.name,
                    asset_type=p.asset_type,
                    limit_pct=default_limit_pct(p.code, p.asset_type, p.name),
                )
                risk = pipeline.evaluate_symbol_risk(
                    item=wl_item,
                    latest_row=latest_row,
                    prev_row=prev_row,
                    position=p,
                    profile=profile,
                    atr_raw=atr_raw,
                )
                result[p.code] = risk.hard_stop_price
            elif p.avg_cost > 0:
                result[p.code] = round(p.avg_cost * (1.0 - profile.hard_stop_pct), 4)
            else:
                result[p.code] = None
        return result

    @staticmethod
    def _safe_opt_float(val: Any, digits: int = 4) -> float | None:
        if val is None:
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, digits)

    def build_symbol_diagnostics_payload(
        self,
        code: str,
        *,
        range_key: str = "120d",
        account: str = "paper",
        profile_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Compute OHLCV + MA/BOLL/MACD/RSI bars, signal, and position payload for diagnostics API."""
        norm_code = normalize_code(code.strip())
        df, sig, pos = self.diagnose_symbol(norm_code, account=account, profile_name=profile_name)
        if df.empty:
            return None

        work = df.copy()
        last_adj_factor = 1.0
        if "adj_factor" in work.columns:
            try:
                lf = float(work.iloc[-1]["adj_factor"])
                if not math.isnan(lf) and lf > 0.0:
                    last_adj_factor = lf
            except (TypeError, ValueError):
                last_adj_factor = 1.0

        adj_close = work["adj_close"].astype(float)
        std20 = adj_close.rolling(window=20, min_periods=20).std()
        work["boll_mid"] = work["ma20"]
        work["boll_upper"] = work["ma20"] + 2.0 * std20
        work["boll_lower"] = work["ma20"] - 2.0 * std20

        total_bars = len(work)
        if range_key == "120d":
            sliced = work.tail(120)
        elif range_key == "250d":
            sliced = work.tail(250)
        else:
            sliced = work

        scale = last_adj_factor
        bars: list[dict[str, Any]] = []
        for row in sliced.to_dict(orient="records"):
            o = self._safe_opt_float(float(row["adj_open"]) / scale, 4)
            h = self._safe_opt_float(float(row["adj_high"]) / scale, 4)
            l = self._safe_opt_float(float(row["adj_low"]) / scale, 4)
            c = self._safe_opt_float(float(row["adj_close"]) / scale, 4)
            if o is None or h is None or l is None or c is None:
                continue
            bars.append(
                {
                    "trade_date": str(row["trade_date"])[:10],
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": float(self._safe_opt_float(row.get("volume"), 2) or 0.0),
                    "ma5": self._safe_opt_float(row.get("ma5") / scale if row.get("ma5") is not None else None, 4),
                    "ma10": self._safe_opt_float(row.get("ma10") / scale if row.get("ma10") is not None else None, 4),
                    "ma20": self._safe_opt_float(row.get("ma20") / scale if row.get("ma20") is not None else None, 4),
                    "ma60": self._safe_opt_float(row.get("ma60") / scale if row.get("ma60") is not None else None, 4),
                    "boll_upper": self._safe_opt_float(row.get("boll_upper") / scale if row.get("boll_upper") is not None else None, 4),
                    "boll_mid": self._safe_opt_float(row.get("boll_mid") / scale if row.get("boll_mid") is not None else None, 4),
                    "boll_lower": self._safe_opt_float(row.get("boll_lower") / scale if row.get("boll_lower") is not None else None, 4),
                    "macd_dif": self._safe_opt_float(row.get("macd_dif") / scale if row.get("macd_dif") is not None else None, 4),
                    "macd_dea": self._safe_opt_float(row.get("macd_dea") / scale if row.get("macd_dea") is not None else None, 4),
                    "macd_hist": self._safe_opt_float(row.get("macd_hist") / scale if row.get("macd_hist") is not None else None, 4),
                    "rsi14": self._safe_opt_float(row.get("rsi14"), 2),
                }
            )

        inst = self.get_instrument(norm_code)
        resolved_name = (
            sig.name
            if sig is not None
            else (pos.name if pos is not None else (inst.name if inst and inst.name else norm_code))
        )
        resolved_type = (
            sig.asset_type.value
            if sig is not None
            else (pos.asset_type.value if pos is not None else detect_asset_type(norm_code).value)
        )

        return {
            "code": norm_code,
            "name": resolved_name,
            "asset_type": resolved_type,
            "source": "draft" if self.is_draft else "release",
            "version_tag": self.release_version_tag,
            "account": account,
            "range": range_key,
            "total_bars": total_bars,
            "bars": bars,
            "signal": sig,
            "position": pos,
        }
