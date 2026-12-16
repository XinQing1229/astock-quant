"""自选池、股票池同步、行情数据同步与新鲜度门禁服务。"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.core.time_utils import now_cn, today_cn, today_cn_str
from astock_quant.data.quality import check_latest_adj_factor_integrity
from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    default_use_market_regime,
    detect_asset_type,
    normalize_code,
)
from astock_quant.data.universe import (
    backfill_universe_snapshots_to_db as _backfill_universe_snapshots,
    decouple_etf_pool as _decouple_etf_pool,
    enrich_watchlist_metadata as _enrich_universe_meta,
    fetch_float_mv_map as _fetch_float_mv_map,
    refresh_fundamental_risk_to_db as _refresh_fundamental_risk,
    sync_universe_to_db as _sync_universe_to_db,
)
from astock_quant.models import (
    AssetType,
    CashFlowRecord,
    HistoryFreshnessResult,
    InstrumentMeta,
    Position,
    TradeRecord,
    UniverseSyncResult,
    WatchlistItem,
)
from astock_quant.strategy.indicators import compute_indicators

logger = logging.getLogger(__name__)


class MarketDataServiceMixin:
    """Watchlist, universe sync, market data sync, and freshness/readiness gates."""

    def list_watchlist(self, enabled_only: bool = True) -> list[WatchlistItem]:
        if self._tracked_items is not None:
            return [
                it for it in self._tracked_items if (it.enabled or not enabled_only)
            ]
        return self.db.list_watchlist(enabled_only=enabled_only)

    def get_watchlist_item(self, code: str) -> WatchlistItem | None:
        return self.db.get_watchlist_item(code)

    def list_accounts(self) -> list[dict[str, Any]]:
        return self.db.list_accounts()

    def list_positions(self, account: str) -> list[Position]:
        return self.db.list_positions(account)

    def list_cash_flows(self, account: str, limit: int = 200) -> list[CashFlowRecord]:
        return self.db.list_cash_flows(account, limit=limit)

    def list_nav(self, account: str) -> pd.DataFrame:
        return self.db.list_nav(account)

    def list_trades(self, account: str, limit: int = 200) -> list[TradeRecord]:
        return self.db.list_trades(account, limit=limit)

    def get_account_fees(self, account: str) -> FeeConfig:
        return self.ledger.get_account_fees(account)

    def list_instruments(self) -> list[InstrumentMeta]:
        return self.db.list_instruments()

    def get_instrument(self, code: str) -> InstrumentMeta | None:
        return self.db.get_instrument(code)

    def get_tail_bars_batch_df(
        self,
        codes: list[str],
        limit: int = 160,
        columns: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, pd.DataFrame]:
        return self.db.get_tail_bars_batch_df(codes, limit=limit, columns=columns)

    def add_watchlist_symbol(
        self,
        code: str,
        name: str = "",
        use_market_regime: bool | None = None,
        limit_pct: float | None = None,
        notes: str = "",
        lookup_name: bool = True,
        benchmark_code: str = "",
    ) -> WatchlistItem:
        norm = normalize_code(code)
        atype = detect_asset_type(norm)
        resolved_name = name.strip()
        if not resolved_name and lookup_name:
            try:
                fetched = self.market_data.provider.lookup_symbol_name(norm)
                if fetched:
                    resolved_name = fetched
            except Exception as exc:
                logger.warning("Symbol name lookup failed for %s: %s", norm, exc)
        if not resolved_name:
            resolved_name = norm
        norm_bm = (
            normalize_code(benchmark_code.strip(), is_index=True)
            if benchmark_code and benchmark_code.strip()
            else ""
        )
        item = WatchlistItem(
            code=norm,
            name=resolved_name,
            asset_type=atype,
            limit_pct=limit_pct if limit_pct is not None else default_limit_pct(norm, atype, resolved_name),
            use_market_regime=(
                use_market_regime
                if use_market_regime is not None
                else default_use_market_regime(norm, atype)
            ),
            enabled=True,
            notes=notes,
            benchmark_code=norm_bm,
        )
        with self.db.transaction():
            self.db.upsert_watchlist(item)
            self.db.upsert_instrument(
                build_instrument_meta(
                    code=norm,
                    name=resolved_name,
                    asset_type=atype,
                    limit_pct=item.limit_pct,
                    benchmark_code=norm_bm,
                ),
                overwrite_manual_fields=False,
            )
        return item

    def remove_watchlist_symbol(self, code: str) -> bool:
        return self.db.remove_watchlist(normalize_code(code))

    def update_watchlist_industry(self, code: str, industry: str) -> InstrumentMeta:
        norm = normalize_code(code)
        clean_industry = str(industry or "").strip()
        existing = self.db.get_instrument(norm)
        if existing is not None:
            updated = existing.model_copy(update={"industry": clean_industry})
        else:
            wl = self.db.get_watchlist_item(norm)
            atype = wl.asset_type if wl else detect_asset_type(norm)
            name = wl.name if wl else norm
            limit_pct = wl.limit_pct if wl else default_limit_pct(norm, atype, name)
            bm = wl.benchmark_code if wl else ""
            updated = build_instrument_meta(
                code=norm,
                name=name,
                asset_type=atype,
                limit_pct=limit_pct,
                benchmark_code=bm,
                industry=clean_industry,
            )
        self.db.upsert_instrument(updated, overwrite_manual_fields=True)
        return self.db.get_instrument(norm) or updated

    def sync_universe(
        self,
        presets: list[str] | None = None,
        include_etfs: bool = True,
        defensive_etfs_only: bool | None = None,
        exclude_beijing_exchange: bool | None = None,
        save_snapshot: bool = True,
        deactivate_removed: bool = True,
        enrich_metadata: bool = True,
        fetch_float_mv: bool = False,
        *,
        constituent_fetcher: Any = None,
        metadata_fetcher: Any = None,
        float_mv_fetcher: Any = None,
    ) -> UniverseSyncResult:
        """Batch-import index constituents and curated/defensive ETFs into watchlist + instruments + snapshots."""
        eff_def_only = (
            bool(self.config.universe.defensive_etfs_only)
            if defensive_etfs_only is None
            else bool(defensive_etfs_only)
        )
        eff_excl_bj = (
            bool(self.config.universe.exclude_beijing_exchange)
            if exclude_beijing_exchange is None
            else bool(exclude_beijing_exchange)
        )
        eff_mv_fetcher = float_mv_fetcher or (_fetch_float_mv_map if fetch_float_mv else None)
        return _sync_universe_to_db(
            self.db,
            presets=presets,
            include_etfs=include_etfs,
            defensive_etfs_only=eff_def_only,
            exclude_beijing_exchange=eff_excl_bj,
            save_snapshot=save_snapshot,
            deactivate_removed=deactivate_removed,
            enrich_metadata=enrich_metadata,
            style_benchmarks=self.config.market.style_benchmarks,
            constituent_fetcher=constituent_fetcher,
            metadata_fetcher=metadata_fetcher,
            float_mv_fetcher=eff_mv_fetcher,
        )

    def decouple_etf_pool(self, keep_defensive_only: bool = True) -> dict[str, int]:
        """Decouple A-share equity ETFs from cross-sectional stock pool and keep 4 core defensive ETFs."""
        return _decouple_etf_pool(self.db, keep_defensive_only=keep_defensive_only)

    def enrich_watchlist_metadata(
        self,
        codes: list[str] | None = None,
        *,
        prefer_sw_industry: bool = True,
        metadata_fetcher: Any = None,
        sw_industry_fetcher: Any = None,
    ) -> dict[str, int]:
        """Refresh SW Level-1 industry, listing dates, ST flags, and board limits on watchlist items."""
        return _enrich_universe_meta(
            self.db,
            codes=codes,
            prefer_sw_industry=prefer_sw_industry,
            style_benchmarks=self.config.market.style_benchmarks,
            metadata_fetcher=metadata_fetcher,
            sw_industry_fetcher=sw_industry_fetcher,
        )

    def refresh_fundamental_risk(
        self,
        codes: list[str] | None = None,
        *,
        as_of_date: str | None = None,
        risk_fetcher: Any = None,
        update_latest_snapshot: bool = True,
    ) -> dict[str, Any]:
        """Run quarterly fundamental risk screening and persist flags to instruments & latest snapshot."""
        return _refresh_fundamental_risk(
            self.db,
            codes=codes,
            as_of_date=as_of_date,
            risk_fetcher=risk_fetcher,
            update_latest_snapshot=update_latest_snapshot,
        )

    def sync_event_risks(
        self,
        codes: list[str] | None = None,
        *,
        as_of_date: str | None = None,
        unlock_lookahead_calendar_days: int = 35,
        ak_module: Any = None,
    ) -> dict[str, Any]:
        """Sync upcoming restricted share unlocks and recent earnings forecasts from Eastmoney."""
        from astock_quant.data.event_risk import sync_event_risks_to_db

        target_codes = codes
        if target_codes is None:
            tracked = self._collect_tracked_items()
            target_codes = [it.code for it in tracked if it.asset_type == AssetType.STOCK]
        return sync_event_risks_to_db(
            self.db,
            as_of_date=as_of_date,
            unlock_lookahead_calendar_days=unlock_lookahead_calendar_days,
            codes=target_codes or None,
            ak_module=ak_module,
        )

    def backfill_universe_snapshots(
        self,
        start_date: str = "2015-01-01",
        end_date: str | None = None,
        presets: list[str] | None = None,
        universe_name: str | None = None,
        include_fundamental_risk: bool = False,
        *,
        historical_constituent_fetcher: Any = None,
        risk_fetcher: Any = None,
    ) -> dict[str, Any]:
        """Backfill historical quarterly PIT universe snapshots for survivorship-free backtesting."""
        return _backfill_universe_snapshots(
            self.db,
            start_date=start_date,
            end_date=end_date,
            presets=presets,
            universe_name=universe_name,
            exclude_beijing_exchange=bool(self.config.universe.exclude_beijing_exchange),
            include_fundamental_risk=include_fundamental_risk,
            historical_constituent_fetcher=historical_constituent_fetcher,
            risk_fetcher=risk_fetcher,
        )

    def sync_etf_corporate_actions(
        self,
        codes: list[str] | None = None,
    ) -> dict[str, Any]:
        """Sync official dividend & split corporate actions for defensive/watchlist ETFs (P1-2)."""
        from astock_quant.data.corporate_actions import sync_etf_corporate_actions_to_db

        target_codes = codes
        if target_codes is None:
            tracked = self._collect_tracked_items()
            target_codes = [it.code for it in tracked if it.asset_type == AssetType.ETF]
        return sync_etf_corporate_actions_to_db(
            self.db,
            codes=target_codes or None,
        )

    def backfill_csi800_liq1000_pit_proxy(
        self,
        start_date: str = "2015-01-01",
        end_date: str | None = None,
        *,
        base_universe: str = "csi800",
        target_universe: str = "csi800_liq1000",
        liq_top_n: int = 1000,
        adv_window: int = 20,
    ) -> dict[str, Any]:
        """Backfill causal historical PIT proxy snapshots for csi800_liq1000 from local bars (P1-3)."""
        from astock_quant.data.universe import backfill_csi800_liq1000_pit_proxy as _backfill_pit_proxy

        return _backfill_pit_proxy(
            self.db,
            start_date=start_date,
            end_date=end_date,
            base_universe=base_universe,
            target_universe=target_universe,
            liq_top_n=liq_top_n,
            adv_window=adv_window,
        )

    def _collect_tracked_items(self, account: str | None = None) -> list[WatchlistItem]:
        if self._tracked_items is not None:
            items = [it for it in self._tracked_items if it.enabled]
        else:
            items = list(self.db.list_watchlist(enabled_only=True))
        seen = {i.code for i in items}
        accounts = [account] if account else [a["account"] for a in self.db.list_accounts()]
        for acct in accounts:
            for pos in self.db.list_positions(acct):
                if pos.code not in seen:
                    items.append(
                        WatchlistItem(
                            code=pos.code,
                            name=pos.name,
                            asset_type=pos.asset_type,
                            limit_pct=default_limit_pct(pos.code, pos.asset_type, pos.name),
                            use_market_regime=default_use_market_regime(pos.code, pos.asset_type),
                            enabled=True,
                            protected_holding=True,
                            notes="脱池持仓保护态（仅风控监控与退出，禁止开仓/加仓）",
                        )
                    )
                    seen.add(pos.code)
        return items

    def sync_market_data(
        self,
        force_full: bool = False,
        preferred_source: str | None = None,
        sync_calendar_online: bool = True,
    ) -> tuple[dict[str, int], dict[str, str]]:
        items = self._collect_tracked_items()
        counts = self.market_data.sync_all(
            items,
            include_benchmark=True,
            force_full=force_full,
            preferred_source=preferred_source,
            sync_calendar_online=sync_calendar_online,
        )
        if sum(counts.values()) >= 500:
            try:
                self.db.analyze(analysis_limit=400)
            except Exception as exc:
                logger.warning("Post-sync ANALYZE skipped: %s", exc)
        return counts, dict(self.market_data.last_sync_errors)

    def sync_etf_orthogonal_daily(
        self,
        *,
        trade_date: str | None = None,
        codes: list[str] | None = None,
        ak_module: Any | None = None,
    ) -> dict[str, object]:
        """Incremental post-close sync of daily ETF shares & option QVIX (skips offline stock-only DBs)."""
        from astock_quant.data.etf_orthogonal import sync_etf_orthogonal_data
        from etf_quant.config import load_etf_config
        from etf_quant.data import collect_all_pool_codes

        if codes:
            candidate_codes = list(dict.fromkeys(codes))
        else:
            try:
                candidate_codes = collect_all_pool_codes(load_etf_config())
            except Exception as exc:
                logger.debug("ETF orthogonal daily sync skipped (config load): %s", exc)
                return {"skipped": True, "shares_written": 0, "iv_written": 0, "errors": []}

        if not candidate_codes:
            return {"skipped": True, "shares_written": 0, "iv_written": 0, "errors": []}

        # Guard: only run when at least one configured ETF actually exists in local daily_bars
        with self.db._read_conn() as conn:
            ph = ",".join("?" for _ in candidate_codes)
            present_rows = conn.execute(
                f"SELECT DISTINCT code FROM daily_bars WHERE code IN ({ph})",
                candidate_codes,
            ).fetchall()
        present_codes = [str(r["code"]) for r in present_rows]
        if not present_codes:
            return {"skipped": True, "shares_written": 0, "iv_written": 0, "errors": []}

        summary = sync_etf_orthogonal_data(
            self.db,
            present_codes,
            sync_nav_premium=False,
            sync_shares=True,
            sync_qvix=True,
            latest_trade_date=trade_date,
            ak_module=ak_module,
        )
        return {
            "skipped": False,
            "codes_count": len(present_codes),
            "shares_written": summary.shares_written,
            "iv_written": summary.iv_written,
            "errors": list(summary.errors),
        }

    def resolve_expected_close_date(
        self,
        reference_dt: datetime | None = None,
        reference_date: str | None = None,
    ) -> str | None:
        """Resolve the latest expected finalized daily close date (D0-3: independent weekday fallback)."""
        now_dt = reference_dt or now_cn()
        ref_dt_str = (reference_date or now_dt.strftime("%Y-%m-%d"))[:10]
        latest_cal = self.db.get_latest_trading_date()
        if latest_cal is not None and latest_cal >= ref_dt_str:
            is_open = self.db.is_trading_day(ref_dt_str)
            if is_open:
                if reference_date is not None or (now_dt.hour, now_dt.minute) >= (15, 5):
                    return ref_dt_str
            return self.db.get_prev_trading_date(ref_dt_str)
        # D0-3: When trading_calendar is stale (< ref_dt_str), compute expected close independently
        try:
            ref_d = date.fromisoformat(ref_dt_str)
        except ValueError:
            return None
        if ref_d.weekday() < 5 and (reference_date is not None or (now_dt.hour, now_dt.minute) >= (15, 5)):
            return ref_d.isoformat()
        cur = ref_d - timedelta(days=1)
        while cur.weekday() >= 5:
            cur -= timedelta(days=1)
        return cur.isoformat()

    def validate_decision_data_readiness(
        self,
        *,
        items: list[WatchlistItem],
        bars_by_code: dict[str, pd.DataFrame],
        bench_dfs: dict[str, pd.DataFrame],
        primary_bench: str,
        as_of_date: str,
        mode: str = "review",
        prev_trade_date: str | None = None,
        max_dirty_adj_ratio: float = 0.01,
        min_pool_coverage: float = 0.98,
    ) -> list[str]:
        """D0-1 / D0-3 / R0-1 hard pre-decision gate for both review and preclose."""
        errors: list[str] = []
        adj_ok, dirty_ratio, dirty_codes = check_latest_adj_factor_integrity(
            bars_by_code,
            as_of_date,
            max_dirty_ratio=max_dirty_adj_ratio,
        )
        if not adj_ok:
            sample = ", ".join(dirty_codes[:5])
            errors.append(
                f"复权源未就绪：{as_of_date} 有 {len(dirty_codes)} 只 ({dirty_ratio:.1%}) "
                f"标的复权因子异常归 1（如 {sample}）"
            )
        if mode == "preclose" and prev_trade_date and prev_trade_date != as_of_date:
            prev_ok, prev_ratio, prev_dirty = check_latest_adj_factor_integrity(
                bars_by_code,
                prev_trade_date,
                max_dirty_ratio=max_dirty_adj_ratio,
            )
            if not prev_ok:
                sample = ", ".join(prev_dirty[:5])
                errors.append(
                    f"复权源未就绪（上一交易日 {prev_trade_date}）：有 {len(prev_dirty)} 只 "
                    f"({prev_ratio:.1%}) 标的复权因子异常归 1（如 {sample}）"
                )

        if items:
            bdf = bench_dfs.get(primary_bench)
            bench_latest = str(bdf.iloc[-1]["trade_date"])[:10] if (bdf is not None and not bdf.empty) else ""
            if mode == "preclose" and prev_trade_date:
                if not bench_latest or bench_latest < prev_trade_date:
                    errors.append(
                        f"基准 {primary_bench} 落后于上一交易日 {prev_trade_date}（当前最新 {bench_latest or '无'}）"
                    )
            elif bench_latest != as_of_date:
                errors.append(f"基准 {primary_bench} 缺少 {as_of_date} 日线（当前最新 {bench_latest or '无'}）")

        tradable_total = 0
        tradable_fresh = 0
        for it in items:
            df = bars_by_code.get(it.code)
            if df is None or df.empty:
                tradable_total += 1
                continue
            last_row = df.iloc[-1]
            if bool(last_row.get("is_suspended", False)):
                continue
            tradable_total += 1
            last_dt = str(last_row["trade_date"])[:10]
            if last_dt == as_of_date or (mode == "preclose" and prev_trade_date and last_dt >= prev_trade_date):
                tradable_fresh += 1
        if tradable_total >= 20:
            cov = tradable_fresh / float(tradable_total)
            if cov < min_pool_coverage:
                errors.append(
                    f"非停牌可交易池 {as_of_date} 覆盖率不足：{tradable_fresh}/{tradable_total} "
                    f"({cov:.1%} < {min_pool_coverage:.0%})"
                )
        return errors

    def check_and_repair_history_freshness(
        self,
        target_date: str,
        items: list[WatchlistItem],
        bench_codes: list[str],
        auto_sync: bool = True,
    ) -> HistoryFreshnessResult:
        """Verify local daily bars cover `prev_trade_date` before preclose stitching; auto-sync gaps."""
        eff_target = str(target_date or today_cn_str())[:10]
        cal_warnings: list[str] = []

        latest_cal = self.db.get_latest_trading_date()
        prev_trade_date = self.db.get_prev_trading_date(eff_target)
        try:
            target_year = int(eff_target[:4])
        except ValueError:
            target_year = today_cn().year

        if (
            prev_trade_date is None
            or latest_cal is None
            or latest_cal < f"{target_year}-12-20"
            or latest_cal < eff_target
        ):
            _, cal_warns = self.market_data.ensure_trading_calendar(
                target_year=target_year,
                reference_date=eff_target,
            )
            cal_warnings.extend(cal_warns)
            prev_trade_date = self.db.get_prev_trading_date(eff_target)

        if prev_trade_date is None:
            if not cal_warnings:
                cal_warnings.append(f"交易日历缺少 {eff_target} 之前交易日记录，无法校验历史日线新鲜度")
            return HistoryFreshnessResult(
                target_date=eff_target,
                prev_trade_date=None,
                calendar_warnings=cal_warnings,
            )

        all_codes = list(dict.fromkeys([*bench_codes, *(it.code for it in items)]))
        latest_map = self.db.get_latest_bar_dates(all_codes)
        stale_before: dict[str, str] = {}
        for code in all_codes:
            cur_dt = latest_map.get(code, "")
            if not cur_dt or cur_dt < prev_trade_date:
                stale_before[code] = cur_dt or "无本地数据"

        if not stale_before:
            return HistoryFreshnessResult(
                target_date=eff_target,
                prev_trade_date=prev_trade_date,
                calendar_warnings=cal_warnings,
            )

        sync_errors: dict[str, str] = {}
        if auto_sync:
            bench_set = set(bench_codes)
            stale_items = [it for it in items if it.code in stale_before]
            stale_bms = [bc for bc in bench_codes if bc in stale_before]
            if stale_items:
                self.market_data.sync_all(
                    stale_items,
                    include_benchmark=bool(stale_bms),
                    sync_calendar_online=False,
                )
                sync_errors.update(self.market_data.last_sync_errors)
            for bc in stale_bms:
                if not stale_items or bc not in sync_errors:
                    try:
                        # sync_all above only syncs configured benchmark_code + style_benchmarks;
                        # ensure custom per-item benchmark gaps are also synced.
                        if not stale_items or bc not in {
                            normalize_code(self.config.market.benchmark_code, is_index=True),
                            *(
                                normalize_code(v, is_index=True)
                                for v in (self.config.market.style_benchmarks or {}).values()
                                if v
                            ),
                        }:
                            self.market_data.sync_symbol(
                                code=bc,
                                asset_type=AssetType.INDEX,
                                end_date=prev_trade_date,
                            )
                    except Exception as exc:
                        sync_errors[bc] = str(exc)

        after_map = self.db.get_latest_bar_dates(list(stale_before.keys()))
        repaired_codes: list[str] = []
        remaining_stale: dict[str, str] = {}
        for code in stale_before:
            after_dt = after_map.get(code, "")
            if after_dt and after_dt >= prev_trade_date:
                repaired_codes.append(code)
            else:
                remaining_stale[code] = after_dt or "无本地数据"

        return HistoryFreshnessResult(
            target_date=eff_target,
            prev_trade_date=prev_trade_date,
            stale_before=stale_before,
            repaired_codes=repaired_codes,
            remaining_stale=remaining_stale,
            calendar_warnings=cal_warnings,
            sync_errors=sync_errors,
        )

    def get_symbol_bars(
        self,
        code: str,
        start_date: str | None = None,
        end_date: str | None = None,
        include_indicators: bool = True,
    ) -> pd.DataFrame:
        df = self.market_data.get_bars(code, start_date=start_date, end_date=end_date)
        if include_indicators and not df.empty:
            return compute_indicators(df)
        return df
