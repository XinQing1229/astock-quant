"""前台精简 DTO 投影、决策新鲜度评估与个股查询服务 Mixin。"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from astock_quant.core.limit_price import compute_suggested_limit_price
from astock_quant.core.time_utils import now_cn
from astock_quant.core.utils import round_to_tick
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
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
from astock_quant.services.etf_pool_overview import (
    _build_etf_pool_overview,
    _resolve_etf_engine_info,
)

logger = logging.getLogger(__name__)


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


class FrontDtoServiceMixin:
    """Front-desk DTO projections, decision freshness evaluation, and symbol lookup."""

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
