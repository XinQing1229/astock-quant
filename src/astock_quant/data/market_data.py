from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Callable

import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.data.adj_guards import (
    _has_adjustment_drift,
    _has_pathological_adj_drop,
    _is_consistent_cross_source_rescale,
)
from astock_quant.data.calendar_service import TradingCalendarService
from astock_quant.data.corporate_actions import (
    apply_multiplicative_adjustment,
    infer_corporate_actions_from_bars,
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
from astock_quant.data.market_data_intraday import _BAR_COLUMNS, MarketDataIntradayMixin
from astock_quant.data.market_data_maintenance import MarketDataMaintenanceMixin
from astock_quant.data.providers import CompositeMarketProvider
from astock_quant.data.quality import validate_bars_on_ingest
from astock_quant.data.symbol import build_instrument_meta, detect_asset_type, normalize_code
from astock_quant.models import (
    AssetType,
    DailyBar,
    SyncRunReport,
    SyncState,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB

logger = logging.getLogger(__name__)


class MarketDataService(MarketDataMaintenanceMixin, MarketDataIntradayMixin):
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


__all__ = [
    "MarketDataIntradayMixin",
    "MarketDataMaintenanceMixin",
    "MarketDataService",
    "_BAR_COLUMNS",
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
