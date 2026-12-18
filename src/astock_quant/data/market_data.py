from __future__ import annotations

import json
import logging
import math
import sqlite3
import statistics
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal

import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.core.query_semantics import (
    FillPausedMode,
    apply_bar_query_semantics,
    validate_window_args,
)
from astock_quant.data.calendar_service import TradingCalendarService
from astock_quant.data.corporate_actions import (
    apply_multiplicative_adjustment,
    compute_multiplicative_adj_bars,
    infer_corporate_actions_from_bars,
)
from astock_quant.data.providers import CompositeMarketProvider
from astock_quant.data.quality import validate_bars_on_ingest
from astock_quant.data.symbol import build_instrument_meta, default_limit_pct, detect_asset_type, normalize_code
from astock_quant.models import (
    AssetType,
    DailyBar,
    IntradaySnapshot,
    RealtimeQuote,
    SyncRunReport,
    SyncState,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)

from astock_quant.data.adj_guards import (
    _has_adjustment_drift,
    _has_pathological_adj_drop,
    _is_consistent_cross_source_rescale,
)
from astock_quant.data.intraday_volume import (
    _CLOSE_SEC,
    _ETF_VOLUME_CURVE_POINTS,
    _MAX_VOLUME_SCALE,
    _OPEN_SEC,
    _PRECLOSE_SEC,
    _STOCK_VOLUME_CURVE_POINTS,
    _VOLUME_CURVE_POINTS,
    _interpolate_curve_fraction,
    _parse_time_to_seconds,
    default_volume_curve,
    estimate_intraday_volume_scale,
)

_BAR_COLUMNS = [
    "code",
    "trade_date",
    "raw_open",
    "raw_high",
    "raw_low",
    "raw_close",
    "adj_open",
    "adj_high",
    "adj_low",
    "adj_close",
    "adj_factor",
    "volume",
    "amount",
    "turnover_rate",
    "is_suspended",
]


