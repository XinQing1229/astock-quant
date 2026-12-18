"""个股诊断、止损线批量计算与前台精简 DTO 投影服务。"""

from __future__ import annotations

import logging
import math
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

import pandas as pd

from astock_quant.core.limit_price import compute_suggested_limit_price
from astock_quant.core.time_utils import now_cn
from astock_quant.core.utils import round_to_tick
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
    detect_asset_type,
    infer_price_tick,
    normalize_code,
)
from astock_quant.models import (
    AssetType,
    DecisionReport,
    FrontDecisionDTO,
    FrontSymbolDetailDTO,
    FrontSymbolSearchItemDTO,
    OrderPlan,
    OrderSide,
    Position,
    SignalResult,
    WatchlistItem,
)
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.pipeline import DecisionPipeline

logger = logging.getLogger(__name__)


EtfEngineType = Literal["core", "satellite", "fallback"]


def _resolve_etf_engine_info(
    is_etf_rotation: bool,
    sig: SignalResult | None,
) -> tuple[EtfEngineType | None, str | None]:
    """Return structured (engine_type, engine_label) for ETF rotation signals."""
    if not is_etf_rotation or sig is None:
        return None, None
    ec = sig.breakdown.metrics.get("engine_code")
    if ec == 1.0:
        return "core", "Core 底仓"
    if ec == 2.0:
        return "satellite", "Satellite 动量"
    if ec == 3.0:
        return "fallback", "溢价替代"
    if "core_inv_var" in sig.breakdown.component_scores:
        return "core", "Core 底仓"
    if "momentum_slope_r2" in sig.breakdown.component_scores:
        return "satellite", "Satellite 动量"
    return "fallback", "溢价替代"


