"""Corporate actions backfill, multiplicative rebuild, calendar sync, and cross-source reconciliation mixin."""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd

from astock_quant.data.corporate_actions import (
    compute_multiplicative_adj_bars,
    infer_corporate_actions_from_bars,
)
from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    detect_asset_type,
    normalize_code,
)
from astock_quant.models import (
    AssetType,
    DailyBar,
    SyncState,
)

logger = logging.getLogger(__name__)


class MarketDataMaintenanceMixin:
    """Cross-source reconciliation, corporate-action sync/rebuild, and trading calendar maintenance."""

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