class MarketDataService:
    """Coordinates SQLite bar cache, incremental/ex-dividend sync, and realtime bar stitching."""

    OVERLAP_CHECK_BARS = 5
    DRIFT_THRESHOLD = 0.001  # 0.1%
    EX_DIV_GAP_THRESHOLD = 0.015  # 1.5%

    def __init__(
        self,
        db: QuantDB,
        config: AppConfig,
        provider: CompositeMarketProvider | None = None,
    ) -> None:
        self.db = db
        self.config = config
        self.provider = provider or CompositeMarketProvider(config.market)
        self.last_sync_errors: dict[str, str] = {}
        self.last_sync_summary: dict[str, object] = {}
        self.last_calendar_sync_source: str = ""
        self.last_calendar_warning: str = ""
        self.last_provider_ca_synced: list[str] = []
        self._source_failure_counts: dict[str, int] = {}
        self._source_health_lock = threading.Lock()
        self._ca_lock = threading.Lock()
        self._bars_cache_lock = threading.Lock()
        self._bars_finalized_cache: OrderedDict[tuple[int, str, str | None, str | None], pd.DataFrame] = OrderedDict()
        self._bars_finalized_cache_maxsize: int = 256
        self.calendar = TradingCalendarService(db)

    def reload_config(self, config: AppConfig) -> None:
        """Refresh config and rebuild default CompositeMarketProvider so network/source settings take effect."""
        self.config = config
        if isinstance(self.provider, CompositeMarketProvider):
            self.provider = CompositeMarketProvider(config.market)
        elif hasattr(self.provider, "config"):
            self.provider.config = config.market

    def _is_multiplicative_mode(self) -> bool:
        return (self.db.get_meta("adj_method", "") or "").strip().lower() == "multiplicative_ca"

    def _official_corporate_actions(self, norm_code: str) -> list:
        return [
            a
            for a in self.db.list_corporate_actions(code=norm_code)
            if a.source in ("provider", "manual")
        ]

    def _refresh_inferred_corporate_actions(self, norm_code: str) -> int:
        cached_df = self.db.get_bars_df(norm_code)
        actions = infer_corporate_actions_from_bars(norm_code, cached_df)
        return self.db.upsert_corporate_actions(actions, overwrite_manual=False)

    def _record_source_success(self, source: str) -> None:
        if not source:
            return
        with self._source_health_lock:
            self._source_failure_counts[source] = 0

    def _record_source_failure(self, source: str) -> None:
        if not source:
            return
        with self._source_health_lock:
            self._source_failure_counts[source] = self._source_failure_counts.get(source, 0) + 1

    def _fetch_and_track_source(
        self,
        *,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        preferred_source: str | None = None,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        bars = self._fetch_history_compat(
            code=code,
            asset_type=asset_type,
            start_date=start_date,
            end_date=end_date,
            preferred_source=preferred_source,
            raw_only=raw_only,
        )
        if preferred_source:
            actual_src = next((b.source for b in bars if b.source), "")
            if not bars or (actual_src and actual_src != preferred_source):
                self._record_source_failure(preferred_source)
        return bars

    def _fetch_history_compat(
        self,
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        preferred_source: str | None = None,
        *,
        raw_only: bool = False,
    ) -> list[DailyBar]:
        kwargs: dict[str, object] = {}
        if preferred_source:
            kwargs["preferred_source"] = preferred_source
        if raw_only:
            kwargs["raw_only"] = True
        if kwargs:
            try:
                return self.provider.fetch_history(
                    code=code,
                    asset_type=asset_type,
                    start_date=start_date,
                    end_date=end_date,
                    **kwargs,
                )
            except TypeError:
                if preferred_source and raw_only:
                    try:
                        return self.provider.fetch_history(
                            code=code,
                            asset_type=asset_type,
                            start_date=start_date,
                            end_date=end_date,
                            preferred_source=preferred_source,
                        )
                    except TypeError:
                        pass
        return self.provider.fetch_history(
            code=code,
            asset_type=asset_type,
            start_date=start_date,
            end_date=end_date,
        )

    def _clean_bars(
        self,
        bars: list[DailyBar],
        asset_type: AssetType,
        known_ca_dates: set[str] | None = None,
    ) -> list[DailyBar]:
        if not bars or not getattr(self.config.market, "validate_on_ingest", True):
            return bars
        rejected: list[tuple[DailyBar, str, str]] = []
        cleaned, issues = validate_bars_on_ingest(
            bars,
            asset_type=asset_type,
            known_ca_dates=known_ca_dates,
            rejected_out=rejected,
        )
        if rejected:
            try:
                self.db.insert_quarantine_rows(
                    [
                        {
                            "code": b.code,
                            "trade_date": b.trade_date,
                            "category": cat,
                            "reason": reason,
                            "source": b.source,
                            "payload": b.model_dump(),
                        }
                        for b, cat, reason in rejected
                    ]
                )
            except Exception as exc:
                logger.warning("Failed to persist quarantine rows: %s", exc)
        for iss in issues:
            if iss.severity in ("ERROR", "WARN"):
                logger.warning("[%s] %s: %s", iss.code or "INGEST", iss.category, iss.message)
        return cleaned

    def reconcile_with_secondary_source(
        self,
        code: str,
        asset_type: AssetType | None = None,
        *,
        lookback_days: int = 20,
        secondary_source: str = "baostock",
        price_tol: float = 0.005,
        vol_tol: float = 0.05,
    ) -> dict[str, object]:
        """Reconcile recent N trading days in DB against a secondary provider (D1-6)."""
        is_idx = asset_type == AssetType.INDEX
        norm_code = normalize_code(code, is_index=is_idx)
        resolved_type = asset_type or detect_asset_type(norm_code)
        tail_df = self.db.get_tail_bars_df(norm_code, limit=max(1, int(lookback_days)))
        if tail_df.empty:
            return {
                "code": norm_code,
                "compared_days": 0,
                "mismatched_days": 0,
                "max_close_diff_pct": 0.0,
                "max_volume_diff_pct": 0.0,
                "discrepancies": [],
            }
        start_dt = str(tail_df.iloc[0]["trade_date"])
        end_dt = str(tail_df.iloc[-1]["trade_date"])
        sec_bars = self._fetch_history_compat(
            code=norm_code,
            asset_type=resolved_type,
            start_date=start_dt,
            end_date=end_dt,
            preferred_source=secondary_source,
            raw_only=(resolved_type == AssetType.STOCK),
        )
        sec_map = {b.trade_date: b for b in sec_bars}
        compared = 0
        max_close_diff = 0.0
        max_vol_diff = 0.0
        discrepancies: list[dict[str, object]] = []
        for row in tail_df.to_dict(orient="records"):
            td = str(row["trade_date"])
            sb = sec_map.get(td)
            if sb is None:
                continue
            compared += 1
            p_close = float(row["raw_close"])
            s_close = float(sb.raw_close)
            c_diff = abs(p_close - s_close) / s_close if s_close > 0.0 else 0.0
            p_vol = float(row["volume"])
            s_vol = float(sb.volume)
            v_diff = abs(p_vol - s_vol) / s_vol if s_vol > 0.0 else 0.0
            max_close_diff = max(max_close_diff, c_diff)
            max_vol_diff = max(max_vol_diff, v_diff)
            if c_diff > price_tol or v_diff > vol_tol:
                discrepancies.append(
                    {
                        "trade_date": td,
                        "primary_close": p_close,
                        "secondary_close": s_close,
                        "close_diff_pct": round(c_diff, 6),
                        "primary_volume": p_vol,
                        "secondary_volume": s_vol,
                        "volume_diff_pct": round(v_diff, 6),
                    }
                )
        return {
            "code": norm_code,
            "secondary_source": secondary_source,
            "compared_days": compared,
            "mismatched_days": len(discrepancies),
            "max_close_diff_pct": round(max_close_diff, 6),
            "max_volume_diff_pct": round(max_vol_diff, 6),
            "discrepancies": discrepancies,
        }

    def reconcile_batch(
        self,
        codes: list[str],
        *,
        held_codes: set[str] | None = None,
        held_lookback_days: int = 20,
        pool_lookback_days: int = 5,
        secondary_source: str = "baostock",
        price_tol: float = 0.005,
        vol_tol: float = 0.05,
        max_pool_sample: int | None = None,
        persist_quarantine: bool = True,
    ) -> dict[str, object]:
        """Run daily secondary-source reconciliation across held (100%, 20d) and pool (5d) symbols (R0-2)."""
        held_set = {normalize_code(c) for c in (held_codes or set()) if c}
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        non_held = [c for c in unique_codes if c not in held_set]
        if max_pool_sample is not None and max_pool_sample >= 0:
            non_held = non_held[: int(max_pool_sample)]

        plan: list[tuple[str, int]] = [(c, held_lookback_days) for c in sorted(held_set)] + [
            (c, pool_lookback_days) for c in non_held
        ]
        checked = 0
        mismatched_symbols: list[str] = []
        mismatched_rows = 0
        errors: dict[str, str] = {}
        discrepancies_by_code: dict[str, list[dict[str, object]]] = {}
        quarantine_batch: list[dict[str, object]] = []

        for sym, lb in plan:
            try:
                res = self.reconcile_with_secondary_source(
                    sym,
                    lookback_days=lb,
                    secondary_source=secondary_source,
                    price_tol=price_tol,
                    vol_tol=vol_tol,
                )
            except Exception as exc:
                errors[sym] = str(exc)
                continue
            checked += 1
            discs = list(res.get("discrepancies") or [])
            if discs:
                mismatched_symbols.append(sym)
                mismatched_rows += len(discs)
                discrepancies_by_code[sym] = discs
                for d in discs:
                    quarantine_batch.append(
                        {
                            "code": sym,
                            "trade_date": str(d.get("trade_date") or ""),
                            "category": "secondary_source_mismatch",
                            "reason": (
                                f"close_diff={float(d.get('close_diff_pct', 0.0)):.2%}, "
                                f"vol_diff={float(d.get('volume_diff_pct', 0.0)):.2%}"
                            ),
                            "source": secondary_source,
                            "payload": d,
                        }
                    )

        if persist_quarantine and quarantine_batch:
            try:
                self.db.insert_quarantine_rows(quarantine_batch)
            except Exception as exc:
                logger.warning("Failed to persist reconciliation quarantine rows: %s", exc)

        self.last_sync_summary["reconcile_checked"] = checked
        self.last_sync_summary["reconcile_mismatched"] = len(mismatched_symbols)
        self.last_sync_summary["reconcile_mismatched_rows"] = mismatched_rows
        return {
            "checked": checked,
            "mismatched_symbols": mismatched_symbols,
            "mismatched_rows": mismatched_rows,
            "errors": errors,
            "discrepancies_by_code": discrepancies_by_code,
        }

    def _ensure_instrument_recorded(self, norm_code: str, asset_type: AssetType) -> None:
        if self.db.get_instrument(norm_code) is not None:
            return
        wl = self.db.get_watchlist_item(norm_code)
        meta = build_instrument_meta(
            code=norm_code,
            name=wl.name if wl else norm_code,
            asset_type=asset_type,
            limit_pct=wl.limit_pct if wl else None,
            benchmark_code=wl.benchmark_code if wl else "",
        )
        self.db.upsert_instrument(meta, overwrite_manual_fields=False)

    def _record_sync_success(self, norm_code: str, asset_type: AssetType, source: str) -> None:
        if source:
            self._record_source_success(source)
        min_dt, max_dt, cnt = self.db.get_bar_date_bounds(norm_code)
        self.db.upsert_sync_state(
            SyncState(
                code=norm_code,
                asset_type=asset_type,
                last_source=source,
                earliest_trade_date=min_dt or "",
                last_trade_date=max_dt or "",
                bar_count=cnt,
                status="ok",
                last_error="",
            )
        )

    def _detect_adj_or_gap(
        self,
        norm_code: str,
        asset_type: AssetType,
        cached_tail: pd.DataFrame,
        fetched_bars: list[DailyBar],
        drift_detected: bool = False,
    ) -> tuple[bool, bool]:
        """Detect whether newly fetched bars show adj_factor jumps or unadjusted single-day price gaps."""
        if asset_type == AssetType.INDEX or not fetched_bars:
            return drift_detected, False

        has_adj_change = bool(drift_detected)
        has_price_gap = False
        ordered = sorted(fetched_bars, key=lambda b: b.trade_date)
        lim_pct = default_limit_pct(norm_code, asset_type)
        gap_thresh = lim_pct + 0.015

        prev_af: float | None = None
        prev_rc: float | None = None
        if cached_tail is not None and not cached_tail.empty:
            first_new_dt = ordered[0].trade_date
            prior_rows = cached_tail[cached_tail["trade_date"].astype(str) < first_new_dt]
            if not prior_rows.empty:
                last_prior = prior_rows.iloc[-1]
                prev_af = float(last_prior["adj_factor"])
                prev_rc = float(last_prior["raw_close"])

        known_ca_dates = {
            act.ex_date for act in self.db.list_corporate_actions(code=norm_code)
        }
        for bar in ordered:
            cur_af = float(bar.adj_factor)
            cur_rc = float(bar.raw_close)
            cur_ro = float(bar.raw_open)
            if prev_af is not None and prev_af > 0.0 and cur_af > 0.0:
                if abs(cur_af / prev_af - 1.0) > 1e-4:
                    has_adj_change = True
            if prev_rc is not None and prev_rc > 0.0 and bar.trade_date not in known_ca_dates:
                open_gap = abs(cur_ro / prev_rc - 1.0) if cur_ro > 0.0 else 0.0
                close_gap = abs(cur_rc / prev_rc - 1.0) if cur_rc > 0.0 else 0.0
                if open_gap > gap_thresh or close_gap > gap_thresh:
                    has_price_gap = True
            if cur_af > 0.0:
                prev_af = cur_af
            if cur_rc > 0.0:
                prev_rc = cur_rc

        return has_adj_change, has_price_gap

    def _should_sync_provider_ca(
        self,
        norm_code: str,
        asset_type: AssetType,
        fetch_provider_ca: bool | None,
        is_held: bool | None,
        has_adj_change: bool,
        has_price_gap: bool,
        as_of_date: str,
    ) -> bool:
        if asset_type == AssetType.INDEX:
            return False
        if fetch_provider_ca is True:
            return True
        if fetch_provider_ca is False:
            return False
        if bool(getattr(self.config.market, "fetch_provider_corporate_actions", False)):
            return True

        mode = str(getattr(self.config.market, "provider_corporate_actions_mode", "on_demand") or "on_demand").strip().lower()
        if mode == "always":
            return True
        if mode == "off":
            return False

        # on_demand: held positions or multiplicative-mode ETFs (at most once per as_of_date) OR detected adj/gap anomalies
        if has_adj_change or has_price_gap:
            return True
        held = is_held if is_held is not None else (norm_code in self.db.list_all_held_codes())
        if held or (asset_type == AssetType.ETF and self._is_multiplicative_mode()):
            last_checked = self.db.get_ca_checked_date(norm_code) or ""
            if last_checked < as_of_date:
                return True
        return False

    def _maybe_sync_provider_ca(
        self,
        norm_code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        fetch_provider_ca: bool | None,
        *,
        is_held: bool | None = None,
        has_adj_change: bool = False,
        has_price_gap: bool = False,
        rebuild_if_retroactive: bool = False,
    ) -> bool:
        if not self._should_sync_provider_ca(
            norm_code=norm_code,
            asset_type=asset_type,
            fetch_provider_ca=fetch_provider_ca,
            is_held=is_held,
            has_adj_change=has_adj_change,
            has_price_gap=has_price_gap,
            as_of_date=end_date,
        ):
            return False
        fn = getattr(self.provider, "fetch_corporate_actions", None)
        if fn is None:
            return False
        try:
            before_official = (
                {
                    (
                        a.ex_date,
                        round(float(a.cash_dividend_per_share), 6),
                        round(float(a.bonus_shares_ratio), 6),
                    )
                    for a in self._official_corporate_actions(norm_code)
                }
                if rebuild_if_retroactive
                else set()
            )
            provider_ca = fn(
                code=norm_code,
                asset_type=asset_type,
                start_date=start_date,
                end_date=end_date,
            )
            if provider_ca:
                if asset_type == AssetType.ETF:
                    aligned_ca = []
                    for act in provider_ca:
                        # Eastmoney F10 / fund_cf_em report ETF split conversion base date T;
                        # secondary-market ex-rights trading starts on the next trading day T+1.
                        if (
                            abs(float(act.bonus_shares_ratio)) > 1e-6
                            and float(act.cash_dividend_per_share) <= 0.0
                            and "ETF官方拆分/折算" in str(act.note or "")
                        ):
                            next_td = self.calendar.get_next_trade_date(act.ex_date, inclusive=False)
                            if next_td:
                                act = act.model_copy(
                                    update={
                                        "ex_date": next_td,
                                        "note": f"{act.note} [折算基准日={act.ex_date}]",
                                    }
                                )
                        aligned_ca.append(act)
                    provider_ca = aligned_ca
                self.db.upsert_corporate_actions(provider_ca, overwrite_manual=False)
                if rebuild_if_retroactive and asset_type in (AssetType.STOCK, AssetType.ETF) and self._is_multiplicative_mode():
                    after_official = {
                        (
                            a.ex_date,
                            round(float(a.cash_dividend_per_share), 6),
                            round(float(a.bonus_shares_ratio), 6),
                        )
                        for a in self._official_corporate_actions(norm_code)
                    }
                    changed_dates = {item[0] for item in (after_official - before_official)}
                    if changed_dates:
                        _, max_bar_dt, bar_cnt = self.db.get_bar_date_bounds(norm_code)
                        if bar_cnt > 0 and max_bar_dt and any(d <= max_bar_dt for d in changed_dates):
                            logger.info(
                                "Retroactive official CA detected for %s (%s <= %s); rebuilding multiplicative bars.",
                                norm_code,
                                sorted(d for d in changed_dates if d <= max_bar_dt),
                                max_bar_dt,
                            )
                            self.rebuild_multiplicative_bars([norm_code], include_inferred_ca=False)
            self.db.set_ca_checked_date(norm_code, end_date)
            with self._ca_lock:
                if norm_code not in self.last_provider_ca_synced:
                    self.last_provider_ca_synced.append(norm_code)
            return True
        except Exception as exc:
            logger.debug("Provider corporate action sync skipped for %s: %s", norm_code, exc)
            return False

    def sync_symbol(
        self,
        code: str,
        asset_type: AssetType | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        force_full: bool = False,
        preferred_source: str | None = None,
        fetch_provider_ca: bool | None = None,
        is_held: bool | None = None,
        allow_drift_full_refresh: bool = True,
        use_multiplicative: bool | None = None,
        *,
        _preloaded_ca_dates: set[str] | None = None,
    ) -> int:
        is_index = asset_type == AssetType.INDEX
        norm_code = normalize_code(code, is_index=is_index)
        resolved_type = asset_type or detect_asset_type(norm_code)
        full_start = start_date or self.config.market.history_start_date
        eff_end = end_date or date.today().strftime("%Y-%m-%d")
        eff_mult = (resolved_type in (AssetType.STOCK, AssetType.ETF)) and (
            self._is_multiplicative_mode()
            if use_multiplicative is None
            else bool(use_multiplicative)
        )

        eff_preferred = preferred_source
        top_hist_provider = (
            getattr(self.provider.history_providers[0], "name", "").lower()
            if getattr(self.provider, "history_providers", None)
            else ""
        )
        if (
            eff_preferred is None
            and not force_full
            and getattr(self.config.market, "source_stickiness", True)
            and not (resolved_type == AssetType.STOCK and top_hist_provider == "hithink")
        ):
            st = self.db.get_sync_state(norm_code)
            if st and st.last_source:
                with self._source_health_lock:
                    fail_cnt = self._source_failure_counts.get(st.last_source, 0)
                if fail_cnt < 3:
                    eff_preferred = st.last_source

        try:
            if force_full:
                raw_bars = self._fetch_and_track_source(
                    code=norm_code,
                    asset_type=resolved_type,
                    start_date=full_start,
                    end_date=eff_end,
                    preferred_source=eff_preferred,
                    raw_only=eff_mult,
                )
                bars = self._clean_bars(raw_bars, resolved_type)
                if bars:
                    src = next((b.source for b in bars if b.source), "")
                    if eff_mult:
                        self._maybe_sync_provider_ca(
                            norm_code,
                            resolved_type,
                            full_start,
                            eff_end,
                            fetch_provider_ca,
                            is_held=is_held,
                            has_adj_change=True,
                        )
                        official_ca = self._official_corporate_actions(norm_code)
                        bars = apply_multiplicative_adjustment(bars, official_ca)
                    upserted = self.db.replace_bars(norm_code, bars, source=src)
                    if upserted > 0:
                        if not eff_mult:
                            self._maybe_sync_provider_ca(
                                norm_code,
                                resolved_type,
                                full_start,
                                eff_end,
                                fetch_provider_ca,
                                is_held=is_held,
                                has_adj_change=True,
                            )
                            self._refresh_inferred_corporate_actions(norm_code)
                        self._ensure_instrument_recorded(norm_code, resolved_type)
                        self._record_sync_success(norm_code, resolved_type, src)
                    return upserted
                return 0

            earliest_cached, latest_date, bar_cnt = self.db.get_bar_date_bounds(norm_code)
            if not latest_date or bar_cnt == 0:
                raw_bars = self._fetch_and_track_source(
                    code=norm_code,
                    asset_type=resolved_type,
                    start_date=full_start,
                    end_date=eff_end,
                    preferred_source=eff_preferred,
                    raw_only=eff_mult,
                )
                bars = self._clean_bars(raw_bars, resolved_type)
                if not bars:
                    return 0
                src = next((b.source for b in bars if b.source), "")
                has_adj_chg, has_px_gap = self._detect_adj_or_gap(
                    norm_code, resolved_type, pd.DataFrame(), bars, drift_detected=False
                )
                if eff_mult:
                    self._maybe_sync_provider_ca(
                        norm_code,
                        resolved_type,
                        full_start,
                        eff_end,
                        fetch_provider_ca,
                        is_held=is_held,
                        has_adj_change=False,
                        has_price_gap=has_px_gap,
                    )
                    official_ca = self._official_corporate_actions(norm_code)
                    bars = apply_multiplicative_adjustment(bars, official_ca)
                upserted = self.db.upsert_bars(bars, source=src)
                if upserted > 0:
                    if not eff_mult:
                        self._maybe_sync_provider_ca(
                            norm_code,
                            resolved_type,
                            full_start,
                            eff_end,
                            fetch_provider_ca,
                            is_held=is_held,
                            has_adj_change=has_adj_chg,
                            has_price_gap=has_px_gap,
                        )
                        self._refresh_inferred_corporate_actions(norm_code)
                    self._ensure_instrument_recorded(norm_code, resolved_type)
                    self._record_sync_success(norm_code, resolved_type, src)
                return upserted

            # D0-3: Only skip network fetch when trading_calendar covers eff_end (not stale).
            latest_cal_all = self.calendar.get_latest_trade_date()
            latest_cal = self.calendar.get_previous_trade_date(eff_end, inclusive=True)
            cal_covers_end = (latest_cal_all is not None) and (latest_cal_all >= eff_end)
            if (
                cal_covers_end
                and latest_cal is not None
                and latest_date >= latest_cal
                and not (start_date and earliest_cached and start_date < earliest_cached)
            ):
                self._ensure_instrument_recorded(norm_code, resolved_type)
                if self.db.get_sync_state(norm_code) is None:
                    self._record_sync_success(norm_code, resolved_type, eff_preferred or "")
                self._maybe_sync_provider_ca(
                    norm_code,
                    resolved_type,
                    earliest_cached or full_start,
                    eff_end,
                    fetch_provider_ca,
                    is_held=is_held,
                    rebuild_if_retroactive=eff_mult,
                )
                return 0

            cached_tail = self.db.get_tail_bars_df(norm_code, limit=self.OVERLAP_CHECK_BARS)
            overlap_start = (
                str(cached_tail.iloc[0]["trade_date"])
                if not cached_tail.empty
                else latest_date
            )

            backfill_earlier = bool(start_date and earliest_cached and start_date < earliest_cached)
            if backfill_earlier:
                fetch_start = str(start_date)
            elif eff_mult:
                fetch_start = latest_date
            else:
                fetch_start = overlap_start

            known_ca_dates = (
                set(_preloaded_ca_dates)
                if _preloaded_ca_dates is not None
                else {a.ex_date for a in self.db.list_corporate_actions(code=norm_code)}
            )
            raw_fetched = self._fetch_and_track_source(
                code=norm_code,
                asset_type=resolved_type,
                start_date=fetch_start,
                end_date=eff_end,
                preferred_source=eff_preferred,
                raw_only=eff_mult,
            )
            fetched = self._clean_bars(raw_fetched, resolved_type, known_ca_dates=known_ca_dates)
            if not fetched:
                return 0

            if eff_mult:
                src = next((b.source for b in fetched if b.source), "")
                if backfill_earlier:
                    self._maybe_sync_provider_ca(
                        norm_code,
                        resolved_type,
                        fetch_start,
                        eff_end,
                        fetch_provider_ca,
                        is_held=is_held,
                        has_adj_change=True,
                    )
                    upserted = self.db.upsert_bars(fetched, source=src)
                    self.rebuild_multiplicative_bars([norm_code], include_inferred_ca=False)
                    self._ensure_instrument_recorded(norm_code, resolved_type)
                    self._record_sync_success(norm_code, resolved_type, src)
                    return upserted

                new_bars = [b for b in fetched if b.trade_date > latest_date]
                if not new_bars:
                    if src and (not eff_preferred or src == eff_preferred):
                        self._record_source_success(src)
                    self._ensure_instrument_recorded(norm_code, resolved_type)
                    if self.db.get_sync_state(norm_code) is None:
                        self._record_sync_success(norm_code, resolved_type, src or eff_preferred or "")
                    return 0

                _, has_px_gap = self._detect_adj_or_gap(
                    norm_code, resolved_type, cached_tail, new_bars, drift_detected=False
                )
                ca_synced = self._maybe_sync_provider_ca(
                    norm_code,
                    resolved_type,
                    latest_date,
                    eff_end,
                    fetch_provider_ca,
                    is_held=is_held,
                    has_adj_change=False,
                    has_price_gap=has_px_gap,
                    rebuild_if_retroactive=True,
                )
                if ca_synced:
                    refreshed_tail = self.db.get_tail_bars_df(norm_code, limit=1)
                    if not refreshed_tail.empty:
                        cached_tail = refreshed_tail
                last_row = cached_tail.iloc[-1]
                last_af = float(last_row["adj_factor"])
                if not (math.isfinite(last_af) and last_af > 0.0):
                    last_af = 1.0
                last_rc = float(last_row["raw_close"])
                official_ca = self._official_corporate_actions(norm_code)
                adj_new_bars = apply_multiplicative_adjustment(
                    new_bars,
                    official_ca,
                    initial_adj_factor=last_af,
                    prev_raw_close=last_rc,
                )
                upserted = self.db.upsert_bars(adj_new_bars, source=src)
                if upserted > 0:
                    self._ensure_instrument_recorded(norm_code, resolved_type)
                    self._record_sync_success(norm_code, resolved_type, src)
                return upserted

            # D0-4: Reject pathological adj_factor collapse (>50% or reset to 1.0) instead of full refresh;
            # first attempt clean fallback across alternative history providers before failing closed.
            if resolved_type != AssetType.INDEX and _has_pathological_adj_drop(
                cached_tail,
                fetched,
                known_ca_dates=known_ca_dates,
                allow_cross_source_rescale=allow_drift_full_refresh,
            ):
                bad_src = next((b.source for b in fetched if b.source), eff_preferred or "")
                self._record_source_failure(bad_src)
                recovered_bars: list[DailyBar] | None = None
                skip_for_etf = {"hithink", "baostock"} if resolved_type == AssetType.ETF else set()
                alt_providers = [
                    p
                    for p in (getattr(self.provider, "history_providers", None) or [])
                    if getattr(p, "name", "").lower()
                    and getattr(p, "name", "").lower() != str(bad_src).lower()
                    and getattr(p, "name", "").lower() not in skip_for_etf
                ]
                for alt_p in alt_providers:
                    alt_name = str(getattr(alt_p, "name", ""))
                    try:
                        alt_raw = alt_p.fetch_history(
                            code=norm_code,
                            asset_type=resolved_type,
                            start_date=fetch_start,
                            end_date=eff_end,
                        )
                        alt_clean = self._clean_bars(
                            alt_raw, resolved_type, known_ca_dates=known_ca_dates
                        )
                        if alt_clean and not _has_pathological_adj_drop(
                            cached_tail,
                            alt_clean,
                            known_ca_dates=known_ca_dates,
                            allow_cross_source_rescale=allow_drift_full_refresh,
                        ):
                            logger.info(
                                "Recovered %s from pathological adj_factor batch (%s) using fallback source %s.",
                                norm_code,
                                bad_src,
                                alt_name,
                            )
                            recovered_bars = alt_clean
                            eff_preferred = alt_name
                            break
                    except Exception as alt_exc:
                        logger.debug(
                            "Fallback history source %s failed for %s: %s",
                            alt_name,
                            norm_code,
                            alt_exc,
                        )
                if recovered_bars is not None:
                    fetched = recovered_bars
                else:
                    logger.error(
                        "Pathological adj_factor drop detected for %s; rejecting dirty batch without full refresh.",
                        norm_code,
                    )
                    raise RuntimeError(f"复权因子异常下跌/归1，已拦截脏批次 ({norm_code})")

            if allow_drift_full_refresh and _has_adjustment_drift(
                cached_tail, fetched, drift_threshold=self.DRIFT_THRESHOLD
            ):
                fetched_src = next((b.source for b in fetched if b.source), "")
                full_preferred = fetched_src or eff_preferred
                logger.warning(
                    "Ex-dividend/adjustment drift (>0.1%%) detected for %s; triggering full refresh from %s (source=%s).",
                    norm_code,
                    full_start,
                    full_preferred or "auto",
                )
                raw_full = self._fetch_and_track_source(
                    code=norm_code,
                    asset_type=resolved_type,
                    start_date=full_start,
                    end_date=eff_end,
                    preferred_source=full_preferred,
                )
                full_bars = self._clean_bars(raw_full, resolved_type)
                if full_bars:
                    src = next((b.source for b in full_bars if b.source), "")
                    upserted = self.db.replace_bars(norm_code, full_bars, source=src)
                    if upserted > 0:
                        self._maybe_sync_provider_ca(
                            norm_code,
                            resolved_type,
                            full_start,
                            eff_end,
                            fetch_provider_ca,
                            is_held=is_held,
                            has_adj_change=True,
                        )
                        self._refresh_inferred_corporate_actions(norm_code)
                        self._ensure_instrument_recorded(norm_code, resolved_type)
                        self._record_sync_success(norm_code, resolved_type, src)
                    return upserted
                return 0

            has_adj_chg, has_px_gap = self._detect_adj_or_gap(
                norm_code, resolved_type, cached_tail, fetched, drift_detected=False
            )
            src = next((b.source for b in fetched if b.source), "")
            upserted = self.db.upsert_bars(fetched, source=src)
            if upserted > 0:
                self._maybe_sync_provider_ca(
                    norm_code,
                    resolved_type,
                    fetch_start,
                    eff_end,
                    fetch_provider_ca,
                    is_held=is_held,
                    has_adj_change=has_adj_chg,
                    has_price_gap=has_px_gap,
                )
                self._refresh_inferred_corporate_actions(norm_code)
                self._ensure_instrument_recorded(norm_code, resolved_type)
                self._record_sync_success(norm_code, resolved_type, src)
            return upserted
        except Exception as exc:
            if eff_preferred:
                self._record_source_failure(eff_preferred)
            try:
                min_dt, max_dt, cnt = self.db.get_bar_date_bounds(norm_code)
                self.db.upsert_sync_state(
                    SyncState(
                        code=norm_code,
                        asset_type=resolved_type,
                        last_source=eff_preferred or "",
                        earliest_trade_date=min_dt or "",
                        last_trade_date=max_dt or "",
                        bar_count=cnt,
                        status="error",
                        last_error=str(exc)[:500],
                    )
                )
            except (sqlite3.Error, OSError, ValueError) as persist_exc:
                logger.warning(
                    "Failed to persist error sync state for %s: %s",
                    norm_code,
                    persist_exc,
                )
            raise

    def sync_market_data(
        self,
        items: list[WatchlistItem],
        include_benchmark: bool = True,
        force_full: bool = False,
        preferred_source: str | None = None,
        max_workers: int | None = None,
        sync_calendar_online: bool = True,
        held_codes: set[str] | None = None,
        retry_failed: bool = True,
        batch_size: int = 100,
        should_yield: Callable[[], bool] | None = None,
        end_date: str | None = None,
    ) -> SyncRunReport:
        """Stateless batch market-data sync with <=100-symbol chunking and trading-window yield."""
        started_t = time.perf_counter()
        results: dict[str, int] = {}
        run_errors: dict[str, str] = {}
        targets: list[tuple[str, AssetType]] = []
        seen: set[str] = set()

        if sync_calendar_online:
            self.ensure_trading_calendar(online=True)

        if include_benchmark:
            bench_codes: list[str] = []
            if self.config.market.benchmark_code:
                bench_codes.append(self.config.market.benchmark_code)
            style_bms = getattr(self.config.market, "style_benchmarks", None) or {}
            for bm_code in style_bms.values():
                if bm_code:
                    bench_codes.append(bm_code)
            for bm_code in bench_codes:
                bench = normalize_code(bm_code, is_index=True)
                if bench not in seen:
                    targets.append((bench, AssetType.INDEX))
                    seen.add(bench)

        for item in items:
            norm = normalize_code(item.code, is_index=(item.asset_type == AssetType.INDEX))
            if norm not in seen:
                targets.append((norm, item.asset_type))
                seen.add(norm)

        if not targets:
            with self._source_health_lock:
                src_health = dict(self._source_failure_counts)
            return SyncRunReport(
                total=0,
                succeeded=0,
                failed=0,
                retried_succeeded=0,
                elapsed_sec=0.0,
                counts={},
                errors={},
                source_health=src_health,
            )

        eff_held_codes = held_codes if held_codes is not None else self.db.list_all_held_codes()
        workers = max(1, int(max_workers or getattr(self.config.market, "sync_max_workers", 4)))
        eff_batch_size = max(1, min(100, int(batch_size or 100)))
        err_lock = threading.Lock()
        failed_targets: list[tuple[str, AssetType]] = []
        yielded_for_window = False
        remaining_codes: list[str] = []
        batches_completed = 0

        # Hoist repeated read-only DB queries once for the entire batch
        self.calendar.refresh()
        preloaded_mult = self._is_multiplicative_mode()
        ca_batch_map = self.db.list_corporate_actions_batch([c for c, _ in targets])
        preloaded_ca_dates_map = {
            c: {a.ex_date for a in acts} for c, acts in ca_batch_map.items()
        }

        def _run_one(norm_code: str, asset_type: AssetType) -> tuple[str, int]:
            try:
                cnt = self.sync_symbol(
                    code=norm_code,
                    asset_type=asset_type,
                    end_date=end_date,
                    force_full=force_full,
                    preferred_source=preferred_source,
                    is_held=(norm_code in eff_held_codes),
                    use_multiplicative=preloaded_mult,
                    _preloaded_ca_dates=preloaded_ca_dates_map.get(norm_code, set()),
                )
                return norm_code, cnt
            except Exception as exc:
                logger.warning("Failed to sync %s: %s", norm_code, exc)
                with err_lock:
                    run_errors[norm_code] = str(exc)
                    failed_targets.append((norm_code, asset_type))
                return norm_code, 0

        for offset in range(0, len(targets), eff_batch_size):
            if should_yield is not None and should_yield():
                yielded_for_window = True
                remaining_codes = [c for c, _ in targets[offset:]]
                break
            chunk = targets[offset : offset + eff_batch_size]
            if workers > 1 and len(chunk) > 1:
                chunk_res: dict[str, int] = {}
                with ThreadPoolExecutor(max_workers=min(workers, len(chunk))) as pool:
                    futures = [pool.submit(_run_one, c, t) for c, t in chunk]
                    for fut in as_completed(futures):
                        code_done, cnt_done = fut.result()
                        chunk_res[code_done] = cnt_done
                for c, _ in chunk:
                    results[c] = chunk_res.get(c, 0)
            else:
                for norm_code, asset_type in chunk:
                    code_done, cnt_done = _run_one(norm_code, asset_type)
                    results[code_done] = cnt_done
            batches_completed += 1

        retried_succeeded = 0
        if retry_failed and failed_targets and not yielded_for_window:
            retry_list = list(dict.fromkeys(failed_targets))
            failed_targets.clear()
            delay = max(0.05, float(getattr(self.config.market, "request_delay_sec", 0.25)))
            time.sleep(min(1.0, delay))
            for idx, (norm_code, asset_type) in enumerate(retry_list):
                if should_yield is not None and should_yield():
                    yielded_for_window = True
                    remaining_codes.extend(c for c, _ in retry_list[idx:])
                    break
                run_errors.pop(norm_code, None)
                _, cnt_retry = _run_one(norm_code, asset_type)
                results[norm_code] = cnt_retry
                if norm_code not in run_errors:
                    retried_succeeded += 1

        if self.db.get_latest_trading_date() is None:
            self.sync_trading_calendar(online=False)

        if sum(results.values()) > 0 and hasattr(self.db, "warm_bars_sidecar_async"):
            self.db.warm_bars_sidecar_async()

        elapsed_sec = round(time.perf_counter() - started_t, 3)
        with self._source_health_lock:
            src_health = dict(self._source_failure_counts)
        processed_count = len(results)
        succeeded_count = max(0, processed_count - len(run_errors))
        return SyncRunReport(
            total=len(targets),
            succeeded=succeeded_count,
            failed=len(run_errors),
            retried_succeeded=retried_succeeded,
            elapsed_sec=elapsed_sec,
            counts=results,
            errors=dict(run_errors),
            source_health=src_health,
            yielded_for_window=yielded_for_window,
            remaining_codes=remaining_codes,
            batches_completed=batches_completed,
        )

    def sync_all(
        self,
        items: list[WatchlistItem],
        include_benchmark: bool = True,
        force_full: bool = False,
        preferred_source: str | None = None,
        max_workers: int | None = None,
        sync_calendar_online: bool = True,
        held_codes: set[str] | None = None,
        retry_failed: bool = True,
    ) -> dict[str, int]:
        with self._ca_lock:
            self.last_provider_ca_synced = []
        report = self.sync_market_data(
            items=items,
            include_benchmark=include_benchmark,
            force_full=force_full,
            preferred_source=preferred_source,
            max_workers=max_workers,
            sync_calendar_online=sync_calendar_online,
            held_codes=held_codes,
            retry_failed=retry_failed,
            batch_size=100,
            should_yield=None,
        )
        self.last_sync_errors = dict(report.errors)
        self.last_sync_summary = {
            "total": report.total,
            "succeeded": report.succeeded,
            "failed": report.failed,
            "retried_succeeded": report.retried_succeeded,
            "reconcile_mismatched": 0,
            "elapsed_sec": report.elapsed_sec,
            "source_health": dict(report.source_health),
            "errors": dict(report.errors),
        }
        if report.total >= 20 or report.errors:
            logger.info(
                "sync_all completed: %d/%d ok (retried=%d, failed=%d) in %.2fs",
                report.succeeded,
                report.total,
                report.retried_succeeded,
                report.failed,
                report.elapsed_sec,
            )
        return dict(report.counts)

    def sync_trading_calendar(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        online: bool = True,
    ) -> int:
        """Populate trading_calendar from online provider or fallback to local benchmark bars."""
        eff_start = start_date or self.config.market.history_start_date
        dates: list[str] = []
        self.last_calendar_warning = ""
        if online:
            fn = getattr(self.provider, "fetch_trading_calendar", None)
            if fn is not None:
                try:
                    dates = fn(start_date=eff_start, end_date=end_date)
                    if dates:
                        self.last_calendar_sync_source = "online"
                    else:
                        self.last_calendar_warning = "在线交易日历返回空列表，已降级为本地基准历史日期反推（可能缺少今日及未来交易日）"
                except Exception as exc:
                    logger.warning("Online trading calendar fetch failed: %s", exc)
                    self.last_calendar_warning = (
                        f"在线交易日历拉取失败({exc})，已降级为本地基准历史日期反推（可能缺少今日及未来交易日）"
                    )
                    dates = []
        if not dates:
            bench = normalize_code(self.config.market.benchmark_code, is_index=True)
            bdf = self.db.get_bars_df(bench, start_date=eff_start, end_date=end_date)
            if not bdf.empty:
                dates = [str(d) for d in bdf["trade_date"].tolist()]
                self.last_calendar_sync_source = "offline"
            else:
                self.last_calendar_sync_source = "none"
        if not dates:
            return 0
        written = self.db.upsert_trading_calendar(dates)
        self.calendar.refresh()
        return written

    def ensure_trading_calendar(
        self,
        target_year: int | None = None,
        reference_date: str | None = None,
        force_online: bool = False,
        online: bool = True,
    ) -> tuple[bool, list[str]]:
        """Ensure `trading_calendar` covers through year-end (online refresh with offline fallback)."""
        ref_dt = (reference_date or date.today().isoformat())[:10]
        try:
            yr = int(target_year) if target_year is not None else int(ref_dt[:4])
        except (TypeError, ValueError):
            yr = date.today().year
        year_end_floor = f"{yr}-12-20"
        latest_cal = self.db.get_latest_trading_date()
        if (
            not force_online
            and latest_cal is not None
            and latest_cal >= year_end_floor
            and latest_cal >= ref_dt
        ):
            return True, []

        warnings: list[str] = []
        cnt = self.sync_trading_calendar(
            start_date=self.config.market.history_start_date,
            end_date=None,
            online=online,
        )
        if self.last_calendar_warning:
            warnings.append(self.last_calendar_warning)
        after_cal = self.db.get_latest_trading_date()
        ok_online = self.last_calendar_sync_source == "online" and cnt > 0 and (after_cal or "") >= ref_dt
        if not ok_online and not warnings and online:
            warnings.append("交易日历未覆盖当年及未来交易日，当前使用本地缓存日历")
        return ok_online, warnings

    def backfill_corporate_actions(
        self,
        codes: list[str] | None = None,
        fetch_provider: bool = False,
    ) -> dict[str, int]:
        """Backfill corporate_actions, instruments, sync_state, and trading_calendar from stored bars."""
        target_codes = list(dict.fromkeys(c for c in (codes or self.db.list_bar_codes()) if c))
        wl_map = {item.code: item for item in self.db.list_watchlist(enabled_only=False)}

        total_ca = 0
        total_inst = 0
        total_state = 0

        for code in target_codes:
            wl = wl_map.get(code)
            atype = wl.asset_type if wl else detect_asset_type(code)
            df = self.db.get_bars_df(code)
            if df.empty:
                continue

            min_dt = str(df.iloc[0]["trade_date"])
            max_dt = str(df.iloc[-1]["trade_date"])
            cnt = len(df)

            if fetch_provider and atype != AssetType.INDEX:
                self._maybe_sync_provider_ca(code, atype, min_dt, max_dt, fetch_provider_ca=True)

            actions = infer_corporate_actions_from_bars(code, df)
            total_ca += self.db.upsert_corporate_actions(actions, overwrite_manual=False)

            meta = build_instrument_meta(
                code=code,
                name=wl.name if wl else code,
                asset_type=atype,
                limit_pct=wl.limit_pct if wl else None,
                benchmark_code=wl.benchmark_code if wl else "",
                list_date=min_dt,
            )
            self.db.upsert_instrument(meta, overwrite_manual_fields=False)
            total_inst += 1

            src = ""
            if "source" in df.columns:
                non_empty = [str(s) for s in df["source"].tolist() if s]
                if non_empty:
                    src = non_empty[-1]
            existing_state = self.db.get_sync_state(code)
            if not src and existing_state and existing_state.last_source:
                src = existing_state.last_source
            self.db.upsert_sync_state(
                SyncState(
                    code=code,
                    asset_type=atype,
                    last_source=src,
                    earliest_trade_date=min_dt,
                    last_trade_date=max_dt,
                    bar_count=cnt,
                    status="ok",
                    last_error="",
                )
            )
            total_state += 1

        cal_cnt = self.sync_trading_calendar(online=fetch_provider)
        self.db.set_meta("corporate_actions_backfilled", "1")
        return {
            "symbols": len(target_codes),
            "corporate_actions": total_ca,
            "instruments": total_inst,
            "sync_states": total_state,
            "calendar_days": cal_cnt,
        }

    def rebuild_multiplicative_bars(
        self,
        codes: list[str] | None = None,
        *,
        include_inferred_ca: bool = False,
    ) -> dict[str, int]:
        """Rebuild stock & ETF daily_bars using standard multiplicative adjustment from raw OHLC + CA (D0-2)."""
        target_codes = list(dict.fromkeys(c for c in (codes or self.db.list_bar_codes()) if c))
        wl_map = {item.code: item for item in self.db.list_watchlist(enabled_only=False)}
        ca_batch = self.db.list_corporate_actions_batch(target_codes)

        rebuilt_symbols = 0
        rebuilt_rows = 0
        skipped_non_stock = 0

        for code in target_codes:
            wl = wl_map.get(code)
            atype = wl.asset_type if wl else detect_asset_type(code)
            if atype == AssetType.INDEX:
                skipped_non_stock += 1
                continue
            df = self.db.get_bars_df(code)
            if df.empty:
                continue

            stored_ca = ca_batch.get(code, [])
            if include_inferred_ca:
                use_ca = stored_ca
            else:
                use_ca = [a for a in stored_ca if a.source in ("provider", "manual")]

            rebuilt_df = compute_multiplicative_adj_bars(df, use_ca)
            bars: list[DailyBar] = []
            for r in rebuilt_df.to_dict(orient="records"):
                bars.append(
                    DailyBar(
                        code=code,
                        trade_date=str(r["trade_date"]),
                        raw_open=float(r["raw_open"]),
                        raw_high=float(r["raw_high"]),
                        raw_low=float(r["raw_low"]),
                        raw_close=float(r["raw_close"]),
                        adj_open=float(r["adj_open"]),
                        adj_high=float(r["adj_high"]),
                        adj_low=float(r["adj_low"]),
                        adj_close=float(r["adj_close"]),
                        adj_factor=float(r["adj_factor"]),
                        volume=float(r.get("volume") or 0.0),
                        amount=float(r.get("amount") or 0.0),
                        turnover_rate=(
                            None
                            if pd.isna(r.get("turnover_rate"))
                            else float(r["turnover_rate"])
                        ),
                        is_suspended=bool(r.get("is_suspended", False)),
                        source=str(r.get("source") or ""),
                    )
                )
            if bars:
                src = next((b.source for b in reversed(bars) if b.source), "")
                rebuilt_rows += self.db.replace_bars(code, bars, source=src)
                rebuilt_symbols += 1

        self.db.set_meta("adj_method", "multiplicative_ca")
        if rebuilt_rows > 0 and hasattr(self.db, "warm_bars_sidecar_async"):
            self.db.warm_bars_sidecar_async()
        return {
            "symbols_rebuilt": rebuilt_symbols,
            "rows_rebuilt": rebuilt_rows,
            "skipped_non_stock": skipped_non_stock,
        }

    def _get_volume_curve(self, asset_type: AssetType) -> list[tuple[int, float]]:
        key = f"volume_curve_calibrated:{asset_type.value}"
        raw = self.db.get_meta(key)
        if raw:
            try:
                data = json.loads(raw)
                pts = [(int(t), float(f)) for t, f in data]
                if len(pts) >= 4:
                    return pts
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                logger.debug("Ignoring malformed calibrated volume curve %s: %s", key, exc)
        return default_volume_curve(asset_type)

    def calibrate_intraday_volume_curves(
        self,
        min_samples_per_bucket: int = 5,
    ) -> dict[str, dict[str, object]]:
        """Calibrate STOCK & ETF U-shaped volume curves from archived intraday_snapshots vs daily_bars."""
        snaps = self.db.list_intraday_snapshots(limit=10000)
        if not snaps:
            return {}

        codes = list({s.code for s in snaps})
        dates = [s.trade_date for s in snaps]
        bars_map = self.db.get_bars_batch_df(codes, start_date=min(dates), end_date=max(dates))
        actual_vol: dict[tuple[str, str], float] = {}
        for code, df in bars_map.items():
            if df.empty:
                continue
            for row in df.to_dict(orient="records"):
                vol = float(row.get("volume") or 0.0)
                if vol > 0.0:
                    actual_vol[(code, str(row["trade_date"]))] = vol

        summary: dict[str, dict[str, object]] = {}
        for atype in (AssetType.STOCK, AssetType.ETF):
            base_curve = default_volume_curve(atype)
            # Only interior anchors (strictly between 09:30 open=0.0 and 15:00 close=1.0) are calibrated
            anchor_secs = [t for t, _ in base_curve[1:-1]]
            buckets: dict[int, list[float]] = {sec: [] for sec in anchor_secs}
            paired_samples: list[tuple[int, float]] = []

            for s in snaps:
                if detect_asset_type(s.code) != atype:
                    continue
                sec = _parse_time_to_seconds(s.quote_time)
                if sec is None or sec <= _OPEN_SEC or sec >= _CLOSE_SEC:
                    continue
                full_v = actual_vol.get((s.code, s.trade_date), 0.0)
                if full_v <= 0.0 or s.volume <= 0.0:
                    continue
                obs_frac = max(0.02, min(1.0, float(s.volume) / full_v))
                paired_samples.append((sec, obs_frac))
                nearest_sec = min(anchor_secs, key=lambda a: abs(a - sec))
                if abs(nearest_sec - sec) <= 900:  # within 15 minutes of bucket anchor
                    buckets[nearest_sec].append(obs_frac)

            if not paired_samples:
                continue

            before_mae = statistics.fmean(
                abs(_interpolate_curve_fraction(sec, base_curve) - frac)
                for sec, frac in paired_samples
            )

            new_curve = list(base_curve)
            updated_buckets = 0
            for idx in range(1, len(new_curve) - 1):
                t_sec, old_f = new_curve[idx]
                # Keep 13:00 equal to 11:30 (lunch break flat)
                if t_sec == 13 * 3600:
                    new_curve[idx] = (t_sec, new_curve[idx - 1][1])
                    continue
                obs = buckets.get(t_sec, [])
                if len(obs) >= min_samples_per_bucket:
                    med = float(statistics.median(obs))
                    blended = round(max(0.05, min(0.99, 0.3 * old_f + 0.7 * med)), 4)
                    new_curve[idx] = (t_sec, blended)
                    updated_buckets += 1

            # Enforce monotonicity across trading day
            for idx in range(1, len(new_curve) - 1):
                prev_f = new_curve[idx - 1][1]
                cur_t, cur_f = new_curve[idx]
                if cur_t == 13 * 3600:
                    new_curve[idx] = (cur_t, prev_f)
                elif cur_f < prev_f:
                    new_curve[idx] = (cur_t, prev_f)

            after_mae = statistics.fmean(
                abs(_interpolate_curve_fraction(sec, new_curve) - frac)
                for sec, frac in paired_samples
            )
            if updated_buckets > 0 and after_mae <= before_mae + 1e-6:
                self.db.set_meta(
                    f"volume_curve_calibrated:{atype.value}",
                    json.dumps(new_curve),
                )
            summary[atype.value] = {
                "samples": len(paired_samples),
                "updated_buckets": updated_buckets,
                "before_mae": round(before_mae, 4),
                "after_mae": round(after_mae, 4),
                "curve": new_curve,
            }
        return summary

    def calibrate_symbol_intraday_volume_ratio(
        self,
        code: str,
        quote_time: str = "14:30:00",
        *,
        as_of_date: str | None = None,
        lookback_days: int = 20,
        min_samples: int = 10,
        window_sec: int = 900,
    ) -> dict[str, object]:
        """Calibrate per-symbol cumulative intraday volume ratio (e.g. 14:30) from past 20D snapshots.

        Strictly causal: only uses snapshots with trade_date < as_of_date (when provided) paired with
        finalized daily_bars.volume. When valid samples < min_samples, falls back to the asset-class
        U-shaped volume curve and explicitly marks degraded=True.
        """
        norm_code = normalize_code(code)
        atype = detect_asset_type(norm_code)
        curve = self._get_volume_curve(atype)
        fallback_scale, is_preview = estimate_intraday_volume_scale(
            quote_time,
            asset_type=atype,
            custom_curve=curve,
        )
        target_sec = _parse_time_to_seconds(quote_time)
        if target_sec is None or target_sec < _OPEN_SEC or target_sec >= _CLOSE_SEC:
            return {
                "code": norm_code,
                "quote_time": quote_time,
                "cum_frac": 1.0,
                "scale_factor": 1.0,
                "samples": 0,
                "min_samples": int(min_samples),
                "source": "full_day",
                "degraded": False,
                "is_intraday_preview": False,
            }

        fallback_frac = round(_interpolate_curve_fraction(target_sec, curve), 4)
        try:
            snaps = self.db.list_intraday_snapshots(code=norm_code, limit=max(60, int(lookback_days) * 4))
        except Exception:
            snaps = []

        # Deduplicate to one snapshot closest to target_sec per historical trade_date
        best_by_date: dict[str, tuple[int, IntradaySnapshot]] = {}
        for s in snaps:
            if as_of_date and str(s.trade_date) >= str(as_of_date)[:10]:
                continue
            s_sec = _parse_time_to_seconds(s.quote_time)
            if s_sec is None or s.volume <= 0.0:
                continue
            diff = abs(s_sec - target_sec)
            if diff > int(window_sec):
                continue
            prev = best_by_date.get(s.trade_date)
            if prev is None or diff < prev[0]:
                best_by_date[s.trade_date] = (diff, s)

        recent_dates = sorted(best_by_date.keys())[-max(1, int(lookback_days)):]
        ratios: list[float] = []
        if recent_dates:
            bars_df = self.db.get_bars_df(norm_code, start_date=recent_dates[0], end_date=recent_dates[-1])
            if not bars_df.empty:
                full_vol_map = {
                    str(r["trade_date"]): float(r["volume"])
                    for r in bars_df.to_dict(orient="records")
                    if float(r.get("volume") or 0.0) > 0.0
                }
                for dt in recent_dates:
                    full_v = full_vol_map.get(dt, 0.0)
                    snap_v = float(best_by_date[dt][1].volume)
                    if full_v > 0.0 and snap_v > 0.0:
                        ratios.append(max(0.05, min(0.99, snap_v / full_v)))

        if len(ratios) >= max(1, int(min_samples)):
            med_frac = round(float(statistics.median(ratios)), 4)
            cal_scale = round(min(_MAX_VOLUME_SCALE, max(1.0, 1.0 / med_frac)), 4)
            return {
                "code": norm_code,
                "quote_time": quote_time,
                "cum_frac": med_frac,
                "scale_factor": cal_scale,
                "samples": len(ratios),
                "min_samples": int(min_samples),
                "source": "symbol_20d",
                "degraded": False,
                "is_intraday_preview": is_preview,
            }

        return {
            "code": norm_code,
            "quote_time": quote_time,
            "cum_frac": fallback_frac,
            "scale_factor": fallback_scale,
            "samples": len(ratios),
            "min_samples": int(min_samples),
            "source": "asset_u_curve_fallback",
            "degraded": True,
            "is_intraday_preview": is_preview,
        }

    def record_intraday_snapshots(
        self,
        quotes: dict[str, RealtimeQuote],
        scale_map: dict[str, float] | None = None,
    ) -> int:
        if not quotes:
            return 0
        scales = scale_map or {}
        snaps: list[IntradaySnapshot] = []
        for code, q in quotes.items():
            if q.price <= 0:
                continue
            atype = detect_asset_type(q.code)
            curve = self._get_volume_curve(atype)
            default_scale = estimate_intraday_volume_scale(
                q.quote_time,
                asset_type=atype,
                custom_curve=curve,
            )[0]
            scale = float(scales.get(code, default_scale))
            snaps.append(
                IntradaySnapshot(
                    code=q.code,
                    trade_date=q.trade_date,
                    quote_time=q.quote_time,
                    price=q.price,
                    open=q.open,
                    high=q.high,
                    low=q.low,
                    prev_close=q.prev_close,
                    volume=q.volume,
                    amount=q.amount,
                    volume_scale=scale,
                    iopv=q.iopv,
                    premium_rate=q.premium_rate,
                    source=q.source,
                )
            )
        written = self.db.upsert_intraday_snapshots(snaps)
        # Dual-write non-null ETF IOPV premium_rate to permanent daily_etf_premium archive
        # (enforce quote_time >= "14:25:00" when an entry already exists for the day)
        prem_candidates = [s for s in snaps if s.premium_rate is not None]
        if prem_candidates and hasattr(self.db, "upsert_daily_etf_premium"):
            try:
                existing_keys: set[tuple[str, str]] = set()
                if hasattr(self.db, "list_daily_etf_premium"):
                    dates = [s.trade_date for s in prem_candidates]
                    codes = list({s.code for s in prem_candidates})
                    for r in self.db.list_daily_etf_premium(
                        codes=codes, start_date=min(dates), end_date=max(dates)
                    ):
                        existing_keys.add((str(r["code"]), str(r["trade_date"])))
                prem_rows = [
                    {
                        "code": s.code,
                        "trade_date": s.trade_date,
                        "close_price": s.price,
                        "iopv": s.iopv,
                        "premium_rate": s.premium_rate,
                        "quote_time": s.quote_time,
                        "source": s.source or "intraday_rollup",
                    }
                    for s in prem_candidates
                    if str(s.quote_time or "") >= "14:25:00"
                    or (s.code, s.trade_date) not in existing_keys
                ]
                if prem_rows:
                    self.db.upsert_daily_etf_premium(prem_rows)
            except Exception as exc:
                logger.debug("daily_etf_premium dual-write skipped: %s", exc)
        return written

    @staticmethod
    def _is_finalized_bars_window(end_date: str | None, *, today_cst: str | None = None) -> bool:
        """Only strictly historical windows (`end_date < today_cst`) are eligible for finalized LRU cache."""
        if not end_date:
            return False
        ref_today = today_cst or datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        return str(end_date) < ref_today

    def get_bars(
        self,
        code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        *,
        count: int | None = None,
        as_of_date: str | None = None,
        skip_paused: bool = False,
        fill_paused: FillPausedMode = "raw",
        fq_ref_date: str | None = None,
    ) -> pd.DataFrame:
        norm_start, eff_end, norm_count = validate_window_args(
            start_date=start_date,
            end_date=end_date,
            count=count,
            as_of_date=as_of_date,
        )
        norm_code = normalize_code(code)
        if self._is_finalized_bars_window(eff_end):
            rev = self.db.get_bars_revision()
            cache_key = (rev, norm_code, norm_start, eff_end)
            with self._bars_cache_lock:
                cached = self._bars_finalized_cache.get(cache_key)
                if cached is not None:
                    self._bars_finalized_cache.move_to_end(cache_key)
                    df = cached.copy(deep=True)
                else:
                    df = None
            if df is None:
                df = self.db.get_bars_df(norm_code, start_date=norm_start, end_date=eff_end)
                with self._bars_cache_lock:
                    self._bars_finalized_cache[cache_key] = df.copy(deep=True)
                    self._bars_finalized_cache.move_to_end(cache_key)
                    while len(self._bars_finalized_cache) > self._bars_finalized_cache_maxsize:
                        self._bars_finalized_cache.popitem(last=False)
        else:
            df = self.db.get_bars_df(norm_code, start_date=norm_start, end_date=eff_end)

        if (
            norm_count is not None
            or as_of_date is not None
            or skip_paused
            or fill_paused != "raw"
            or fq_ref_date is not None
        ):
            return apply_bar_query_semantics(
                df,
                start_date=norm_start,
                end_date=eff_end,
                count=norm_count,
                as_of_date=as_of_date,
                skip_paused=skip_paused,
                fill_paused=fill_paused,
                fq_ref_date=fq_ref_date,
            )
        return df

    @staticmethod
    def summarize_quote_fetch_span(quotes: dict[str, RealtimeQuote]) -> dict[str, object]:
        """Compute local batch fetch span (first vs last batch fetch_ts) while preserving quote_time."""
        if not quotes:
            return {
                "count": 0,
                "first_fetch_ts": "",
                "last_fetch_ts": "",
                "fetch_span_sec": 0.0,
                "min_quote_time": "",
                "max_quote_time": "",
            }
        fetch_dts: list[tuple[datetime, str]] = []
        quote_times: list[str] = []
        for q in quotes.values():
            qt = str(getattr(q, "quote_time", "") or "").strip()
            if qt:
                quote_times.append(qt)
            fts = str(getattr(q, "fetch_ts", "") or "").strip()
            if fts:
                try:
                    fetch_dts.append((datetime.fromisoformat(fts), fts))
                except ValueError:
                    pass
        first_ts = ""
        last_ts = ""
        span_sec = 0.0
        if fetch_dts:
            fetch_dts.sort(key=lambda pair: pair[0])
            first_ts = fetch_dts[0][1]
            last_ts = fetch_dts[-1][1]
            span_sec = round(max(0.0, (fetch_dts[-1][0] - fetch_dts[0][0]).total_seconds()), 3)
        return {
            "count": len(quotes),
            "first_fetch_ts": first_ts,
            "last_fetch_ts": last_ts,
            "fetch_span_sec": span_sec,
            "min_quote_time": min(quote_times) if quote_times else "",
            "max_quote_time": max(quote_times) if quote_times else "",
        }

    def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
        quotes = self.provider.fetch_realtime_quotes(items)
        meta = self.summarize_quote_fetch_span(quotes)
        self.last_quote_fetch_meta = meta
        if float(meta.get("fetch_span_sec") or 0.0) > 30.0:
            logger.warning(
                "Realtime quote batch span %.2fs (%s -> %s, count=%d, quote_time=%s..%s)",
                float(meta["fetch_span_sec"]),
                meta["first_fetch_ts"],
                meta["last_fetch_ts"],
                int(meta["count"]),
                meta["min_quote_time"],
                meta["max_quote_time"],
            )
        return quotes

    def stitch_realtime_bar(
        self,
        cached_df: pd.DataFrame,
        quote: RealtimeQuote,
    ) -> tuple[pd.DataFrame, float, bool]:
        """Stitch a live quote onto historical daily bars cleanly.

        - Keys strictly on `quote.trade_date`.
        - If `quote.trade_date` already exists and `quote.quote_time >= "15:00:00"`,
          keeps the finalized bar untouched and returns `(df, 1.0, False)`.
        - If `quote.trade_date` already exists intraday (`< "15:00:00"`), replaces that row cleanly.
        - Applies U-shaped volume scaling and ex-dividend `adj_factor` continuity stitching.
        """
        df = cached_df.copy() if cached_df is not None else pd.DataFrame(columns=_BAR_COLUMNS)
        cal_info = self.calibrate_symbol_intraday_volume_ratio(
            quote.code,
            quote.quote_time,
            as_of_date=quote.trade_date,
            lookback_days=20,
            min_samples=10,
        )
        scale_factor = float(cal_info["scale_factor"])
        is_intraday_preview = bool(cal_info["is_intraday_preview"])

        if not df.empty:
            df = df.sort_values("trade_date", ascending=True).reset_index(drop=True)
            existing_mask = df["trade_date"].astype(str) == quote.trade_date
            if existing_mask.any():
                if quote.quote_time >= "15:00:00":
                    return df, 1.0, False
                prior_df = df.loc[df["trade_date"].astype(str) < quote.trade_date]
                base_df = df.loc[~existing_mask].copy()
            else:
                max_cached_date = str(df.iloc[-1]["trade_date"])
                if quote.trade_date < max_cached_date:
                    # Stale quote older than cached history: never corrupt newer bars.
                    return df, 1.0, False
                prior_df = df
                base_df = df.copy()
        else:
            prior_df = df
            base_df = pd.DataFrame(columns=_BAR_COLUMNS)

        # Compute continuous adj_factor from the last finalized bar strictly prior to quote.trade_date
        adj_factor = 1.0
        if not prior_df.empty:
            last_row = prior_df.iloc[-1]
            last_raw_close = float(last_row["raw_close"])
            last_adj_close = float(last_row["adj_close"])
            last_adj_factor = float(last_row["adj_factor"])
            if not (math.isfinite(last_adj_factor) and last_adj_factor > 0):
                last_adj_factor = (
                    last_adj_close / last_raw_close
                    if last_raw_close > 0 and last_adj_close > 0
                    else 1.0
                )

            if (
                last_raw_close > 0
                and quote.prev_close > 0
                and abs(quote.prev_close - last_raw_close) / last_raw_close > self.EX_DIV_GAP_THRESHOLD
            ):
                candidate = last_adj_close / quote.prev_close
                adj_factor = candidate if math.isfinite(candidate) and candidate > 0 else last_adj_factor
            else:
                adj_factor = last_adj_factor
        elif not df.empty:
            existing_af = float(df.iloc[-1]["adj_factor"])
            if math.isfinite(existing_af) and existing_af > 0:
                adj_factor = existing_af

        raw_close = quote.price if quote.price > 0 else quote.prev_close
        raw_open = quote.open if quote.open > 0 else raw_close
        raw_high = max(quote.high, raw_open, raw_close) if quote.high > 0 else max(raw_open, raw_close)
        raw_low = min(quote.low, raw_open, raw_close) if quote.low > 0 else min(raw_open, raw_close)

        new_row = {
            "code": quote.code,
            "trade_date": quote.trade_date,
            "raw_open": float(raw_open),
            "raw_high": float(raw_high),
            "raw_low": float(raw_low),
            "raw_close": float(raw_close),
            "adj_open": float(raw_open * adj_factor),
            "adj_high": float(raw_high * adj_factor),
            "adj_low": float(raw_low * adj_factor),
            "adj_close": float(raw_close * adj_factor),
            "adj_factor": float(adj_factor),
            "volume": float(quote.volume * scale_factor),
            "amount": float(quote.amount * scale_factor),
            "turnover_rate": None,
            "is_suspended": bool(quote.is_suspended),
        }

        new_row_df = pd.DataFrame([new_row])
        if base_df.empty:
            stitched = new_row_df
        else:
            for col in _BAR_COLUMNS:
                if col not in base_df.columns:
                    base_df[col] = None
            stitched = pd.concat([base_df[_BAR_COLUMNS], new_row_df[_BAR_COLUMNS]], ignore_index=True)

        stitched = stitched.sort_values("trade_date", ascending=True).reset_index(drop=True)
        stitched["is_suspended"] = stitched["is_suspended"].astype(bool)
        return stitched, scale_factor, is_intraday_preview


__all__ = [
    "MarketDataService",
    "_CLOSE_SEC",
    "_ETF_VOLUME_CURVE_POINTS",
    "_MAX_VOLUME_SCALE",
    "_OPEN_SEC",
    "_PRECLOSE_SEC",
    "_STOCK_VOLUME_CURVE_POINTS",
    "_VOLUME_CURVE_POINTS",
    "_has_adjustment_drift",
    "_has_pathological_adj_drop",
    "_interpolate_curve_fraction",
    "_is_consistent_cross_source_rescale",
    "_parse_time_to_seconds",
    "default_volume_curve",
    "estimate_intraday_volume_scale",
]
