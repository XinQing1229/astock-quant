"""Intraday volume calibration, realtime quote stitching, and bar retrieval mixin."""

from __future__ import annotations

import json
import logging
import math
import statistics
from datetime import datetime, timedelta, timezone

import pandas as pd

from astock_quant.core.query_semantics import (
    FillPausedMode,
    apply_bar_query_semantics,
    validate_window_args,
)
from astock_quant.data.intraday_volume import (
    _CLOSE_SEC,
    _MAX_VOLUME_SCALE,
    _OPEN_SEC,
    _interpolate_curve_fraction,
    _parse_time_to_seconds,
    default_volume_curve,
    estimate_intraday_volume_scale,
)
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AssetType,
    IntradaySnapshot,
    RealtimeQuote,
    WatchlistItem,
)

logger = logging.getLogger(__name__)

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


class MarketDataIntradayMixin:
    """Intraday volume curves, snapshot recording, cached bar queries, and realtime stitching."""

    EX_DIV_GAP_THRESHOLD: float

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