def _build_etf_pool_overview(
    signals: list[SignalResult],
    pos_codes: set[str],
    actionable_orders: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build two minimalist Core/Satellite pool tables with plain-language status and reasons."""
    pending_order_side: dict[str, str] = {}
    for o in actionable_orders:
        if str(o.get("status", "")) in ("pending", "partial") and o.get("code") and o.get("side"):
            pending_order_side[str(o["code"])] = str(o["side"])

    core_signals: list[SignalResult] = []
    sat_signals: list[SignalResult] = []
    for s in signals:
        eng_type, _ = _resolve_etf_engine_info(True, s)
        if eng_type == "core":
            core_signals.append(s)
        elif eng_type == "satellite":
            sat_signals.append(s)
        elif eng_type == "fallback" and (s.code in pos_codes or s.code in pending_order_side):
            core_signals.append(s)

    core_rows: list[tuple[tuple[int, float, float, str], dict[str, Any]]] = []
    for s in core_signals:
        m = s.breakdown.metrics
        is_held = s.code in pos_codes
        order_side = pending_order_side.get(s.code)
        tgt_w_pct = round(float(m.get("target_weight_pct", 0.0)), 1)
        core_w_pct = float(m.get("core_weight_pct", 0.0))
        max_asset_w_pct = float(m.get("max_asset_weight_pct", 50.0))
        if "max_account_weight_pct" in m:
            account_cap_pct = float(m["max_account_weight_pct"])
        elif "core_alloc_pct" in m:
            account_cap_pct = float(m["core_alloc_pct"]) * max_asset_w_pct / 100.0
        elif core_w_pct > 0.0 and tgt_w_pct > 0.0:
            account_cap_pct = (tgt_w_pct / core_w_pct) * max_asset_w_pct
        else:
            account_cap_pct = max_asset_w_pct
        account_cap_label = f"{account_cap_pct:.1f}".rstrip("0").rstrip(".")
        prem = s.etf_premium_rate
        max_prem = float(m.get("max_premium_rate_pct", 3.0)) / 100.0
        has_prem_warn = (prem is not None and prem > max_prem) or any(
            "溢价" in w for w in s.risk.warnings
        )
        hit_cap = (core_w_pct >= max_asset_w_pct - 0.05) or any(
            "上限" in r for r in s.breakdown.reasons
        )

        if order_side == "BUY":
            status, status_label = "buy", "待买入"
            reason = "已达调仓门槛，待执行买入" if is_held else "已纳入底仓配置，待执行买入"
        elif order_side == "SELL":
            status, status_label = "sell", "待卖出"
            reason = "溢价偏高，触发高溢价轮换" if has_prem_warn else "权重偏高，待执行减仓"
        elif is_held:
            status, status_label = "hold", "持有中"
            reason = f"已达到单资产 {account_cap_label}% 上限" if hit_cap else "底仓正常配置中"
        elif has_prem_warn:
            status, status_label = "warn", "溢价拦截"
            reason = "溢价偏高，对应资金留作现金"
        elif tgt_w_pct > 0.0:
            status, status_label = "watch", "候补观察"
            reason = "已纳入目标配置，待调仓日建仓"
        else:
            status, status_label = "muted", "暂未配置"
            reason = "当前目标为 0%，对应资金留作现金"

        dim_rank = 1 if status in ("warn", "muted") else 0
        core_rows.append(
            (
                (dim_rank, -tgt_w_pct, -core_w_pct, s.code),
                {
                    "code": s.code,
                    "name": s.name,
                    "engine_type": "core",
                    "status": status,
                    "status_label": status_label,
                    "target_weight_pct": tgt_w_pct,
                    "premium_rate": prem,
                    "price": s.price,
                    "change_pct": s.change_pct,
                    "reason": reason,
                },
            )
        )
    core_rows.sort(key=lambda pair: pair[0])

    sat_meta: list[dict[str, Any]] = []
    for s in sat_signals:
        m = s.breakdown.metrics
        is_held = s.code in pos_codes
        order_side = pending_order_side.get(s.code)
        z_val = round(float(m["sat_zscore"]), 2) if "sat_zscore" in m else None
        ma_win = int(round(float(m.get("sat_ma_window", 30.0))))
        top_k = max(1, int(round(float(m.get("sat_top_k", 1.0)))))
        prem = s.etf_premium_rate
        max_prem = float(m.get("max_premium_rate_pct", 3.0)) / 100.0
        prem_blocked = (prem is not None and prem > max_prem) or any(
            "溢价" in w for w in s.risk.warnings
        )
        below_ma = (m.get("sat_below_ma") == 1.0) or any(
            ("趋势线" in b or "MA" in b) for b in s.risk.block_reasons
        )
        neg_slope = (m.get("sat_neg_slope") == 1.0) or any(
            "斜率" in b for b in s.risk.block_reasons
        )
        low_liq = any("均额" in b for b in s.risk.block_reasons)
        overheat = any(("波动率" in b or "过热" in b) for b in s.risk.block_reasons)
        if "sat_trend_ok" in m:
            trend_ok = bool(m["sat_trend_ok"] >= 0.5)
        else:
            trend_ok = (not below_ma and not neg_slope) and (
                s.risk.can_buy_today or low_liq or overheat
            )

        sat_meta.append(
            {
                "sig": s,
                "is_held": is_held,
                "order_side": order_side,
                "z_val": z_val,
                "ma_win": ma_win,
                "top_k": top_k,
                "prem": prem,
                "prem_blocked": prem_blocked,
                "below_ma": below_ma,
                "neg_slope": neg_slope,
                "low_liq": low_liq,
                "overheat": overheat,
                "trend_ok": trend_ok,
            }
        )

    sat_meta.sort(
        key=lambda x: (
            0 if (x["trend_ok"] or x["is_held"] or x["order_side"] is not None) else 1,
            -(x["z_val"] if x["z_val"] is not None else -999.0),
            x["sig"].code,
        )
    )

    sat_rows: list[dict[str, Any]] = []
    trend_rank = 0
    for meta in sat_meta:
        s = meta["sig"]
        if (
            meta["trend_ok"]
            and not meta["prem_blocked"]
            and not meta["low_liq"]
            and not meta["overheat"]
        ):
            trend_rank += 1
        cur_rank = trend_rank
        order_side = meta["order_side"]
        is_held = meta["is_held"]
        trend_ok = meta["trend_ok"]
        below_ma = meta["below_ma"]
        neg_slope = meta["neg_slope"]
        prem_blocked = meta["prem_blocked"]
        low_liq = meta["low_liq"]
        overheat = meta["overheat"]
        ma_win = meta["ma_win"]
        top_k = meta["top_k"]

        if order_side == "BUY":
            status, status_label = "buy", "待买入"
            reason = "动量领先且趋势通过，待执行买入"
        elif order_side == "SELL":
            status, status_label = "sell", "待卖出"
            if below_ma:
                reason = f"价格跌破 {ma_win} 日均线，待执行卖出"
            elif not trend_ok:
                reason = "趋势转弱，待执行卖出"
            else:
                reason = "排名滑出，待执行轮出"
        elif is_held:
            status, status_label = "hold", "持有中"
            reason = "当前持仓，趋势未破继续持有" if trend_ok else "当前持仓，待下次调仓评估"
        elif not trend_ok:
            status, status_label = "muted", "破趋势"
            if below_ma:
                reason = f"价格低于 {ma_win} 日均线"
            elif neg_slope:
                reason = "近 20 日趋势走弱"
            else:
                reason = "未通过趋势过滤"
        elif prem_blocked:
            status, status_label = "warn", "溢价拦截"
            reason = "实时溢价偏高，暂不买入"
        elif overheat:
            status, status_label = "warn", "波动过热"
            reason = "近期波动偏高，暂缓买入"
        elif low_liq:
            status, status_label = "muted", "流动性不足"
            reason = "近 20 日均额不足 1 亿元"
        elif cur_rank <= top_k:
            status, status_label = "watch", "候补观察"
            reason = "动量排第一，待下次调仓评估" if cur_rank == 1 else f"动量位列前 {top_k}，待下次调仓评估"
        else:
            status, status_label = "muted", "未入选"
            reason = f"趋势尚可，但排名未进前 {top_k}"

        sat_rows.append(
            {
                "code": s.code,
                "name": s.name,
                "engine_type": "satellite",
                "status": status,
                "status_label": status_label,
                "sat_zscore": meta["z_val"],
                "premium_rate": meta["prem"],
                "price": s.price,
                "change_pct": s.change_pct,
                "reason": reason,
            }
        )

    core_list = [row for _, row in core_rows]
    return {
        "total_count": len(core_list) + len(sat_rows),
        "core": core_list,
        "satellite": sat_rows,
    }


def _previous_weekday_str(d: Any) -> str:
    prev = d - timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= timedelta(days=1)
    return prev.isoformat()


POST_CLOSE_SETTLE_HM: tuple[int, int] = (15, 5)


def _evaluate_decision_freshness(
    *,
    as_of_date: str,
    is_intraday_preview: bool,
    has_newer_release: bool,
    incomplete_codes: list[str] | None,
    cur_dt: datetime,
    calendar: Any | None,
) -> tuple[bool, str | None]:
    """Determine whether a cached front-desk decision snapshot is stale and should auto-refresh."""
    if has_newer_release:
        return True, "newer_release"
    if incomplete_codes:
        return True, "incomplete_catchup"

    snap_date = str(as_of_date or "").strip()[:10]
    if not snap_date:
        return True, "stale_trade_date"

    today_d = cur_dt.date()
    today_str = today_d.isoformat()
    hm = (cur_dt.hour, cur_dt.minute)

    cal_latest_all = calendar.get_latest_trade_date() if calendar is not None else None
    if calendar is not None and cal_latest_all is not None and cal_latest_all >= today_str:
        is_today_trade_day = bool(calendar.is_trade_day(today_str))
        latest_td = calendar.get_previous_trade_date(today_str, inclusive=True)
        prev_td = calendar.get_previous_trade_date(today_str, inclusive=False)
    else:
        is_today_trade_day = today_d.weekday() < 5
        if is_today_trade_day:
            latest_td = today_str
            prev_td = _previous_weekday_str(today_d)
        else:
            latest_td = _previous_weekday_str(today_d)
            prev_td = latest_td

    if is_today_trade_day:
        if hm < (9, 30):
            if prev_td and snap_date < prev_td:
                return True, "stale_trade_date"
            if is_intraday_preview and prev_td and snap_date <= prev_td:
                return True, "post_close_settle"
            return False, None
        if hm < POST_CLOSE_SETTLE_HM:
            if snap_date < today_str:
                return True, "intraday_update"
            return False, None
        # Post-close (>= 15:05, aligned with completed bar cutoff)
        if snap_date < today_str:
            return True, "stale_trade_date"
        if is_intraday_preview:
            return True, "post_close_settle"
        return False, None

    # Weekend or market holiday
    if latest_td and snap_date < latest_td:
        return True, "stale_trade_date"
    if is_intraday_preview:
        return True, "post_close_settle"
    return False, None


@dataclass
class _DecisionLookupIndex:
    stamp: tuple[str, str, int, str]
    report: DecisionReport
    sig_map: dict[str, SignalResult]
    rank_map: dict[str, int]
    order_map: dict[str, OrderPlan]
    universe_size: int


_REPORT_INDEX_LOCK = threading.Lock()
_REPORT_INDEX_CACHE: dict[tuple[str, str, str, int | None], _DecisionLookupIndex] = {}
_REPORT_INDEX_MAX_ENTRIES = 16


def clear_report_index_cache() -> None:
    """Clear in-process decision report lookup cache (e.g. after DB restore)."""
    with _REPORT_INDEX_LOCK:
        _REPORT_INDEX_CACHE.clear()


class DiagnosticsAndDtoServiceMixin:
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

    def build_front_decision_dto(
        self,
        report: DecisionReport,
        *,
        top_n: int = 15,
    ) -> FrontDecisionDTO:
        """Project a full DecisionReport into a slim FrontDecisionDTO for front-desk consumption."""
        from astock_quant.service import QuantService
        from astock_quant.storage.releases import MissingActiveReleaseError, ReleaseRepository

        try:
            expected_rel = QuantService.resolve_account_release(self.db, report.account)
            active_rel_id: int | None = expected_rel.release_id
        except MissingActiveReleaseError:
            active_rel_id = ReleaseRepository(self.db).get_active_release_id()
        has_newer = bool(
            active_rel_id is not None
            and report.release_id is not None
            and int(active_rel_id) != int(report.release_id)
        )
        age_sec = 0
        if report.generated_at:
            try:
                gen_dt = datetime.fromisoformat(report.generated_at)
                cur_dt = now_cn()
                if gen_dt.tzinfo is None:
                    gen_dt = gen_dt.replace(tzinfo=cur_dt.tzinfo)
                age_sec = max(0, int((cur_dt - gen_dt).total_seconds()))
            except ValueError:
                age_sec = 0

        protected_codes = {
            it.code for it in self._collect_tracked_items(account=report.account) if getattr(it, "protected_holding", False)
        }
        sig_map = {s.code: s for s in report.signals}

        # Overlay live ledger positions & account summary so front-desk holdings/cash
        # reflect newly confirmed trades immediately without waiting for a full snapshot refresh.
        try:
            live_positions = self.db.list_positions(report.account)
            live_prices = (
                self.db.get_latest_prices([p.code for p in live_positions])
                if live_positions
                else {}
            )
            for p in live_positions:
                sig = sig_map.get(p.code)
                if sig is not None and sig.price > 0:
                    live_prices[p.code] = float(sig.price)
            live_summary = self.ledger.get_account_summary(report.account, live_prices)
        except Exception as exc:
            logger.warning("Failed to load live account summary for FrontDecisionDTO: %s", exc)
            live_summary = report.summary

        pos_codes = {p.code for p in live_summary.positions if p.total_shares > 0}

        eff_rel = int(report.release_id or self.release_id or 0)
        conf_map = {
            (c.code, c.side): c
            for c in self.db.list_order_confirmations(
                report.account, report.as_of_date, release_id=eff_rel
            )
        }
        trades_today = self.db.list_trades_on_date(report.account, report.as_of_date)
        filled_by_key: dict[tuple[str, OrderSide], int] = {}
        for tr in trades_today:
            filled_by_key[(tr.code, tr.side)] = filled_by_key.get((tr.code, tr.side), 0) + int(tr.shares)

        is_etf_rotation = (
            self.strategy_key == "etf_rotation" or self.config.strategy.scoring_mode == "etf_rotation"
        )

        actionable: list[dict[str, Any]] = []
        for o in report.orders:
            if not (o.executable and o.delta_shares != 0 and o.side is not None):
                continue
            suggested = abs(int(o.delta_shares))
            conf = conf_map.get((o.code, o.side))
            if conf is not None:
                confirmed = int(conf.confirmed_shares)
                remaining = int(conf.remaining_shares)
                status = str(conf.status)
            else:
                confirmed = filled_by_key.get((o.code, o.side), 0)
                remaining = max(0, suggested - confirmed)
                status = "filled" if remaining == 0 else ("partial" if confirmed > 0 else "pending")
            sig = sig_map.get(o.code)
            engine_type, engine_label = _resolve_etf_engine_info(is_etf_rotation, sig)
            actionable.append(
                {
                    **o.model_dump(),
                    "suggested_shares": suggested,
                    "confirmed_shares": confirmed,
                    "remaining_shares": remaining,
                    "status": status,
                    "protected_holding": o.code in protected_codes,
                    "engine_type": engine_type,
                    "engine_label": engine_label,
                    "etf_premium_rate": sig.etf_premium_rate if sig is not None else None,
                }
            )
        # Sells before buys for clear operator execution sequence
        actionable.sort(key=lambda x: (0 if x.get("side") == "SELL" else 1, -float(x.get("score", 0.0))))

        missing_stop_positions = (
            []
            if is_etf_rotation
            else [
                p
                for p in live_summary.positions
                if p.total_shares > 0
                and (
                    p.code not in sig_map
                    or sig_map[p.code].risk.hard_stop_price is None
                )
            ]
        )
        computed_hard_stops: dict[str, float | None] = {}
        if missing_stop_positions:
            try:
                computed_hard_stops = self.compute_positions_hard_stops(
                    missing_stop_positions,
                    profile_name=report.profile_name,
                )
            except Exception as exc:
                logger.warning("Failed to compute hard stops for live positions: %s", exc)

        total_eq = float(live_summary.total_equity or 0.0)

        # Compute live daily PnL breakdown (account + per-holding) for front-desk display
        all_pnl_codes = sorted(pos_codes | {tr.code for tr in trades_today})
        prev_prices: dict[str, float] = {}
        missing_prev_codes: list[str] = []
        for code in all_pnl_codes:
            sig = sig_map.get(code)
            if sig is not None and float(sig.prev_close or 0.0) > 0.0:
                prev_prices[code] = float(sig.prev_close)
            else:
                missing_prev_codes.append(code)
        if missing_prev_codes:
            try:
                tail_map = self.db.get_tail_bars_batch_df(missing_prev_codes, limit=5)
                for code, df_bars in tail_map.items():
                    if df_bars is None or df_bars.empty:
                        continue
                    prev_rows = df_bars[df_bars["trade_date"].astype(str) < str(report.as_of_date)]
                    if not prev_rows.empty:
                        val = float(prev_rows.iloc[-1]["raw_close"])
                        if val > 0.0:
                            prev_prices[code] = val
            except Exception as exc:
                logger.warning("Failed to load prev_close bars for daily PnL: %s", exc)

        live_daily_pnl = report.daily_pnl
        try:
            live_daily_pnl = self.ledger.compute_daily_pnl_breakdown(
                account=report.account,
                trade_date=report.as_of_date,
                latest_prices=live_prices,
                prev_prices=prev_prices,
            )
        except Exception as exc:
            logger.warning("Failed to compute live daily PnL breakdown for FrontDecisionDTO: %s", exc)

        pos_pnl_map = (
            {pp.code: pp for pp in live_daily_pnl.positions}
            if live_daily_pnl is not None
            else {}
        )
        bought_gross_by_code: dict[str, float] = {}
        for tr in trades_today:
            if tr.side == OrderSide.BUY:
                bought_gross_by_code[tr.code] = bought_gross_by_code.get(tr.code, 0.0) + float(tr.gross_amount)

        def _holding_daily_pnl_fields(code: str) -> dict[str, float | None]:
            pp = pos_pnl_map.get(code)
            if pp is None:
                return {"daily_pnl": None, "daily_pnl_pct": None, "prev_close": prev_prices.get(code)}
            base_mv = float(pp.prev_shares) * float(pp.prev_close) + bought_gross_by_code.get(code, 0.0)
            if base_mv > 0.0:
                pct = round(float(pp.net_pnl) / base_mv, 6)
            else:
                pct = round(float(pp.daily_return), 6)
            return {
                "daily_pnl": round(float(pp.net_pnl), 2),
                "daily_pnl_pct": pct,
                "prev_close": round(float(pp.prev_close), 4) if pp.prev_close > 0 else None,
            }

        holdings = [
            {
                **p.model_dump(),
                **_holding_daily_pnl_fields(p.code),
                "protected_holding": p.code in protected_codes,
                "signal_action": sig_map[p.code].action.value if p.code in sig_map else "",
                "signal_score": sig_map[p.code].score if p.code in sig_map else 0.0,
                "hard_stop_price": (
                    None
                    if is_etf_rotation
                    else (
                        sig_map[p.code].risk.hard_stop_price
                        if (p.code in sig_map and sig_map[p.code].risk.hard_stop_price is not None)
                        else computed_hard_stops.get(p.code)
                    )
                ),
                "trailing_stop_price": (
                    None
                    if is_etf_rotation
                    else (sig_map[p.code].risk.trailing_stop_price if p.code in sig_map else None)
                ),
                "engine_type": _resolve_etf_engine_info(is_etf_rotation, sig_map.get(p.code))[0],
                "engine_label": _resolve_etf_engine_info(is_etf_rotation, sig_map.get(p.code))[1],
                "current_weight": round(float(p.market_value) / total_eq, 4) if total_eq > 0 else 0.0,
                "target_weight": (
                    round(float(sig_map[p.code].breakdown.metrics.get("target_weight_pct", 0.0)) / 100.0, 4)
                    if p.code in sig_map
                    else 0.0
                ),
                "etf_premium_rate": sig_map[p.code].etf_premium_rate if p.code in sig_map else None,
            }
            for p in live_summary.positions
            if p.total_shares > 0
        ]
        candidate_signals = [
            s for s in report.signals if s.code not in pos_codes and s.code not in protected_codes
        ]
        if is_etf_rotation:
            def _etf_candidate_sort_key(s: SignalResult) -> tuple[int, int, float, str]:
                eng_type, _ = _resolve_etf_engine_info(is_etf_rotation, s)
                is_sat = 0 if eng_type == "satellite" else 1
                if is_sat == 0:
                    z_val = float(s.breakdown.metrics.get("sat_zscore", -999.0))
                    can_buy_rank = 0 if s.risk.can_buy_today else 1
                    return (0, can_buy_rank, -z_val, s.code)
                cw = float(s.breakdown.metrics.get("core_weight_pct", 0.0))
                return (1, 0, -cw, s.code)

            ranked = sorted(candidate_signals, key=_etf_candidate_sort_key)[: max(1, int(top_n))]
        else:
            ranked = sorted(
                candidate_signals,
                key=lambda s: (-s.score, s.code),
            )[: max(1, int(top_n))]

        top_candidates = []
        for s in ranked:
            item: dict[str, Any] = {
                "code": s.code,
                "name": s.name,
                "asset_type": s.asset_type.value,
                "action": s.action.value,
                "score": s.score,
                "price": s.price,
                "change_pct": s.change_pct,
                "reasons": list(s.breakdown.reasons[:3]),
            }
            if is_etf_rotation:
                eng_type, eng_label = _resolve_etf_engine_info(is_etf_rotation, s)
                item["etf_engine_type"] = eng_type
                item["etf_engine_label"] = eng_label
                if "sat_zscore" in s.breakdown.metrics:
                    item["sat_zscore"] = round(float(s.breakdown.metrics["sat_zscore"]), 2)
                if "core_weight_pct" in s.breakdown.metrics:
                    item["core_weight_pct"] = round(float(s.breakdown.metrics["core_weight_pct"]), 1)
                item["etf_premium_rate"] = s.etf_premium_rate
                item["can_buy"] = bool(s.risk.can_buy_today)
                item["block_reasons"] = list(s.risk.block_reasons[:2])
            top_candidates.append(item)

        etf_pool_overview = (
            _build_etf_pool_overview(report.signals, pos_codes, actionable)
            if is_etf_rotation
            else None
        )

        catchup_summary: dict[str, Any] | None = None
        if is_etf_rotation:
            try:
                from astock_quant.services.etf_catchup_runner import get_catchup_last_summary

                catchup_summary = get_catchup_last_summary(self.db, report.account)
            except Exception as exc:
                logger.debug("Failed to load ETF catch-up summary: %s", exc)

        account_summary_dict = live_summary.model_dump(exclude={"positions"})
        if live_daily_pnl is not None:
            account_summary_dict["daily_pnl"] = round(float(live_daily_pnl.total_daily_pnl), 2)
            account_summary_dict["daily_pnl_pct"] = round(float(live_daily_pnl.total_daily_return), 6)

        incomplete_codes = (
            list(catchup_summary.get("incomplete_codes") or [])
            if isinstance(catchup_summary, dict)
            else []
        )
        needs_refresh, refresh_reason = _evaluate_decision_freshness(
            as_of_date=report.as_of_date,
            is_intraday_preview=bool(report.is_intraday_preview),
            has_newer_release=has_newer,
            incomplete_codes=incomplete_codes,
            cur_dt=now_cn(),
            calendar=getattr(self.market_data, "calendar", None),
        )

        account_start_date = self.db.get_account_start_date(report.account) or report.as_of_date

        return FrontDecisionDTO(
            account=report.account,
            account_type=live_summary.account_type,
            account_label=live_summary.label,
            auto_fill_mode=live_summary.auto_fill_mode,
            mode=report.mode,
            strategy_key=self.strategy_key or self.config.strategy.scoring_mode,
            profile_name=report.profile_name,
            release_id=report.release_id,
            version_tag=report.version_tag,
            content_hash=report.content_hash,
            has_newer_release=has_newer,
            start_date=account_start_date,
            as_of_date=report.as_of_date,
            generated_at=report.generated_at,
            age_seconds=age_sec,
            is_intraday_preview=report.is_intraday_preview,
            needs_refresh=needs_refresh,
            refresh_reason=refresh_reason,
            account_summary=account_summary_dict,
            market_regime=report.regime.model_dump(),
            dd_guard=report.drawdown_guard.model_dump() if report.drawdown_guard else None,
            pending_corporate_actions=list(report.pending_corporate_actions),
            actionable_orders=actionable,
            holdings=holdings,
            top_candidates=top_candidates,
            etf_pool_overview=etf_pool_overview,
            review_delta=report.review_delta.model_dump() if report.review_delta else None,
            daily_pnl_breakdown=live_daily_pnl.model_dump() if live_daily_pnl else None,
            conditional_orders=list(report.conditional_orders),
            catchup_summary=catchup_summary,
        )

    def _load_latest_decision_index(
        self,
        account: str,
        mode: str = "preclose",
    ) -> _DecisionLookupIndex | None:
        """Load & cache indexed DecisionReport (signals/ranks/orders) validated by lightweight DB metadata."""
        alt_mode = "review" if mode == "preclose" else "preclose"
        candidates: list[tuple[str, int | None]] = [
            (mode, self.release_id),
            (mode, None),
            (alt_mode, self.release_id),
            (alt_mode, None),
        ]
        resolved: tuple[str, int | None, tuple[str, str, int, str]] | None = None
        for m_try, r_try in candidates:
            meta = self.db.get_latest_signal_report_meta(account, mode=m_try, release_id=r_try)
            if meta is not None:
                resolved = (m_try, r_try, meta)
                break
        if resolved is None:
            return None

        m_hit, r_hit, stamp = resolved
        cache_key = (str(self.db.db_path), account, m_hit, r_hit)
        with _REPORT_INDEX_LOCK:
            cached = _REPORT_INDEX_CACHE.get(cache_key)
            if cached is not None and cached.stamp == stamp:
                return cached

        raw = self.db.get_latest_signal_report(account, mode=m_hit, release_id=r_hit)
        if raw is None:
            return None
        try:
            report = DecisionReport.model_validate(raw)
        except Exception as exc:
            logger.warning("Failed to parse stored DecisionReport for lookup: %s", exc)
            return None

        ranked_sigs = sorted(report.signals, key=lambda s: (-s.score, s.code))
        sig_map: dict[str, SignalResult] = {}
        rank_map: dict[str, int] = {}
        for idx, s in enumerate(ranked_sigs, start=1):
            sig_map[s.code] = s
            rank_map[s.code] = idx
        order_map: dict[str, OrderPlan] = {o.code: o for o in report.orders}
        index = _DecisionLookupIndex(
            stamp=stamp,
            report=report,
            sig_map=sig_map,
            rank_map=rank_map,
            order_map=order_map,
            universe_size=len(ranked_sigs),
        )
        with _REPORT_INDEX_LOCK:
            if len(_REPORT_INDEX_CACHE) >= _REPORT_INDEX_MAX_ENTRIES:
                _REPORT_INDEX_CACHE.clear()
            _REPORT_INDEX_CACHE[cache_key] = index
        return index

    def _load_latest_decision_report(
        self,
        account: str,
        mode: str = "preclose",
    ) -> DecisionReport | None:
        """Load the latest stored DecisionReport for (account, mode), falling back cleanly."""
        index = self._load_latest_decision_index(account=account, mode=mode)
        return index.report if index is not None else None

    def search_front_symbols(
        self,
        query: str = "",
        *,
        account: str = "paper",
        mode: str = "preclose",
        limit: int = 20,
    ) -> list[FrontSymbolSearchItemDTO]:
        """Search stocks/ETFs by code, 6-digit suffix, name, or industry with latest score & limit price."""
        q = str(query or "").strip().upper()
        max_items = max(1, min(100, int(limit)))

        tracked = self._collect_tracked_items(account=account)
        watchlist_codes = {it.code for it in tracked if not getattr(it, "protected_holding", False)}
        held_codes = {p.code for p in self.db.list_positions(account) if p.total_shares > 0}
        inst_map = {m.code: m for m in self.db.list_instruments()}

        candidates: dict[str, dict[str, Any]] = {}
        for it in tracked:
            meta = inst_map.get(it.code)
            candidates[it.code] = {
                "code": it.code,
                "name": it.name or (meta.name if meta else it.code),
                "asset_type": it.asset_type,
                "industry": meta.industry if meta else "",
                "in_watchlist": it.code in watchlist_codes,
                "is_held": it.code in held_codes,
            }
        for code, meta in inst_map.items():
            if meta.asset_type == AssetType.INDEX:
                continue
            if code not in candidates:
                candidates[code] = {
                    "code": code,
                    "name": meta.name or code,
                    "asset_type": meta.asset_type,
                    "industry": meta.industry,
                    "in_watchlist": False,
                    "is_held": code in held_codes,
                }

        index = self._load_latest_decision_index(account=account, mode=mode)
        sig_map = index.sig_map if index is not None else {}
        rank_map = index.rank_map if index is not None else {}
        order_map = index.order_map if index is not None else {}

        eff_config = self.config.resolve_effective_config()
        ticks_buf = int(getattr(eff_config.strategy, "limit_price_ticks", 1))

        scored_matches: list[tuple[tuple[int, int, int, float, str], FrontSymbolSearchItemDTO]] = []
        for code, info in candidates.items():
            name_upper = str(info["name"]).upper()
            industry_upper = str(info["industry"]).upper()
            bare_code = code[2:] if len(code) == 8 and code[:2] in ("SH", "SZ", "BJ") else code

            if q:
                if q == code or q == bare_code:
                    match_tier = 0
                elif code.startswith(q) or bare_code.startswith(q):
                    match_tier = 1
                elif q in code or q in name_upper:
                    match_tier = 2
                elif industry_upper and q in industry_upper:
                    match_tier = 3
                else:
                    continue
            else:
                match_tier = 0

            sig = sig_map.get(code)
            order = order_map.get(code)
            score_val = float(sig.score) if sig is not None else None
            sug_limit: float | None = (
                float(order.suggested_limit_price)
                if (order is not None and order.suggested_limit_price is not None)
                else None
            )
            if sug_limit is None and sig is not None and sig.price > 0:
                meta = inst_map.get(code)
                p_tick = (
                    float(meta.price_tick)
                    if (meta is not None and meta.price_tick > 0)
                    else infer_price_tick(sig.asset_type)
                )
                l_pct = (
                    float(meta.limit_pct)
                    if (meta is not None and meta.limit_pct > 0)
                    else default_limit_pct(code, sig.asset_type, sig.name)
                )
                digits = 3 if sig.asset_type == AssetType.ETF else 2
                ref_prev = float(sig.prev_close) if sig.prev_close > 0 else float(sig.price)
                up_px, down_px = calc_limit_prices(ref_prev, l_pct, asset_type=sig.asset_type)
                prefer_sell = (
                    (order is not None and order.side == OrderSide.SELL)
                    or sig.action.value == "SELL"
                )
                delta = -ticks_buf * p_tick if prefer_sell else ticks_buf * p_tick
                sug_limit = round_to_tick(min(up_px, max(down_px, float(sig.price) + delta)), p_tick, digits)

            sort_key = (
                match_tier,
                0 if info["is_held"] else (1 if info["in_watchlist"] else 2),
                0 if order is not None and order.executable else 1,
                -(score_val if score_val is not None else -1.0),
                code,
            )
            scored_matches.append(
                (
                    sort_key,
                    FrontSymbolSearchItemDTO(
                        code=code,
                        name=str(info["name"]),
                        asset_type=info["asset_type"],
                        industry=str(info["industry"]),
                        in_watchlist=bool(info["in_watchlist"]),
                        is_held=bool(info["is_held"]),
                        score=score_val,
                        action=sig.action if sig is not None else None,
                        price=float(sig.price) if sig is not None else None,
                        change_pct=float(sig.change_pct) if sig is not None else None,
                        suggested_limit_price=sug_limit,
                        rank=rank_map.get(code),
                    ),
                )
            )

        scored_matches.sort(key=lambda pair: pair[0])
        return [item for _, item in scored_matches[:max_items]]

    def get_symbol_diagnostics_dto(
        self,
        code: str,
        *,
        account: str = "paper",
        mode: str = "preclose",
        profile_name: str | None = None,
        live_quote: bool = False,
    ) -> FrontSymbolDetailDTO | None:
        """Return on-demand per-symbol diagnostics DTO with score, limit price, stops, and order context."""
        raw_input = str(code or "").strip()
        try:
            norm = normalize_code(raw_input)
        except ValueError:
            matches = self.search_front_symbols(raw_input, account=account, mode=mode, limit=5)
            exact = next((m for m in matches if m.name.upper() == raw_input.upper()), None)
            if exact is None and len(matches) == 1:
                exact = matches[0]
            if exact is None:
                raise
            norm = exact.code

        index = self._load_latest_decision_index(account=account, mode=mode)
        sig: SignalResult | None = index.sig_map.get(norm) if index is not None else None
        pos: Position | None = None
        if sig is not None:
            # Fast path: reuse precomputed SignalResult from the latest DecisionReport
            # instead of reloading 260-day cross-sectional bars for the entire universe.
            pos = next((p for p in self.db.list_positions(account) if p.code == norm), None)
            if pos is not None and pos.total_shares > 0 and pos.avg_cost > 0 and sig.price > 0:
                pos = pos.model_copy(
                    update={
                        "last_price": float(sig.price),
                        "unrealized_pnl_pct": round(float(sig.price) / float(pos.avg_cost) - 1.0, 6),
                    }
                )
        else:
            # Slow fallback only for out-of-universe symbols or when no decision snapshot exists yet.
            _, sig, pos = self.diagnose_symbol(norm, account=account, profile_name=profile_name)
        if sig is None:
            return None

        tracked = self._collect_tracked_items(account=account)
        protected_codes = {
            it.code for it in tracked if getattr(it, "protected_holding", False)
        }
        watchlist_codes = {
            it.code for it in tracked if not getattr(it, "protected_holding", False)
        }
        inst = self.get_instrument(norm)
        eff_config = self.config.resolve_effective_config()
        ticks_buf = int(getattr(eff_config.strategy, "limit_price_ticks", 1))
        max_spread_bps = float(getattr(eff_config.strategy, "max_orderbook_spread_bps", 30.0))
        limit_pct = (
            float(inst.limit_pct)
            if (inst is not None and inst.limit_pct > 0)
            else default_limit_pct(norm, sig.asset_type, sig.name)
        )
        p_tick = (
            float(inst.price_tick)
            if (inst is not None and inst.price_tick > 0)
            else infer_price_tick(sig.asset_type)
        )
        digits = 3 if sig.asset_type == AssetType.ETF else 2

        rank: int | None = index.rank_map.get(norm) if index is not None else None
        universe_size = index.universe_size if index is not None else 0
        order_plan = index.order_map.get(norm) if index is not None else None

        eff_price = float(sig.price)
        eff_change_pct = float(sig.change_pct)
        bid1_price: float | None = order_plan.bid1_price if order_plan is not None else None
        ask1_price: float | None = order_plan.ask1_price if order_plan is not None else None
        spread_bps: float | None = order_plan.spread_bps if order_plan is not None else None
        suggested_limit_price: float | None = (
            order_plan.suggested_limit_price if order_plan is not None else None
        )
        limit_price_note: str = order_plan.limit_price_note if order_plan is not None else ""
        buy_limit_price: float | None = None
        sell_limit_price: float | None = None
        extra_warnings: list[str] = []

        if live_quote:
            wl_item = WatchlistItem(
                code=norm,
                name=sig.name,
                asset_type=sig.asset_type,
                limit_pct=limit_pct,
            )
            try:
                quotes = self.market_data.fetch_realtime_quotes([wl_item])
                quote = quotes.get(norm)
            except Exception as exc:
                logger.warning("Live quote fetch failed for %s: %s", norm, exc)
                quote = None
                extra_warnings.append(f"实时盘口拉取失败，已回退本地收盘价估算：{exc}")
            if quote is not None:
                if quote.price > 0:
                    eff_price = float(quote.price)
                if quote.prev_close > 0 and eff_price > 0:
                    eff_change_pct = round(eff_price / float(quote.prev_close) - 1.0, 6)
                bid1_price = quote.bid1_price
                ask1_price = quote.ask1_price
                spread_bps = quote.spread_bps
                buy_lim, buy_note, buy_warns = compute_suggested_limit_price(
                    side=OrderSide.BUY,
                    quote=quote,
                    ref_price=eff_price,
                    asset_type=sig.asset_type,
                    limit_pct=limit_pct,
                    price_tick=p_tick,
                    ticks_buffer=ticks_buf,
                    max_spread_bps=max_spread_bps,
                )
                sell_lim, sell_note, sell_warns = compute_suggested_limit_price(
                    side=OrderSide.SELL,
                    quote=quote,
                    ref_price=eff_price,
                    asset_type=sig.asset_type,
                    limit_pct=limit_pct,
                    price_tick=p_tick,
                    ticks_buffer=ticks_buf,
                    max_spread_bps=max_spread_bps,
                )
                buy_limit_price = buy_lim
                sell_limit_price = sell_lim
                prefer_sell = (
                    (order_plan is not None and order_plan.side == OrderSide.SELL)
                    or sig.action.value == "SELL"
                )
                if prefer_sell:
                    suggested_limit_price = sell_lim
                    limit_price_note = f"实时盘口·卖出 {sell_note}"
                    extra_warnings.extend(sell_warns)
                else:
                    suggested_limit_price = buy_lim
                    limit_price_note = f"实时盘口·买入 {buy_note}"
                    extra_warnings.extend(buy_warns)

        if eff_price > 0 and (buy_limit_price is None or sell_limit_price is None):
            ref_prev = float(sig.prev_close) if sig.prev_close > 0 else eff_price
            up_px, down_px = calc_limit_prices(ref_prev, limit_pct, asset_type=sig.asset_type)
            est_buy = round_to_tick(min(up_px, max(down_px, eff_price + ticks_buf * p_tick)), p_tick, digits)
            est_sell = round_to_tick(min(up_px, max(down_px, eff_price - ticks_buf * p_tick)), p_tick, digits)
            if buy_limit_price is None:
                buy_limit_price = (
                    suggested_limit_price
                    if (suggested_limit_price is not None and order_plan is not None and order_plan.side == OrderSide.BUY)
                    else est_buy
                )
            if sell_limit_price is None:
                sell_limit_price = (
                    suggested_limit_price
                    if (suggested_limit_price is not None and order_plan is not None and order_plan.side == OrderSide.SELL)
                    else est_sell
                )
            if suggested_limit_price is None:
                prefer_sell = (
                    (order_plan is not None and order_plan.side == OrderSide.SELL)
                    or sig.action.value == "SELL"
                )
                suggested_limit_price = sell_limit_price if prefer_sell else buy_limit_price
                side_label = "卖出" if prefer_sell else "买入"
                sign_label = "-" if prefer_sell else "+"
                limit_price_note = f"参考最新价估算（{side_label} {sign_label}{ticks_buf}tick）"

        merged_warnings = list(dict.fromkeys([*sig.risk.warnings, *extra_warnings]))

        return FrontSymbolDetailDTO(
            code=sig.code,
            name=sig.name,
            asset_type=sig.asset_type,
            action=sig.action,
            score=sig.score,
            price=eff_price,
            change_pct=eff_change_pct,
            as_of_date=sig.trade_date,
            industry=inst.industry if inst is not None else "",
            in_watchlist=sig.code in watchlist_codes,
            rank=rank,
            universe_size=universe_size,
            protected_holding=sig.code in protected_codes,
            suggested_limit_price=suggested_limit_price,
            buy_limit_price=buy_limit_price,
            sell_limit_price=sell_limit_price,
            limit_price_note=limit_price_note,
            bid1_price=bid1_price,
            ask1_price=ask1_price,
            spread_bps=spread_bps,
            position_shares=int(pos.total_shares) if pos is not None else 0,
            available_shares=int(pos.available_shares) if pos is not None else 0,
            avg_cost=float(pos.avg_cost) if (pos is not None and pos.total_shares > 0) else None,
            unrealized_pnl_pct=(
                float(pos.unrealized_pnl_pct) if (pos is not None and pos.total_shares > 0) else None
            ),
            order_side=order_plan.side if order_plan is not None else None,
            suggested_shares=abs(int(order_plan.delta_shares)) if (order_plan is not None and order_plan.executable) else 0,
            target_weight=float(order_plan.target_weight) if order_plan is not None else None,
            hard_stop_price=sig.risk.hard_stop_price,
            trailing_stop_price=sig.risk.trailing_stop_price,
            next_buy_trigger_price=sig.next_buy_trigger_price,
            next_sell_trigger_price=sig.next_sell_trigger_price,
            component_scores=dict(sig.breakdown.component_scores),
            reasons=list(sig.breakdown.reasons),
            block_reasons=list(sig.risk.block_reasons),
            warnings=merged_warnings,
        )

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
