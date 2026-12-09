from __future__ import annotations

import hashlib
import json
import logging
import math
import time
from bisect import bisect_right
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

from astock_quant.config import AppConfig, FeeConfig, load_config, save_user_config
from astock_quant.data.corporate_actions import (
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.quality import (
    audit_database_quality,
    audit_preclose_readiness,
    check_latest_adj_factor_integrity,
)
from astock_quant.data.symbol import (
    build_instrument_meta,
    compute_style_weights,
    default_limit_pct,
    default_style_benchmark,
    default_use_market_regime,
    detect_asset_type,
    infer_price_tick,
    normalize_code,
)
from astock_quant.data.universe import (
    backfill_universe_snapshots_to_db as _backfill_universe_snapshots,
)
from astock_quant.data.universe import decouple_etf_pool as _decouple_etf_pool
from astock_quant.data.universe import enrich_watchlist_metadata as _enrich_universe_meta
from astock_quant.data.universe import fetch_float_mv_map as _fetch_float_mv_map
from astock_quant.data.universe import refresh_fundamental_risk_to_db as _refresh_fundamental_risk
from astock_quant.data.universe import sync_universe_to_db as _sync_universe_to_db
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestResult,
    CashFlowRecord,
    ConfirmOrderEntry,
    ConfirmTradesResponse,
    CorporateAction,
    DailyPnlBreakdown,
    DailyWorkflowResult,
    DataQualityReport,
    DecisionReport,
    ExecutionGapComparison,
    ExperimentRecord,
    FactorBreakdown,
    FactorLabResult,
    FrontDecisionDTO,
    FrontSymbolDetailDTO,
    HistoryFreshnessResult,
    InstrumentMeta,
    OrderConfirmationRecord,
    OrderPlan,
    OrderSide,
    Position,
    RealtimeQuote,
    ReviewDeltaSummary,
    SignalDeltaItem,
    SignalResult,
    StopLossCooldown,
    TradeRecord,
    TriggerReviewItem,
    UniverseSyncResult,
    WalkForwardResult,
    WatchlistItem,
)
from astock_quant.notify.webhook import format_decision_markdown, send_webhook
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.conditional_orders import build_conditional_orders
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.portfolio.risk_model import (
    build_portfolio_risk_snapshot,
    compute_return_correlation_matrix,
    compute_shrunk_covariance_matrix,
    evaluate_drawdown_guard,
)
from astock_quant.research.experiments import build_experiment_record, format_experiment_tag
from astock_quant.research.factor_lab import run_factor_research
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.strategy.rebalance import resolve_rebalance_day_live
from astock_quant.strategy.regime import compute_market_breadth_series
from astock_quant.strategy.scorer import build_signal_result
from astock_quant.time_utils import now_cn, now_cn_iso, today_cn, today_cn_str

logger = logging.getLogger(__name__)


class QuantService:
    """High-level application facade shared by CLI and Web API."""

    def __init__(
        self,
        config: AppConfig | None = None,
        db_path: Path | str | None = None,
        market_data: MarketDataService | None = None,
        *,
        db: QuantDB | None = None,
        tracked_items: list[WatchlistItem] | None = None,
        release_id: int | None = None,
        release_version_tag: str = "",
        release_content_hash: str = "",
        is_draft: bool = False,
    ) -> None:
        bootstrap_strategies()
        self.config = config or load_config()
        if db is not None:
            self.db = db
        else:
            resolved_db = Path(db_path) if db_path else self.config.resolve_db_path()
            self.db = QuantDB(
                resolved_db,
                busy_timeout_ms=self.config.database.busy_timeout_ms,
                synchronous=self.config.database.synchronous,
            )
        self._tracked_items: list[WatchlistItem] | None = (
            list(tracked_items) if tracked_items is not None else None
        )
        self.release_id: int | None = release_id
        self.release_version_tag: str = str(release_version_tag or "")
        self.release_content_hash: str = str(release_content_hash or "")
        self.is_draft: bool = bool(is_draft)
        self.market_data = market_data or MarketDataService(self.db, self.config)
        # LedgerManager.__init__ already ensures default paper/live accounts exist (R1-6).
        self.ledger = LedgerManager(self.db, self.config)

    @classmethod
    def for_release(
        cls,
        db: QuantDB,
        infra_config: AppConfig,
        release_id: int | None = None,
        *,
        market_data: MarketDataService | None = None,
    ) -> QuantService:
        """Build a stateless release-bound QuantService (Fail-Closed when no active release exists)."""
        from astock_quant.storage.releases import (
            MissingActiveReleaseError,
            ReleaseRepository,
        )

        repo = ReleaseRepository(db)
        if release_id is None:
            release = repo.get_active_release()
        else:
            release = repo.get_release(int(release_id))
            if release is None:
                raise MissingActiveReleaseError(f"Release #{release_id} 不存在。")
        eff_config = repo.build_app_config_from_release(infra_config, release)
        tracked = [WatchlistItem.model_validate(item) for item in release.resolved_universe_json]
        return cls(
            config=eff_config,
            db=db,
            market_data=market_data,
            tracked_items=tracked,
            release_id=release.release_id,
            release_version_tag=release.version_tag,
            release_content_hash=release.content_hash,
            is_draft=False,
        )

    @classmethod
    def for_draft(
        cls,
        db: QuantDB,
        infra_config: AppConfig,
        draft_id: str = "default",
        *,
        market_data: MarketDataService | None = None,
    ) -> QuantService:
        """Build a stateless draft-bound QuantService for studio research/backtest/preview."""
        from astock_quant.storage.releases import ReleaseRepository

        repo = ReleaseRepository(db)
        draft = repo.get_draft(draft_id)
        eff_config = repo.build_app_config_from_draft(infra_config, draft)
        tracked = [WatchlistItem.model_validate(item) for item in draft.resolved_universe_json]
        return cls(
            config=eff_config,
            db=db,
            market_data=market_data,
            tracked_items=tracked,
            release_id=None,
            release_version_tag=f"draft:{draft.draft_id}@r{draft.revision}",
            release_content_hash="",
            is_draft=True,
        )

    def reload_config(self) -> AppConfig:
        self.config = load_config()
        self.market_data.reload_config(self.config)
        self.ledger.config = self.config
        return self.config

    def update_user_settings(self, overrides: dict[str, Any]) -> AppConfig:
        save_user_config(overrides)
        return self.reload_config()

    def init_workspace(self, seed_watchlist: bool = True) -> dict[str, Any]:
        self.ledger.init_default_accounts()
        seeded = 0
        existing = self.db.list_watchlist(enabled_only=False)
        if seed_watchlist and not existing:
            for item in self.config.default_watchlist:
                norm = normalize_code(item.code)
                atype = detect_asset_type(norm)
                wl = WatchlistItem(
                    code=norm,
                    name=item.name or norm,
                    asset_type=atype,
                    limit_pct=default_limit_pct(norm, atype, item.name),
                    use_market_regime=item.use_market_regime,
                    enabled=True,
                )
                self.db.upsert_watchlist(wl)
                self.db.upsert_instrument(
                    build_instrument_meta(
                        code=norm,
                        name=wl.name,
                        asset_type=atype,
                        limit_pct=wl.limit_pct,
                        benchmark_code=wl.benchmark_code,
                    ),
                    overwrite_manual_fields=False,
                )
                seeded += 1
        from astock_quant.storage.migrations import bootstrap_initial_release

        initial_release = bootstrap_initial_release(self.db)
        return {
            "db_path": str(self.db.db_path),
            "accounts": [a["account"] for a in self.db.list_accounts()],
            "watchlist_count": len(self.db.list_watchlist(enabled_only=False)),
            "seeded": seeded,
            "release_version_tag": initial_release.version_tag,
        }

    # ---------- Watchlist ----------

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

    def backfill_universe_snapshots(
        self,
        start_date: str = "2020-01-01",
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

    # ---------- Market Data ----------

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
        return counts, dict(self.market_data.last_sync_errors)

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

    # ---------- Decision Generation (Review / Preclose) ----------

    def resolve_profile_name(self, profile_name: str | None = None) -> str:
        """Resolve an effective risk profile key, falling back to config active_profile."""
        if profile_name and profile_name in self.config.profiles:
            return profile_name
        return self.config.strategy.active_profile

    def compute_decision_fingerprint(
        self,
        account: str,
        profile_name: str | None = None,
        *,
        as_of_date: str | None = None,
    ) -> str:
        """Compute a short deterministic fingerprint over profile, account state, watchlist, and bars."""
        eff_config = self.config.resolve_effective_config()
        resolved_profile = self.resolve_profile_name(profile_name)
        base_profile = eff_config.profiles.get(resolved_profile)
        acct = self.db.get_account(account)
        if acct is None:
            acct_state: dict[str, Any] = {
                "cash": 0.0,
                "initial_capital": 0.0,
                "total_shares": 0.0,
                "fees": {},
            }
        else:
            fees = acct["fees"]
            acct_state = {
                "cash": round(float(acct["cash"]), 4),
                "initial_capital": round(float(acct["initial_capital"]), 4),
                "total_shares": round(float(acct.get("total_shares", 0.0)), 6),
                "fees": fees.model_dump() if hasattr(fees, "model_dump") else dict(fees),
            }

        positions = sorted(
            [
                [
                    p.code,
                    int(p.total_shares),
                    int(p.available_shares),
                    round(float(p.avg_cost), 6),
                    p.entry_date,
                    round(float(p.entry_atr), 6),
                    round(float(p.peak_price), 6),
                    bool(getattr(p, "trailing_activated", False)),
                ]
                for p in self.db.list_positions(account)
            ],
            key=lambda row: row[0],
        )
        tracked_items = self._collect_tracked_items(account=account)
        tracked = sorted(
            [
                [
                    i.code,
                    i.name,
                    i.asset_type.value,
                    round(float(i.limit_pct), 4),
                    bool(i.use_market_regime),
                    i.benchmark_code,
                    bool(getattr(i, "protected_holding", False)),
                ]
                for i in tracked_items
            ],
            key=lambda row: row[0],
        )
        inst_map = self.db.get_instruments_batch([item.code for item in tracked_items])
        instruments = sorted(
            [
                [
                    meta.code,
                    meta.industry,
                    bool(meta.is_st),
                    meta.list_date,
                    meta.delist_date,
                    bool(meta.fundamental_risk),
                    round(float(meta.float_mv), 2),
                    round(float(meta.price_tick), 6),
                ]
                for meta in inst_map.values()
            ],
            key=lambda row: row[0],
        )
        bars_cnt, bars_max_dt = self.db.get_bars_version()
        bars_rev = self.db.get_bars_revision()
        ca_ver = list(self.db.get_corporate_actions_version())
        peak_unit_nav = round(float(self.db.get_nav_peak_unit_nav(account)), 6)
        applied_ca = sorted(list(self.db.list_applied_corporate_actions(account)))
        dd_level = self.db.get_meta(f"dd_guard_level:{account}", "NORMAL") or "NORMAL"
        try:
            dd_halted_days = int(self.db.get_meta(f"dd_guard_halted_days:{account}", "0") or 0)
        except (TypeError, ValueError):
            dd_halted_days = 0
        dd_probation_anchor = self.db.get_meta(f"dd_guard_probation_anchor:{account}", "") or ""
        cooldowns = [
            [cd.code, cd.trigger_date, cd.cooldown_until, cd.reason]
            for cd in self.db.list_stop_loss_cooldowns(account)
        ]
        sum_cash_flows = round(float(self.db.sum_cash_flows(account)), 4)

        payload: dict[str, Any] = {
            "schema_version": 3,
            "release_id": self.release_id,
            "release_content_hash": self.release_content_hash,
            "is_draft": self.is_draft,
            "profile": resolved_profile,
            "profile_config": base_profile.model_dump() if base_profile is not None else {},
            "strategy": eff_config.strategy.model_dump(),
            "market": eff_config.market.model_dump(),
            "universe": eff_config.universe.model_dump(),
            "dd_level": dd_level,
            "dd_halted_days": dd_halted_days,
            "dd_probation_anchor": dd_probation_anchor,
            "peak_unit_nav": peak_unit_nav,
            "cooldowns": cooldowns,
            "sum_cash_flows": sum_cash_flows,
            "account": acct_state,
            "positions": positions,
            "tracked": tracked,
            "instruments": instruments,
            "bars": [bars_cnt, bars_max_dt, bars_rev],
            "corporate_actions": ca_ver,
            "applied_ca": applied_ca,
        }
        if as_of_date is not None:
            payload["as_of_date"] = str(as_of_date)[:10]
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def get_cached_decision(
        self,
        account: str,
        mode: str = "review",
        profile_name: str | None = None,
        *,
        as_of_date: str | None = None,
    ) -> DecisionReport | None:
        """Load cached decision report only when both profile_name and state_fingerprint match."""
        resolved_profile = self.resolve_profile_name(profile_name)
        cached = self.db.get_latest_signal_report(
            account,
            mode=mode,
            profile_name=resolved_profile,
            release_id=self.release_id,
        )
        if not cached:
            return None
        try:
            rep = DecisionReport.model_validate(cached)
        except Exception as exc:
            logger.warning(
                "Cached decision report deserialization failed for %s (%s): %s",
                account,
                mode,
                exc,
            )
            return None
        if as_of_date is not None and rep.as_of_date != str(as_of_date)[:10]:
            return None
        eff_as_of = str(as_of_date)[:10] if as_of_date is not None else (rep.as_of_date or None)
        expected_fp = self.compute_decision_fingerprint(
            account,
            resolved_profile,
            as_of_date=eff_as_of,
        )
        if rep.profile_name != resolved_profile or rep.state_fingerprint != expected_fp:
            return None
        return rep

    def _resolve_item_benchmark(self, item: WatchlistItem) -> str:
        if item.benchmark_code and item.benchmark_code.strip():
            try:
                return normalize_code(item.benchmark_code.strip(), is_index=True)
            except ValueError:
                pass
        return default_style_benchmark(
            item.code,
            item.asset_type,
            item.name,
            style_benchmarks=self.config.market.style_benchmarks,
        )

    def _collect_benchmark_codes(self, items: list[WatchlistItem]) -> tuple[str, list[str]]:
        primary = normalize_code(self.config.market.benchmark_code, is_index=True)
        codes: list[str] = [primary]
        seen: set[str] = {primary}
        for raw_bm in self.config.market.style_benchmarks.values():
            try:
                norm_bm = normalize_code(raw_bm, is_index=True)
                if norm_bm not in seen:
                    codes.append(norm_bm)
                    seen.add(norm_bm)
            except ValueError:
                pass
        for item in items:
            bm = self._resolve_item_benchmark(item)
            if bm not in seen:
                codes.append(bm)
                seen.add(bm)
        return primary, codes

    def _load_bars_for_decision(
        self,
        codes: list[str],
        tail_limit: int,
    ) -> dict[str, pd.DataFrame]:
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        has_custom_get_bars = (
            "get_bars" in getattr(self.market_data, "__dict__", {})
            or type(self.market_data).get_bars is not MarketDataService.get_bars
        )
        if has_custom_get_bars:
            return {c: self.market_data.get_bars(c) for c in unique_codes}
        return self.db.get_tail_bars_batch_df(unique_codes, limit=tail_limit)

    def _get_merged_corporate_actions(
        self,
        code: str,
        bars_df: pd.DataFrame | None = None,
    ) -> dict[str, CorporateAction]:
        stored = self.db.list_corporate_actions(code=code)
        if stored:
            return {act.ex_date: act for act in stored}
        sync_st = self.db.get_sync_state(code)
        if sync_st is not None and sync_st.status == "ok":
            return {}
        df = bars_df if bars_df is not None else self.market_data.get_bars(code)
        inferred = infer_corporate_actions_from_bars(code, df) if not df.empty else []
        return merge_corporate_actions(inferred, stored)

    def apply_pending_corporate_action(
        self,
        account: str,
        code: str,
        ex_date: str,
    ) -> Position | None:
        """Apply a pending corporate action to a live/paper position and mark it applied."""
        norm_code = normalize_code(code)
        merged = self._get_merged_corporate_actions(norm_code)
        action = merged.get(ex_date)
        if action is None:
            raise ValueError(f"未找到 {norm_code} 在 {ex_date} 的除权除息记录")
        with self.db.transaction():
            updated = self.ledger.apply_corporate_action(
                account=account,
                code=norm_code,
                cash_dividend_per_share=action.cash_dividend_per_share,
                bonus_shares_ratio=action.bonus_shares_ratio,
                trade_date=action.ex_date,
            )
            self.db.mark_corporate_action_applied(account, norm_code, ex_date)
        return updated

    def apply_manual_corporate_action(
        self,
        account: str,
        code: str,
        cash_dividend_per_share: float = 0.0,
        bonus_shares_ratio: float = 0.0,
        trade_date: str = "",
        note: str = "",
    ) -> Position | None:
        """Persist a manual corporate action, adjust the account ledger, and mark applied atomically."""
        norm_code = normalize_code(code)
        eff_date = trade_date.strip()
        with self.db.transaction():
            if eff_date:
                act = CorporateAction(
                    code=norm_code,
                    ex_date=eff_date,
                    cash_dividend_per_share=float(cash_dividend_per_share),
                    bonus_shares_ratio=float(bonus_shares_ratio),
                    source="manual",
                    note=note or f"手工除权校准: 分红 {cash_dividend_per_share:.4f}/股, 送转 {bonus_shares_ratio:.4f}",
                )
                self.db.upsert_corporate_actions([act], overwrite_manual=True)
            updated = self.ledger.apply_corporate_action(
                account=account,
                code=norm_code,
                cash_dividend_per_share=cash_dividend_per_share,
                bonus_shares_ratio=bonus_shares_ratio,
                trade_date=eff_date,
            )
            if eff_date and updated is not None:
                self.db.mark_corporate_action_applied(account, norm_code, eff_date)
        return updated

    def _compute_in_memory_summary(
        self,
        account: str,
        as_of_date: str,
        latest_prices: dict[str, float],
        *,
        trailing_activate_pct: float | None = None,
    ) -> AccountSummary:
        """Compute account summary with in-memory T+1 unlock and peak/trailing updates (zero DB writes)."""
        summary = self.ledger.get_account_summary(account, latest_prices)
        if not summary.positions:
            return summary

        updated_positions: list[Position] = []
        for pos in summary.positions:
            updates: dict[str, Any] = {}
            ref_date = pos.last_trade_date or pos.entry_date
            if ref_date < as_of_date and pos.available_shares != pos.total_shares:
                updates["available_shares"] = pos.total_shares
            if trailing_activate_pct is not None:
                px = float(latest_prices.get(pos.code, 0.0))
                if px > 0.0:
                    new_peak = max(float(pos.peak_price), px, float(pos.avg_cost))
                    new_activated = bool(pos.trailing_activated)
                    if (
                        not new_activated
                        and pos.avg_cost > 0.0
                        and (new_peak / pos.avg_cost - 1.0) >= float(trailing_activate_pct)
                    ):
                        new_activated = True
                    if new_peak != pos.peak_price:
                        updates["peak_price"] = new_peak
                    if new_activated != pos.trailing_activated:
                        updates["trailing_activated"] = new_activated
            updated_positions.append(pos.model_copy(update=updates) if updates else pos)
        return summary.model_copy(update={"positions": updated_positions})

    def _prepare_decision_market_context(
        self,
        *,
        items: list[WatchlistItem],
        mode: str,
        eff_config: AppConfig,
        auto_sync: bool = False,
        auto_sync_stale: bool = True,
        prefetched_quotes: dict[str, RealtimeQuote] | None = None,
        freshness_result: HistoryFreshnessResult | None = None,
        save_report: bool = True,
        record_snapshots: bool = True,
        reference_date: str | None = None,
        force_data_gate: bool = False,
    ) -> dict[str, Any]:
        """Build shared market/bar/indicator/AlphaEngine context reused across accounts in dual decisions (R3-4)."""
        t0 = time.perf_counter()
        primary_bench, bench_codes = self._collect_benchmark_codes(items)
        bench_items = [
            WatchlistItem(
                code=bc,
                name=bc,
                asset_type=AssetType.INDEX,
                limit_pct=0.10,
                use_market_regime=False,
            )
            for bc in bench_codes
        ]

        notes: list[str] = []
        quotes: dict[str, Any] = {}
        is_any_preview = False
        expected_review_close: str | None = None
        freshness: HistoryFreshnessResult | None = freshness_result

        if mode == "review":
            if auto_sync:
                _, cal_warns = self.market_data.ensure_trading_calendar(reference_date=reference_date)
                notes.extend(cal_warns)
                expected_review_close = self.resolve_expected_close_date(reference_date=reference_date)
                if expected_review_close:
                    all_codes = list(dict.fromkeys([*bench_codes, *(it.code for it in items)]))
                    latest_map = self.db.get_latest_bar_dates(all_codes)
                    stale_codes = [c for c in all_codes if latest_map.get(c, "") < expected_review_close]
                    if stale_codes:
                        _, sync_errs = self.sync_market_data(sync_calendar_online=False)
                        if sync_errs:
                            notes.append(
                                "盘后自动同步部分标的失败："
                                + "；".join(f"{k}({v})" for k, v in list(sync_errs.items())[:5])
                            )
                        else:
                            notes.append(
                                f"盘后自动同步：已对齐收盘日线至 {expected_review_close}（补齐 {len(stale_codes)} 只）。"
                            )
            else:
                expected_review_close = self.resolve_expected_close_date(reference_date=reference_date)

        if mode == "preclose":
            if prefetched_quotes is not None:
                quotes = dict(prefetched_quotes)
            else:
                try:
                    quotes = self.market_data.fetch_realtime_quotes([*bench_items, *items])
                except Exception as exc:
                    logger.warning("Realtime quote fetch failed in preclose mode: %s", exc)
                    notes.append(f"实时行情拉取异常，已降级使用本地最新缓存日线：{exc}")
                    quotes = {}

            if freshness is None and (quotes or reference_date):
                target_dt = reference_date or max(q.trade_date for q in quotes.values())
                freshness = self.check_and_repair_history_freshness(
                    target_date=target_dt,
                    items=items,
                    bench_codes=bench_codes,
                    auto_sync=auto_sync_stale,
                )

            if freshness is not None:
                for w in freshness.calendar_warnings:
                    if w not in notes:
                        notes.append(w)
                if freshness.repaired_codes:
                    notes.append(
                        f"历史日线缺口自动补拉成功（已对齐至上一交易日 {freshness.prev_trade_date}）："
                        + ", ".join(freshness.repaired_codes[:8])
                        + (f" 等共 {len(freshness.repaired_codes)} 只" if len(freshness.repaired_codes) > 8 else "")
                    )
                if freshness.remaining_stale:
                    stale_desc = "；".join(
                        f"{c}(本地:{dt})" for c, dt in list(freshness.remaining_stale.items())[:6]
                    )
                    extra = (
                        f" 等共 {len(freshness.remaining_stale)} 只"
                        if len(freshness.remaining_stale) > 6
                        else ""
                    )
                    notes.insert(
                        0,
                        f"⚠ 历史日线缺口拦截（上一交易日 {freshness.prev_trade_date}）："
                        f"{stale_desc}{extra} 补拉失败或仍落后，已拦截尾盘拼K与买入开仓防止指标失真！",
                    )

        stale_blocked_codes: set[str] = (
            set(freshness.remaining_stale.keys()) if freshness is not None else set()
        )
        primary_bench_stale = primary_bench in stale_blocked_codes

        item_codes = [item.code for item in items]
        all_load_codes = list(dict.fromkeys([*bench_codes, *item_codes]))
        configured_tail = int(getattr(eff_config.strategy, "preclose_tail_bars", 160))
        min_bars_floor = int(eff_config.strategy.min_history_bars) + 60
        tail_limit = (
            max(min_bars_floor, configured_tail)
            if mode == "preclose"
            else max(200, min_bars_floor, configured_tail)
        )
        raw_bars_map = self._load_bars_for_decision(all_load_codes, tail_limit=tail_limit)

        bench_dfs: dict[str, pd.DataFrame] = {}
        latest_dates: list[str] = []
        for bc in bench_codes:
            bdf = raw_bars_map.get(bc, pd.DataFrame())
            if mode == "preclose" and bc in quotes and not bdf.empty and bc not in stale_blocked_codes:
                bdf, _, bench_preview = self.market_data.stitch_realtime_bar(bdf, quotes[bc])
                is_any_preview = is_any_preview or bench_preview
            bench_dfs[bc] = bdf
            if not bdf.empty:
                latest_dates.append(str(bdf.iloc[-1]["trade_date"]))

        symbol_frames: dict[str, tuple[pd.DataFrame, float, bool]] = {}
        latest_prices: dict[str, float] = {}
        snapshot_scales: dict[str, float] = {}
        for item in items:
            df = raw_bars_map.get(item.code, pd.DataFrame())
            vol_scale = 1.0
            preview = False
            if (
                mode == "preclose"
                and item.code in quotes
                and item.code not in stale_blocked_codes
            ):
                df, vol_scale, preview = self.market_data.stitch_realtime_bar(df, quotes[item.code])
                snapshot_scales[item.code] = vol_scale
                is_any_preview = is_any_preview or preview
            symbol_frames[item.code] = (df, vol_scale, preview)
            if not df.empty:
                latest_prices[item.code] = float(df.iloc[-1]["raw_close"])
                latest_dates.append(str(df.iloc[-1]["trade_date"]))

        if (
            mode == "preclose"
            and quotes
            and save_report
            and record_snapshots
            and getattr(eff_config.market, "record_intraday_snapshots", True)
        ):
            try:
                self.market_data.record_intraday_snapshots(quotes, snapshot_scales)
            except Exception as exc:
                logger.warning("Failed to record intraday snapshots: %s", exc)

        as_of_date = max(latest_dates) if latest_dates else today_cn_str()
        bars_by_code = {c: tup[0] for c, tup in symbol_frames.items()}
        prev_td_for_gate = (
            freshness.prev_trade_date
            if freshness is not None
            else self.db.get_prev_trading_date(as_of_date)
        )
        gate_errors = self.validate_decision_data_readiness(
            items=items,
            bars_by_code=bars_by_code,
            bench_dfs=bench_dfs,
            primary_bench=primary_bench,
            as_of_date=as_of_date,
            mode=mode,
            prev_trade_date=prev_td_for_gate,
        )
        if gate_errors:
            if force_data_gate:
                notes.insert(
                    0,
                    f"⚠ [--force 强制绕过数据门禁] 已忽略 {len(gate_errors)} 项门禁异常：" + "；".join(gate_errors),
                )
            else:
                label = "复盘" if mode == "review" else "尾盘决策"
                raise RuntimeError(f"数据质量门禁拦截{label}：" + "；".join(gate_errors))

        t_bars_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        t_score_start = time.perf_counter()

        scoring_items = [it for it in items if not getattr(it, "protected_holding", False)]
        regime_codes = [it.code for it in scoring_items if it.use_market_regime]
        breadth_span = max(1, int(getattr(eff_config.strategy, "regime_breadth_ema_span", 3)))
        breadth_df = compute_market_breadth_series(bars_by_code, regime_codes, ema_span=breadth_span)
        day_b20: float | None = None
        day_b60: float | None = None
        if not breadth_df.empty:
            b_row = breadth_df.loc[as_of_date] if as_of_date in breadth_df.index else breadth_df.iloc[-1]
            if pd.notna(b_row.get("breadth_ma20")):
                day_b20 = float(b_row["breadth_ma20"])
            if pd.notna(b_row.get("breadth_ma60")):
                day_b60 = float(b_row["breadth_ma60"])

        style_weights = compute_style_weights(scoring_items or items, eff_config.market.style_benchmarks)
        instruments_map = self.db.get_instruments_batch(item_codes)
        ca_batch = self.db.list_corporate_actions_batch(item_codes)
        sync_states_map = self.db.get_sync_states_batch(item_codes)
        merged_actions_by_code: dict[str, dict[str, CorporateAction]] = {}
        for item in items:
            df_sym = symbol_frames[item.code][0]
            stored_ca = ca_batch.get(item.code, [])
            if stored_ca:
                ca_map = {act.ex_date: act for act in stored_ca}
            else:
                sync_st = sync_states_map.get(item.code)
                if sync_st is not None and sync_st.status == "ok":
                    ca_map = {}
                else:
                    inferred = infer_corporate_actions_from_bars(item.code, df_sym) if not df_sym.empty else []
                    ca_map = merge_corporate_actions(inferred, stored_ca)
            merged_actions_by_code[item.code] = ca_map

        pipeline = DecisionPipeline.from_config(eff_config)
        sec_status_history = self.db.list_security_status_history() or None
        ds_hash: str | None = None
        if mode == "review" and not is_any_preview:
            ds_hash = str(self.db.compute_current_data_version().get("dataset_hash") or "") or None
        # Kernel Zero-Intrusion (G5): protected_holding items are excluded from cross-sectional scoring
        # so they never contaminate universe z-scores/rankings, while still evaluated for exits/stops.
        cross_breakdowns = pipeline.score_cross_section(
            items=scoring_items,
            bars_by_code=bars_by_code,
            as_of_date=as_of_date,
            benchmark_df=bench_dfs.get(primary_bench),
            instruments_by_code=instruments_map,
            scoring_mode=eff_config.strategy.scoring_mode,
            security_status_history=sec_status_history,
            dataset_hash=ds_hash,
        )
        t_score_ms = round((time.perf_counter() - t_score_start) * 1000.0, 2)

        return {
            "primary_bench": primary_bench,
            "bench_codes": bench_codes,
            "bench_dfs": bench_dfs,
            "symbol_frames": symbol_frames,
            "bars_by_code": bars_by_code,
            "latest_prices": latest_prices,
            "snapshot_scales": snapshot_scales,
            "as_of_date": as_of_date,
            "is_any_preview": is_any_preview,
            "freshness": freshness,
            "stale_blocked_codes": stale_blocked_codes,
            "primary_bench_stale": primary_bench_stale,
            "quotes": quotes,
            "expected_review_close": expected_review_close,
            "notes": notes,
            "day_b20": day_b20,
            "day_b60": day_b60,
            "style_weights": style_weights,
            "instruments_map": instruments_map,
            "merged_actions_by_code": merged_actions_by_code,
            "cross_breakdowns": cross_breakdowns,
            "timings_ms": {
                "load_bars_ms": t_bars_ms,
                "scoring_ms": t_score_ms,
            },
        }

    def generate_decision(
        self,
        account: str = "paper",
        mode: str = "review",
        profile_name: str | None = None,
        save_report: bool = True,
        update_nav: bool = True,
        notify: bool = False,
        *,
        auto_sync: bool = False,
        auto_sync_stale: bool = True,
        prefetched_quotes: dict[str, RealtimeQuote] | None = None,
        freshness_result: HistoryFreshnessResult | None = None,
        record_snapshots: bool = True,
        reference_date: str | None = None,
        force_data_gate: bool = False,
        allow_degraded_data: bool = False,
        _market_context: dict[str, Any] | None = None,
    ) -> DecisionReport:
        if mode not in ("review", "preclose"):
            raise ValueError(f"Unsupported decision mode: {mode!r}")

        t_total = time.perf_counter()
        eff_config = self.config.resolve_effective_config()
        resolved_profile = self.resolve_profile_name(profile_name)
        base_profile = eff_config.profiles[resolved_profile]
        eff_force_gate = bool(force_data_gate or allow_degraded_data)
        items = self._collect_tracked_items(account=account)

        if _market_context is not None and all(it.code in _market_context["symbol_frames"] for it in items):
            ctx = _market_context
        else:
            ctx = self._prepare_decision_market_context(
                items=items,
                mode=mode,
                eff_config=eff_config,
                auto_sync=auto_sync,
                auto_sync_stale=auto_sync_stale,
                prefetched_quotes=prefetched_quotes,
                freshness_result=freshness_result,
                save_report=save_report,
                record_snapshots=record_snapshots,
                reference_date=reference_date,
                force_data_gate=eff_force_gate,
            )

        primary_bench: str = ctx["primary_bench"]
        bench_dfs: dict[str, pd.DataFrame] = ctx["bench_dfs"]
        symbol_frames: dict[str, tuple[pd.DataFrame, float, bool]] = ctx["symbol_frames"]
        bars_by_code: dict[str, pd.DataFrame] = {it.code: ctx["bars_by_code"][it.code] for it in items}
        latest_prices: dict[str, float] = {
            c: px for c, px in ctx["latest_prices"].items() if c in bars_by_code
        }
        as_of_date: str = ctx["as_of_date"]
        is_any_preview: bool = ctx["is_any_preview"]
        freshness: HistoryFreshnessResult | None = ctx["freshness"]
        stale_blocked_codes: set[str] = ctx["stale_blocked_codes"]
        primary_bench_stale: bool = ctx["primary_bench_stale"]
        quotes: dict[str, Any] = ctx["quotes"]
        expected_review_close: str | None = ctx["expected_review_close"]
        notes: list[str] = list(ctx["notes"])
        day_b20: float | None = ctx["day_b20"]
        day_b60: float | None = ctx["day_b60"]
        instruments_map: dict[str, InstrumentMeta] = ctx["instruments_map"]
        merged_actions_by_code: dict[str, dict[str, CorporateAction]] = ctx["merged_actions_by_code"]
        cross_breakdowns: dict[str, FactorBreakdown] = ctx["cross_breakdowns"]

        # R3-2: Pure in-memory summary & drawdown evaluation (DB writes deferred to atomic review commit)
        summary = self._compute_in_memory_summary(account, as_of_date, latest_prices)

        peak_unit_nav = max(
            self.db.get_nav_peak_unit_nav(account),
            float(summary.unit_nav),
            1.0,
        )
        prev_guard_level = self.db.get_meta(f"dd_guard_level:{account}", "NORMAL") or "NORMAL"
        try:
            halted_days = int(self.db.get_meta(f"dd_guard_halted_days:{account}", "0") or 0)
        except (TypeError, ValueError):
            halted_days = 0
        last_dd_date = self.db.get_meta(f"dd_guard_last_date:{account}", "") or ""
        raw_anchor = self.db.get_meta(f"dd_guard_probation_anchor:{account}")
        try:
            probation_anchor = float(raw_anchor) if raw_anchor not in (None, "") else None
        except (TypeError, ValueError):
            probation_anchor = None

        raw_guard = evaluate_drawdown_guard(
            current_equity=float(summary.unit_nav),
            peak_equity=peak_unit_nav,
            base_profile_name=resolved_profile,
            prev_level=prev_guard_level,
            config=eff_config,
            halted_days=halted_days,
            probation_anchor_drawdown=probation_anchor,
        )
        display_peak_equity = max(
            round(peak_unit_nav * max(float(summary.total_shares), float(summary.initial_capital)), 2),
            float(summary.total_equity),
        )
        drawdown_guard = raw_guard.model_copy(
            update={
                "peak_equity": display_peak_equity,
                "current_equity": float(summary.total_equity),
                "peak_unit_nav": float(peak_unit_nav),
                "current_unit_nav": float(summary.unit_nav),
            }
        )

        if drawdown_guard.active_level == "HALTED":
            if prev_guard_level != "HALTED":
                next_halted = 1
            elif as_of_date != last_dd_date:
                next_halted = halted_days + 1
            else:
                next_halted = halted_days
        else:
            next_halted = 0

        effective_profile_name = drawdown_guard.effective_profile or resolved_profile
        effective_profile = eff_config.profiles.get(effective_profile_name, base_profile)
        if drawdown_guard.active_level != "NORMAL" and drawdown_guard.message:
            notes.append(drawdown_guard.message)

        if latest_prices:
            summary = self._compute_in_memory_summary(
                account,
                as_of_date,
                latest_prices,
                trailing_activate_pct=effective_profile.trailing_activate_pct,
            )
        pos_map: dict[str, Position] = {p.code: p for p in summary.positions}

        rebal_freq = str(getattr(eff_config.strategy, "rebalance_frequency", "weekly") or "weekly").lower()
        future_tds = self.db.list_trading_dates(start_date=as_of_date) if (rebal_freq != "daily" and pos_map) else []
        is_rebal_day = resolve_rebalance_day_live(
            as_of_date=as_of_date,
            future_trading_dates=future_tds,
            frequency=rebal_freq,
            has_positions=bool(pos_map),
        )

        pipeline = DecisionPipeline.from_config(eff_config)
        style_weights = compute_style_weights(items, eff_config.market.style_benchmarks)
        regime, style_regimes = pipeline.evaluate_style_regimes(
            benchmark_dfs=bench_dfs,
            profile=effective_profile,
            primary_benchmark=primary_bench,
            style_weights=style_weights or None,
            breadth_ma20=day_b20,
            breadth_ma60=day_b60,
            enable_continuous=bool(getattr(eff_config.strategy, "enable_continuous_regime", True)),
        )
        regime = regime.model_copy(update={"is_rebalance_day": is_rebal_day})

        cal_date_set_all: list[str] = []
        if pos_map:
            entry_dates = [p.entry_date for p in pos_map.values() if p.entry_date]
            if entry_dates:
                cal_date_set_all = self.db.list_trading_dates(
                    start_date=min(entry_dates),
                    end_date=as_of_date,
                )
        cal_date_lookup = set(cal_date_set_all)

        # Detect pending corporate actions on open holdings
        applied_ca = self.db.list_applied_corporate_actions(account)
        pending_actions: list[CorporateAction] = []
        pending_actions_by_code: dict[str, list[CorporateAction]] = {}
        for item in items:
            ca_map = merged_actions_by_code.get(item.code, {})
            pos = pos_map.get(item.code)
            if pos is not None and pos.total_shares > 0:
                sym_pending: list[CorporateAction] = []
                for ex_dt, act in sorted(ca_map.items()):
                    if pos.entry_date < ex_dt <= as_of_date and (item.code, ex_dt) not in applied_ca:
                        pending_actions.append(act)
                        sym_pending.append(act)
                if sym_pending:
                    pending_actions_by_code[item.code] = sym_pending

        if pending_actions:
            ca_desc = "；".join(
                f"{a.code}({a.ex_date}: 分红¥{a.cash_dividend_per_share:.3f}/股, 送转{a.bonus_shares_ratio:.2f})"
                for a in pending_actions[:5]
            )
            notes.append(f"检测到持仓待确认除权事件（建议在看板或 CLI 同步账本避免误止损）：{ca_desc}")

        active_cooldowns = self.db.list_stop_loss_cooldowns(account, active_on=as_of_date)
        cooldown_map: dict[str, StopLossCooldown] = {cd.code: cd for cd in active_cooldowns}
        industries: dict[str, str] = {}
        max_order_notionals: dict[str, float] = {}

        t_alloc_start = time.perf_counter()
        signals: list[SignalResult] = []
        position_held_days: dict[str, int] = {}
        for item in items:
            df, vol_scale, preview = symbol_frames[item.code]
            bm_code = self._resolve_item_benchmark(item)
            bm_df = bench_dfs.get(bm_code)
            if bm_df is None or bm_df.empty:
                item_regime = regime
            else:
                item_regime = style_regimes.get(bm_code, regime)

            sym_date = str(df.iloc[-1]["trade_date"]) if not df.empty else as_of_date
            ex_action = merged_actions_by_code.get(item.code, {}).get(sym_date)
            quote = quotes.get(item.code) if (mode == "preclose" and item.code in quotes) else None
            etf_prem = quote.premium_rate if quote is not None else None
            q_limit_up = float(quote.limit_up) if (quote is not None and quote.limit_up > 0) else None
            q_limit_down = float(quote.limit_down) if (quote is not None and quote.limit_down > 0) else None

            instrument = instruments_map.get(item.code)
            if instrument is not None and instrument.industry:
                industries[item.code] = instrument.industry
            p_tick = (
                float(instrument.price_tick)
                if (instrument is not None and instrument.price_tick > 0)
                else infer_price_tick(item.asset_type)
            )

            item_for_score = item if item.benchmark_code else item.model_copy(update={"benchmark_code": bm_code})
            pretrade_result = pipeline.evaluate_pretrade(
                item=item_for_score,
                bars_df=df,
                trade_date=as_of_date,
                instrument=instrument,
                ex_action=ex_action,
                active_cooldown=cooldown_map.get(item.code),
            )
            if mode == "preclose" and (
                item.code in stale_blocked_codes or bm_code in stale_blocked_codes or primary_bench_stale
            ):
                stale_targets = [
                    c for c in (item.code, bm_code, primary_bench) if c in stale_blocked_codes
                ]
                prev_td_label = freshness.prev_trade_date if freshness else "上一交易日"
                stale_msg = (
                    f"历史日线缺口（{', '.join(dict.fromkeys(stale_targets))} 未更新至 {prev_td_label}），"
                    "已拦截拼K与买入开仓"
                )
                pretrade_result = pretrade_result.model_copy(
                    update={
                        "passed": False,
                        "can_buy": False,
                        "block_reasons": [*pretrade_result.block_reasons, stale_msg],
                        "triggered_rules": [*pretrade_result.triggered_rules, "STALE_HISTORY_BLOCK"],
                    }
                )
            if pretrade_result.max_order_notional is not None:
                max_order_notionals[item.code] = pretrade_result.max_order_notional

            pos = pos_map.get(item.code)
            holding_trading_days: int | None = None
            if pos is not None and pos.entry_date and cal_date_set_all and sym_date in cal_date_lookup:
                holding_trading_days = max(
                    0,
                    bisect_right(cal_date_set_all, sym_date) - bisect_right(cal_date_set_all, pos.entry_date),
                )
                position_held_days[item.code] = holding_trading_days

            bd = cross_breakdowns.get(
                item.code,
                FactorBreakdown(
                    trend_quality_score=50.0,
                    tail_stability_score=50.0,
                    volume_price_score=50.0,
                    pullback_score=50.0,
                    total_score=0.0,
                ),
            )
            sig = build_signal_result(
                item=item_for_score,
                bars_df=df,
                breakdown=bd,
                regime=item_regime,
                position=pos,
                config=eff_config,
                profile=effective_profile,
                mode=mode,
                compute_triggers=(mode == "review"),
                is_intraday_preview=preview,
                volume_scale_factor=vol_scale,
                scoring_mode=eff_config.strategy.scoring_mode,
                ex_action=ex_action,
                etf_premium_rate=etf_prem,
                pending_ex_actions=pending_actions_by_code.get(item.code),
                pretrade_result=pretrade_result,
                limit_up=q_limit_up,
                limit_down=q_limit_down,
                price_tick=p_tick,
                holding_trading_days=holding_trading_days,
                quote=quote,
            )
            signals.append(sig)

        # Localized computation: only held positions + top-K scored candidates enter corr & cov matrices
        local_top_k = max(25, int(getattr(eff_config.strategy, "exit_rank_top_k", 55)))
        ranked_sig_codes = [s.code for s in sorted(signals, key=lambda s: (-s.score, s.code))]
        focus_codes = {p.code for p in summary.positions if p.total_shares > 0} | set(ranked_sig_codes[:local_top_k])
        focus_bars = {c: bars_by_code[c] for c in focus_codes if c in bars_by_code}

        corr_matrix = None
        if eff_config.strategy.enable_correlation_penalty and len(focus_bars) >= 2:
            corr_matrix = compute_return_correlation_matrix(
                focus_bars,
                as_of_date=as_of_date,
                lookback=eff_config.strategy.correlation_lookback_days,
            )

        cov_matrix = None
        if focus_bars and (eff_config.strategy.enable_vol_targeting or summary.positions):
            cov_matrix, _ = compute_shrunk_covariance_matrix(
                focus_bars,
                as_of_date=as_of_date,
                lookback=eff_config.strategy.vol_lookback_days,
            )

        protected_codes = {it.code for it in items if getattr(it, "protected_holding", False)}
        fee_config = self.ledger.get_account_fees(account)
        orders = allocate_orders(
            signals=signals,
            summary=summary,
            regime=regime,
            config=eff_config,
            fee_config=fee_config,
            profile=effective_profile,
            style_regimes=style_regimes,
            corr_matrix=corr_matrix,
            drawdown_guard=drawdown_guard,
            cov_matrix=cov_matrix,
            industries=industries or None,
            max_order_notionals=max_order_notionals or None,
            quotes=quotes if (mode == "preclose" and quotes) else None,
            is_rebalance_day=is_rebal_day,
            position_held_days=position_held_days,
            protected_codes=protected_codes or None,
        )

        items_by_code = {item.code: item for item in items}
        held_bars_for_risk = {
            p.code: bars_by_code[p.code]
            for p in summary.positions
            if p.total_shares > 0 and p.code in bars_by_code
        }
        portfolio_risk = build_portfolio_risk_snapshot(
            positions=summary.positions,
            total_equity=float(summary.total_equity),
            as_of_date=as_of_date,
            target_annual_vol=float(effective_profile.target_annual_vol),
            cov_matrix=cov_matrix,
            bars_by_code=held_bars_for_risk,
            benchmark_df=bench_dfs.get(primary_bench),
            industries=industries or None,
            style_benchmarks=eff_config.market.style_benchmarks,
            items_by_code=items_by_code,
            lookback=eff_config.strategy.vol_lookback_days,
        )
        trading_dates = self.db.list_trading_dates(start_date=as_of_date)
        conditional_orders = build_conditional_orders(
            signals=signals,
            summary=summary,
            orders=orders,
            as_of_date=as_of_date,
            config=eff_config,
            profile=effective_profile,
            trading_dates=trading_dates,
            regime=regime,
            style_regimes=style_regimes,
        )
        t_alloc_ms = round((time.perf_counter() - t_alloc_start) * 1000.0, 2)

        if is_rebal_day:
            notes.append(f"【{rebal_freq} 调仓日】今日可执行截面 Alpha 排名轮动、新开仓与避险 ETF 仓位再平衡。")
        else:
            notes.append("【非调仓日 · 风控守护】今日仅监控硬止损、移动止盈与极端降仓，常规轮动顺延至本周调仓日。")
        if is_any_preview:
            notes.append("当前处于 14:30 前盘中预览时段，量能已按 A 股 U 型曲线折算，请于 14:35~14:50 再次刷新确认最终指令。")
        if mode == "review":
            notes.append("盘后复盘模式：已附带明日「买入观察价 / 止损卖出警戒价」，供次日尾盘对照。")
            if expected_review_close and as_of_date < expected_review_close:
                notes.append(
                    f"数据滞后提示：当前本地最新日线为 {as_of_date}，落后于最新应收盘交易日 {expected_review_close}，建议运行 `astock review --auto-sync` 补齐。"
                )
            _, unconfirmed = self.get_unconfirmed_preclose_orders(account=account, trade_date=as_of_date)
            if unconfirmed:
                notes.append(
                    f"成交确认提醒：今日 14:30 有 {len(unconfirmed)} 笔建议单尚未确认入账，可执行 `astock trade confirm -a {account}` 或在看板一键同步。"
                )

        review_delta: ReviewDeltaSummary | None = None
        daily_pnl: DailyPnlBreakdown | None = None
        if mode == "review":
            prev_raw = self.db.get_previous_signal_report(
                account=account,
                before_date=as_of_date,
                mode="review",
                profile_name=resolved_profile,
                release_id=self.release_id,
            )
            prev_rep: DecisionReport | None = None
            if prev_raw:
                try:
                    prev_rep = DecisionReport.model_validate(prev_raw)
                except Exception as exc:
                    logger.warning(
                        "Previous review report deserialization failed for %s before %s: %s",
                        account,
                        as_of_date,
                        exc,
                    )
                    prev_rep = None

            review_delta = self._build_review_delta(
                as_of_date=as_of_date,
                signals=signals,
                orders=orders,
                bars_by_code=bars_by_code,
                pos_map=pos_map,
                prev_report=prev_rep,
            )
            daily_pnl = self._build_daily_pnl(
                account=account,
                as_of_date=as_of_date,
                latest_prices=latest_prices,
                bars_by_code=bars_by_code,
                bench_dfs=bench_dfs,
                primary_bench=primary_bench,
                style_weights=style_weights,
                prev_report=prev_rep,
            )

        state_fingerprint = self.compute_decision_fingerprint(
            account,
            resolved_profile,
            as_of_date=as_of_date,
        )

        eff_release_id = int(self.release_id or 0)
        report = DecisionReport(
            account=account,
            mode=mode,
            profile_name=resolved_profile,
            state_fingerprint=state_fingerprint,
            release_id=self.release_id,
            version_tag=self.release_version_tag,
            content_hash=self.release_content_hash,
            as_of_date=as_of_date,
            generated_at=now_cn_iso(),
            is_intraday_preview=is_any_preview,
            regime=regime,
            style_regimes=style_regimes,
            drawdown_guard=drawdown_guard,
            pending_corporate_actions=pending_actions,
            summary=summary,
            signals=signals,
            orders=orders,
            portfolio_risk=portfolio_risk,
            conditional_orders=conditional_orders,
            active_cooldowns=active_cooldowns,
            review_delta=review_delta,
            daily_pnl=daily_pnl,
            is_rebalance_day=is_rebal_day,
            notes=notes,
        )

        # R3-2: Persist state atomically ONLY for review + save_report; preclose only saves signal report.
        t_persist_start = time.perf_counter()
        if mode == "review" and save_report:
            with self.db.transaction():
                self.ledger.refresh_t_plus_1(account, as_of_date)
                if latest_prices:
                    self.ledger.update_position_peaks(
                        account,
                        latest_prices,
                        trailing_activate_pct=effective_profile.trailing_activate_pct,
                    )
                self.db.set_meta(f"dd_guard_level:{account}", drawdown_guard.active_level)
                self.db.set_meta(f"dd_guard_halted_days:{account}", str(next_halted))
                self.db.set_meta(f"dd_guard_last_date:{account}", as_of_date)
                self.db.set_meta(
                    f"dd_guard_probation_anchor:{account}",
                    (
                        ""
                        if drawdown_guard.probation_anchor_drawdown is None
                        else str(drawdown_guard.probation_anchor_drawdown)
                    ),
                )
                if update_nav and latest_prices:
                    self.ledger.record_nav_snapshot(account, as_of_date, latest_prices)
                committed_fp = self.compute_decision_fingerprint(
                    account,
                    resolved_profile,
                    as_of_date=as_of_date,
                )
                if committed_fp != report.state_fingerprint:
                    report = report.model_copy(update={"state_fingerprint": committed_fp})
                self.db.save_signal_report(
                    account,
                    as_of_date,
                    mode,
                    report.model_dump(),
                    profile_name=resolved_profile,
                    release_id=eff_release_id,
                )
        elif save_report:
            with self.db.transaction():
                self.db.save_signal_report(
                    account,
                    as_of_date,
                    mode,
                    report.model_dump(),
                    profile_name=resolved_profile,
                    release_id=eff_release_id,
                )
                if mode == "preclose":
                    self._sync_preclose_order_confirmations(
                        account=account,
                        trade_date=as_of_date,
                        release_id=eff_release_id,
                        orders=orders,
                    )
        t_persist_ms = round((time.perf_counter() - t_persist_start) * 1000.0, 2)
        t_total_ms = round((time.perf_counter() - t_total) * 1000.0, 2)
        logger.info(
            "generate_decision[%s/%s] %s finished in %.1fms (bars=%.1fms, score=%.1fms, alloc=%.1fms, persist=%.1fms, symbols=%d)",
            account,
            mode,
            as_of_date,
            t_total_ms,
            ctx["timings_ms"]["load_bars_ms"],
            ctx["timings_ms"]["scoring_ms"],
            t_alloc_ms,
            t_persist_ms,
            len(items),
        )

        if notify:
            md = format_decision_markdown(report)
            title = f"AStock Quant {'尾盘确认' if mode == 'preclose' else '盘后复盘'} ({account} | {as_of_date})"
            ok, msg = send_webhook(self.config.notify, title, md)
            report.notes.append(f"推送状态：{'成功' if ok else '失败'} ({msg})")

        return report

    def generate_dual_decisions(
        self,
        accounts: list[str] | None = None,
        mode: str = "preclose",
        profile_name: str | None = None,
        save_report: bool = True,
        update_nav: bool = True,
        notify: bool = False,
        *,
        auto_sync: bool = True,
        reference_date: str | None = None,
        force_data_gate: bool = False,
        allow_degraded_data: bool = False,
    ) -> dict[str, DecisionReport]:
        """Generate decisions for multiple accounts (default paper + live) sharing one MarketContext (R3-4)."""
        if mode not in ("review", "preclose"):
            raise ValueError(f"Unsupported decision mode: {mode!r}")

        target_accounts = list(dict.fromkeys(accounts or ["paper", "live"]))
        if not target_accounts:
            return {}

        eff_config = self.config.resolve_effective_config()
        eff_force_gate = bool(force_data_gate or allow_degraded_data)
        union_items: list[WatchlistItem] = []
        seen_codes: set[str] = set()
        for acct in target_accounts:
            for item in self._collect_tracked_items(account=acct):
                if item.code not in seen_codes:
                    union_items.append(item)
                    seen_codes.add(item.code)

        shared_ctx = self._prepare_decision_market_context(
            items=union_items,
            mode=mode,
            eff_config=eff_config,
            auto_sync=(auto_sync and mode == "review"),
            auto_sync_stale=auto_sync,
            save_report=save_report,
            record_snapshots=True,
            reference_date=reference_date,
            force_data_gate=eff_force_gate,
        )

        reports: dict[str, DecisionReport] = {}
        for acct in target_accounts:
            reports[acct] = self.generate_decision(
                account=acct,
                mode=mode,
                profile_name=profile_name,
                save_report=save_report,
                update_nav=update_nav,
                notify=notify,
                auto_sync=False,
                auto_sync_stale=auto_sync,
                record_snapshots=False,
                reference_date=reference_date,
                force_data_gate=eff_force_gate,
                _market_context=shared_ctx,
            )
        return reports

    @staticmethod
    def _daily_return_on_date(df: pd.DataFrame | None, target_date: str) -> float:
        if df is None or df.empty or len(df) < 2:
            return 0.0
        work = df[df["trade_date"].astype(str) <= str(target_date)]
        if len(work) < 2:
            return 0.0
        c0 = float(work.iloc[-2]["adj_close"])
        c1 = float(work.iloc[-1]["adj_close"])
        if c0 > 0.0 and c1 > 0.0:
            return (c1 / c0) - 1.0
        return 0.0

    def _build_review_delta(
        self,
        *,
        as_of_date: str,
        signals: list[SignalResult],
        orders: list[OrderPlan],
        bars_by_code: dict[str, pd.DataFrame],
        pos_map: dict[str, Position],
        prev_report: DecisionReport | None,
    ) -> ReviewDeltaSummary:
        eff_config = self.config.resolve_effective_config()
        curr_ranked = sorted(signals, key=lambda s: (-s.score, s.code))
        curr_rank_map = {s.code: idx for idx, s in enumerate(curr_ranked, start=1)}
        curr_order_action = {o.code: o.action.value for o in orders}
        top_k = max(8, int(getattr(eff_config.strategy, "enter_rank_top_k", 8)))

        prev_sig_map: dict[str, SignalResult] = {}
        prev_rank_map: dict[str, int] = {}
        prev_order_action: dict[str, str] = {}
        if prev_report is not None:
            prev_ranked = sorted(prev_report.signals, key=lambda s: (-s.score, s.code))
            prev_rank_map = {s.code: idx for idx, s in enumerate(prev_ranked, start=1)}
            prev_sig_map = {s.code: s for s in prev_report.signals}
            prev_order_action = {o.code: o.action.value for o in prev_report.orders}

        delta_items: list[SignalDeltaItem] = []
        for sig in curr_ranked:
            curr_rank = curr_rank_map[sig.code]
            curr_act = curr_order_action.get(sig.code, sig.action.value)
            prev_sig = prev_sig_map.get(sig.code)
            prev_rank = prev_rank_map.get(sig.code)
            prev_score = prev_sig.score if prev_sig is not None else None
            prev_act = prev_order_action.get(sig.code, prev_sig.action.value) if prev_sig is not None else ""
            is_held = sig.code in pos_map and pos_map[sig.code].total_shares > 0

            hard_cushion: float | None = None
            trail_cushion: float | None = None
            prev_hard_cushion: float | None = None
            if sig.price > 0.0:
                if sig.risk.hard_stop_price is not None and sig.risk.hard_stop_price > 0.0:
                    hard_cushion = round((sig.price - sig.risk.hard_stop_price) / sig.price, 6)
                if sig.risk.trailing_stop_price is not None and sig.risk.trailing_stop_price > 0.0:
                    trail_cushion = round((sig.price - sig.risk.trailing_stop_price) / sig.price, 6)
            if (
                prev_sig is not None
                and prev_sig.price > 0.0
                and prev_sig.risk.hard_stop_price is not None
                and prev_sig.risk.hard_stop_price > 0.0
            ):
                prev_hard_cushion = round(
                    (prev_sig.price - prev_sig.risk.hard_stop_price) / prev_sig.price,
                    6,
                )

            d_score = round(sig.score - prev_score, 2) if prev_score is not None else 0.0
            d_rank = (prev_rank - curr_rank) if prev_rank is not None else 0
            act_changed = bool(prev_act and curr_act != prev_act)
            is_new_top = (not is_held) and curr_rank <= top_k and (prev_rank is None or prev_rank > top_k)

            delta_items.append(
                SignalDeltaItem(
                    code=sig.code,
                    name=sig.name,
                    prev_score=round(prev_score, 2) if prev_score is not None else None,
                    curr_score=round(sig.score, 2),
                    delta_score=d_score,
                    prev_rank=prev_rank,
                    curr_rank=curr_rank,
                    delta_rank=d_rank,
                    prev_action=prev_act,
                    curr_action=curr_act,
                    action_changed=act_changed,
                    is_held=is_held,
                    is_new_top_candidate=is_new_top,
                    hard_stop_cushion_pct=hard_cushion,
                    trailing_stop_cushion_pct=trail_cushion,
                    prev_hard_stop_cushion_pct=prev_hard_cushion,
                )
            )

        new_top = [d for d in delta_items if d.is_new_top_candidate][:10]
        transitions = [d for d in delta_items if d.action_changed][:15]
        holdings = [d for d in delta_items if d.is_held]
        top_gainers = sorted(
            [d for d in delta_items if d.prev_rank is not None and d.delta_rank > 0],
            key=lambda d: (-d.delta_rank, -d.delta_score, d.code),
        )[:10]

        trigger_reviews: list[TriggerReviewItem] = []
        if prev_report is not None:
            sig_curr_map = {s.code: s for s in signals}
            for ps in prev_sig_map.values():
                if ps.next_buy_trigger_price is None and ps.next_sell_trigger_price is None:
                    continue
                df = bars_by_code.get(ps.code)
                if df is None or df.empty:
                    continue
                day_rows = df[df["trade_date"].astype(str) == str(as_of_date)]
                row = day_rows.iloc[-1] if not day_rows.empty else df.iloc[-1]
                today_high = float(row.get("raw_high", row.get("raw_close", 0.0)))
                today_low = float(row.get("raw_low", row.get("raw_close", 0.0)))
                today_close = float(row.get("raw_close", 0.0))
                buy_hit = bool(
                    ps.next_buy_trigger_price is not None
                    and ps.next_buy_trigger_price > 0.0
                    and today_high >= ps.next_buy_trigger_price - 1e-6
                )
                sell_hit = bool(
                    ps.next_sell_trigger_price is not None
                    and ps.next_sell_trigger_price > 0.0
                    and today_low <= ps.next_sell_trigger_price + 1e-6
                )
                is_focus = (
                    buy_hit
                    or sell_hit
                    or ps.code in pos_map
                    or curr_rank_map.get(ps.code, 9999) <= top_k
                )
                if not is_focus:
                    continue
                if buy_hit and sell_hit:
                    note = "盘中先后触及买/卖观察价"
                elif buy_hit:
                    note = f"触及买点 ({today_high:.2f} >= {ps.next_buy_trigger_price:.2f})"
                elif sell_hit:
                    note = f"击穿卖点 ({today_low:.2f} <= {ps.next_sell_trigger_price:.2f})"
                else:
                    note = "未触及昨日观察位"
                cs = sig_curr_map.get(ps.code)
                trigger_reviews.append(
                    TriggerReviewItem(
                        code=ps.code,
                        name=cs.name if cs is not None else ps.name,
                        prev_buy_trigger_price=ps.next_buy_trigger_price,
                        prev_sell_trigger_price=ps.next_sell_trigger_price,
                        today_high=round(today_high, 4),
                        today_low=round(today_low, 4),
                        today_close=round(today_close, 4),
                        buy_triggered=buy_hit,
                        sell_triggered=sell_hit,
                        status_note=note,
                    )
                )
            trigger_reviews.sort(
                key=lambda r: (
                    0 if (r.sell_triggered or r.buy_triggered) else 1,
                    curr_rank_map.get(r.code, 9999),
                    r.code,
                )
            )
            trigger_reviews = trigger_reviews[:15]

        return ReviewDeltaSummary(
            prev_report_date=prev_report.as_of_date if prev_report is not None else "",
            curr_report_date=as_of_date,
            new_top_candidates=new_top,
            action_transitions=transitions,
            holding_deltas=holdings,
            top_rank_gainers=top_gainers,
            trigger_reviews=trigger_reviews,
        )

    def _build_daily_pnl(
        self,
        *,
        account: str,
        as_of_date: str,
        latest_prices: dict[str, float],
        bars_by_code: dict[str, pd.DataFrame],
        bench_dfs: dict[str, pd.DataFrame],
        primary_bench: str,
        style_weights: dict[str, float],
        prev_report: DecisionReport | None,
    ) -> DailyPnlBreakdown:
        prev_prices: dict[str, float] = {}
        for code, df in bars_by_code.items():
            if df is None or df.empty:
                continue
            prior = df[df["trade_date"].astype(str) < str(as_of_date)]
            if not prior.empty:
                px = float(prior.iloc[-1]["raw_close"])
                if px > 0.0:
                    prev_prices[code] = px

        prev_rep_pos: dict[str, tuple[int, float]] = {}
        if prev_report is not None:
            for p in prev_report.summary.positions:
                px = p.last_price if p.last_price > 0 else p.avg_cost
                prev_rep_pos[p.code] = (p.total_shares, px)
                if p.code not in prev_prices and px > 0:
                    prev_prices[p.code] = px

        bench_ret = self._daily_return_on_date(bench_dfs.get(primary_bench), as_of_date)
        style_ret: float | None = None
        if style_weights:
            total_w = 0.0
            weighted_ret = 0.0
            for bm_code, w in style_weights.items():
                if bm_code in bench_dfs and w > 0.0:
                    weighted_ret += w * self._daily_return_on_date(bench_dfs[bm_code], as_of_date)
                    total_w += w
            if total_w > 0.0:
                style_ret = weighted_ret / total_w

        pnl = self.ledger.compute_daily_pnl_breakdown(
            account=account,
            trade_date=as_of_date,
            latest_prices=latest_prices,
            prev_prices=prev_prices,
            benchmark_return=bench_ret,
            benchmark_code=primary_bench,
            style_excess_return=None,
            prev_report_positions=prev_rep_pos or None,
        )
        if style_ret is not None:
            pnl = pnl.model_copy(
                update={"style_excess_return": round(pnl.total_daily_return - style_ret, 6)}
            )
        return pnl

    def get_daily_pnl_breakdown(
        self,
        account: str = "paper",
        trade_date: str | None = None,
    ) -> DailyPnlBreakdown:
        """Compute daily position-level PnL decomposition for `account` on `trade_date`."""
        positions = self.db.list_positions(account)
        target_date = trade_date or self.db.get_latest_bar_date(
            normalize_code(self.config.market.benchmark_code, is_index=True)
        ) or today_cn_str()
        trades_today = self.db.list_trades_on_date(account, target_date)
        codes = list(dict.fromkeys([*(p.code for p in positions), *(t.code for t in trades_today)]))
        primary_bench = normalize_code(self.config.market.benchmark_code, is_index=True)
        bars_map = self.db.get_tail_bars_batch_df([*codes, primary_bench], limit=10)
        latest_prices: dict[str, float] = {}
        for c in codes:
            df = bars_map.get(c)
            if df is not None and not df.empty:
                sub = df[df["trade_date"].astype(str) <= target_date]
                if not sub.empty:
                    latest_prices[c] = float(sub.iloc[-1]["raw_close"])
        prev_raw = self.db.get_previous_signal_report(account=account, before_date=target_date, mode="review")
        prev_rep: DecisionReport | None = None
        if prev_raw:
            try:
                prev_rep = DecisionReport.model_validate(prev_raw)
            except Exception as exc:
                logger.warning(
                    "Previous review report deserialization failed in get_daily_pnl_breakdown for %s before %s: %s",
                    account,
                    target_date,
                    exc,
                )
                prev_rep = None
        return self._build_daily_pnl(
            account=account,
            as_of_date=target_date,
            latest_prices=latest_prices,
            bars_by_code=bars_map,
            bench_dfs={primary_bench: bars_map.get(primary_bench, pd.DataFrame())},
            primary_bench=primary_bench,
            style_weights={},
            prev_report=prev_rep,
        )

    # ---------- One-Click Preclose Order Confirmation ----------

    def _sync_preclose_order_confirmations(
        self,
        *,
        account: str,
        trade_date: str,
        release_id: int,
        orders: list[OrderPlan],
    ) -> None:
        """Sync executable preclose orders into `order_confirmations` and supersede prior releases."""
        self.db.mark_order_confirmations_superseded(
            account,
            trade_date,
            active_release_id=int(release_id),
        )
        trades_today = self.db.list_trades_on_date(account, trade_date)
        filled_shares: dict[tuple[str, OrderSide], int] = {}
        trade_ids: dict[tuple[str, OrderSide], list[int]] = {}
        for tr in trades_today:
            key = (tr.code, tr.side)
            filled_shares[key] = filled_shares.get(key, 0) + int(tr.shares)
            if tr.id is not None:
                trade_ids.setdefault(key, []).append(int(tr.id))

        for order in orders:
            if not order.executable or order.delta_shares == 0 or order.side is None:
                continue
            suggested = abs(int(order.delta_shares))
            existing = self.db.get_order_confirmation(
                account, trade_date, int(release_id), order.code, order.side
            )
            if existing is not None and existing.status == "skipped":
                continue
            confirmed = filled_shares.get((order.code, order.side), 0)
            remaining = max(0, suggested - confirmed)
            if remaining == 0:
                status = "filled"
            elif confirmed > 0:
                status = "partial"
            else:
                status = "pending"
            self.db.upsert_order_confirmation(
                OrderConfirmationRecord(
                    account=account,
                    trade_date=trade_date,
                    release_id=int(release_id),
                    code=order.code,
                    side=order.side,
                    suggested_shares=suggested,
                    confirmed_shares=confirmed,
                    remaining_shares=remaining,
                    status=status,
                    trade_ids=trade_ids.get((order.code, order.side), []),
                )
            )

    def _refresh_order_confirmation_row(
        self,
        *,
        account: str,
        trade_date: str,
        release_id: int,
        code: str,
        side: OrderSide,
        suggested_shares: int | None = None,
    ) -> OrderConfirmationRecord:
        existing = self.db.get_order_confirmation(account, trade_date, int(release_id), code, side)
        trades_today = [
            tr
            for tr in self.db.list_trades_on_date(account, trade_date)
            if tr.code == code and tr.side == side
        ]
        confirmed = sum(int(tr.shares) for tr in trades_today)
        tids = [int(tr.id) for tr in trades_today if tr.id is not None]
        eff_suggested = (
            int(suggested_shares)
            if suggested_shares is not None
            else (existing.suggested_shares if existing is not None else confirmed)
        )
        remaining = max(0, eff_suggested - confirmed)
        if existing is not None and existing.status == "skipped" and confirmed == 0:
            status = "skipped"
            remaining = 0
        elif remaining == 0 and (eff_suggested > 0 or confirmed > 0):
            status = "filled"
        elif confirmed > 0:
            status = "partial"
        else:
            status = "pending"
        rec = OrderConfirmationRecord(
            account=account,
            trade_date=trade_date,
            release_id=int(release_id),
            code=code,
            side=side,
            suggested_shares=eff_suggested,
            confirmed_shares=confirmed,
            remaining_shares=remaining,
            status=status,
            trade_ids=tids,
        )
        self.db.upsert_order_confirmation(rec)
        return rec

    def _get_skipped_order_keys(self, account: str, trade_date: str) -> set[str]:
        raw = self.db.get_meta(f"skipped_orders:{account}:{trade_date}")
        if not raw:
            return set()
        try:
            data = json.loads(raw)
        except ValueError:
            return set()
        return {str(x) for x in data} if isinstance(data, list) else set()

    def mark_preclose_order_skipped(
        self,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        *,
        release_id: int | None = None,
    ) -> None:
        norm = normalize_code(code)
        key = f"{norm}:{side.value}"
        existing = self._get_skipped_order_keys(account, trade_date)
        if key not in existing:
            existing.add(key)
            self.db.set_meta(
                f"skipped_orders:{account}:{trade_date}",
                json.dumps(sorted(existing), ensure_ascii=False),
            )
        eff_rel = int(release_id) if release_id is not None else int(self.release_id or 0)
        cur = self.db.get_order_confirmation(account, trade_date, eff_rel, norm, side)
        self.db.upsert_order_confirmation(
            OrderConfirmationRecord(
                account=account,
                trade_date=trade_date,
                release_id=eff_rel,
                code=norm,
                side=side,
                suggested_shares=cur.suggested_shares if cur is not None else 0,
                confirmed_shares=cur.confirmed_shares if cur is not None else 0,
                remaining_shares=0,
                status="skipped",
                trade_ids=list(cur.trade_ids) if cur is not None else [],
            )
        )

    def get_unconfirmed_preclose_orders(
        self,
        account: str = "live",
        trade_date: str | None = None,
    ) -> tuple[str, list[OrderPlan]]:
        """Return (report_date, unconfirmed executable preclose OrderPlans sorted sells-first)."""
        raw_report = (
            self.db.get_signal_report_for_date(
                account, trade_date, mode="preclose", release_id=self.release_id
            )
            if trade_date
            else self.db.get_latest_signal_report(
                account, mode="preclose", release_id=self.release_id
            )
        )
        if not raw_report:
            return "", []
        try:
            rep = DecisionReport.model_validate(raw_report)
        except Exception as exc:
            logger.warning(
                "Preclose report deserialization failed for %s (%s): %s",
                account,
                trade_date or "latest",
                exc,
            )
            return "", []

        rep_date = rep.as_of_date
        eff_rel = int(rep.release_id or self.release_id or 0)
        filled_by_key: dict[tuple[str, OrderSide], int] = {}
        for tr in self.db.list_trades_on_date(account, rep_date):
            k = (tr.code, tr.side)
            filled_by_key[k] = filled_by_key.get(k, 0) + int(tr.shares)

        conf_map = {
            (c.code, c.side): c
            for c in self.db.list_order_confirmations(account, rep_date, release_id=eff_rel)
        }
        skipped_keys = self._get_skipped_order_keys(account, rep_date)

        pending: list[OrderPlan] = []
        for order in rep.orders:
            if not order.executable or order.delta_shares == 0 or order.side is None:
                continue
            okey = f"{order.code}:{order.side.value}"
            if okey in skipped_keys:
                continue
            conf = conf_map.get((order.code, order.side))
            if conf is not None and conf.status in ("skipped", "superseded", "filled"):
                continue
            suggested = abs(int(order.delta_shares))
            already_filled = filled_by_key.get((order.code, order.side), 0)
            remaining = suggested - already_filled
            if remaining <= 0:
                continue
            if remaining != suggested:
                signed_rem = remaining if order.side == OrderSide.BUY else -remaining
                order = order.model_copy(update={"delta_shares": signed_rem})
            pending.append(order)

        sells = [o for o in pending if o.side == OrderSide.SELL or o.delta_shares < 0]
        buys = [o for o in pending if o not in sells]
        return rep_date, sells + buys

    def confirm_preclose_orders(
        self,
        account: str,
        entries: list[dict[str, Any]],
        trade_date: str | None = None,
    ) -> dict[str, Any]:
        """Confirm or skip suggested preclose orders atomically (executes SELLs before BUYs; rolls back on error)."""
        rep_date, pending_orders = self.get_unconfirmed_preclose_orders(
            account=account,
            trade_date=trade_date,
        )
        eff_date = trade_date or rep_date or today_cn_str()
        eff_rel = int(self.release_id or 0)
        order_map = {(o.code, o.side.value): o for o in pending_orders if o.side is not None}
        protected_codes = {
            it.code for it in self._collect_tracked_items(account=account) if getattr(it, "protected_holding", False)
        }

        # Normalize entries and sort sells before buys so cash proceeds unlock buys.
        normalized: list[dict[str, Any]] = []
        for entry in entries:
            code = normalize_code(str(entry["code"]))
            raw_side = entry.get("side")
            side_enum = raw_side if isinstance(raw_side, OrderSide) else OrderSide(str(raw_side).upper())
            normalized.append(
                {
                    "code": code,
                    "side": side_enum,
                    "skip": bool(entry.get("skip", False)),
                    "shares": entry.get("shares"),
                    "price": entry.get("price"),
                    "custom_fee": entry.get("custom_fee"),
                    "note": str(entry.get("note") or ""),
                    "override_t1": bool(entry.get("override_t1", False)),
                    "idempotency_key": entry.get("idempotency_key"),
                }
            )
        normalized.sort(key=lambda e: 0 if e["side"] == OrderSide.SELL else 1)

        if normalized:
            self._maybe_auto_backup_before_write()

        recorded: list[TradeRecord] = []
        skipped: list[str] = []
        errors: list[str] = []

        class _BatchAbort(Exception):
            pass

        try:
            with self.db.transaction():
                for item in normalized:
                    code = item["code"]
                    side_enum = item["side"]
                    if item["skip"]:
                        self.mark_preclose_order_skipped(
                            account, eff_date, code, side_enum, release_id=eff_rel
                        )
                        skipped.append(f"{code}:{side_enum.value}")
                        continue
                    if side_enum == OrderSide.BUY and code in protected_codes:
                        errors.append(f"{code}: 脱池保护态持仓禁止买入或加仓")
                        raise _BatchAbort()
                    orig = order_map.get((code, side_enum.value))
                    shares = int(item["shares"]) if item["shares"] is not None else (abs(orig.delta_shares) if orig else 0)
                    default_px = (
                        float(orig.suggested_limit_price)
                        if (orig and orig.suggested_limit_price and orig.suggested_limit_price > 0)
                        else (float(orig.ref_price) if orig else 0.0)
                    )
                    price = float(item["price"]) if item["price"] is not None else default_px
                    if shares <= 0 or price <= 0.0:
                        errors.append(f"{code}: 无效股数或成交价")
                        raise _BatchAbort()
                    note = item["note"] or "14:30建议单一键确认"
                    try:
                        rec = self.record_trade(
                            account=account,
                            trade_date=eff_date,
                            code=code,
                            side=side_enum,
                            shares=shares,
                            price=price,
                            custom_fee=item["custom_fee"],
                            note=note,
                            override_t1=item["override_t1"],
                            idempotency_key=item["idempotency_key"],
                            release_id=self.release_id,
                            _skip_auto_backup=True,
                        )
                        recorded.append(rec)
                        self._refresh_order_confirmation_row(
                            account=account,
                            trade_date=eff_date,
                            release_id=eff_rel,
                            code=code,
                            side=side_enum,
                        )
                    except Exception as exc:
                        errors.append(f"{code}: {exc}")
                        raise _BatchAbort() from exc
        except _BatchAbort:
            recorded = []
            skipped = []

        return {
            "trade_date": eff_date,
            "recorded": recorded,
            "skipped": skipped,
            "errors": errors,
        }

    def confirm_trades_batch(
        self,
        account: str,
        trade_date: str,
        entries: list[ConfirmOrderEntry],
        *,
        submission_batch_uuid: str = "",
        expected_active_release_id: int | None = None,
        override_t1: bool = False,
    ) -> ConfirmTradesResponse:
        """Structured P0 batch trade confirmation with release guard, idempotency, and confirmation sync."""
        if expected_active_release_id is not None:
            from astock_quant.storage.releases import ReleaseRepository

            actual = ReleaseRepository(self.db).get_active_release_id()
            if actual is None or int(actual) != int(expected_active_release_id):
                raise ValueError(
                    f"活跃发布版本已变更（期望 release #{expected_active_release_id}，当前 #{actual}），请刷新后重试。"
                )

        eff_rel = int(expected_active_release_id if expected_active_release_id is not None else (self.release_id or 0))
        protected_codes = {
            it.code for it in self._collect_tracked_items(account=account) if getattr(it, "protected_holding", False)
        }
        existing_confs = self.db.list_order_confirmations(account, trade_date, release_id=eff_rel)
        planned_map: dict[tuple[str, OrderSide], int] | None = None
        if existing_confs:
            planned_map = {
                (c.code, c.side): int(c.remaining_shares)
                for c in existing_confs
                if c.status in ("pending", "partial")
            }

        prepared: list[ConfirmOrderEntry] = []
        for entry in entries:
            norm_code = normalize_code(entry.code)
            idemp = (entry.idempotency_key or "").strip() or (
                f"{submission_batch_uuid}:{norm_code}:{entry.side.value}" if submission_batch_uuid else None
            )
            wl = self.db.get_watchlist_item(norm_code)
            pos = self.db.get_position(account, norm_code)
            name = entry.name or (wl.name if wl else (pos.name if pos else norm_code))
            atype = entry.asset_type or (wl.asset_type if wl else (pos.asset_type if pos else detect_asset_type(norm_code)))
            prepared.append(
                entry.model_copy(
                    update={
                        "code": norm_code,
                        "name": name,
                        "asset_type": atype,
                        "idempotency_key": idemp,
                    }
                )
            )

        if prepared:
            self._maybe_auto_backup_before_write()

        with self.db.transaction():
            resp = self.ledger.confirm_trades_batch(
                account=account,
                trade_date=trade_date,
                entries=prepared,
                release_id=eff_rel if eff_rel > 0 else self.release_id,
                planned_shares_map=planned_map,
                protected_codes=protected_codes,
                override_t1=override_t1,
            )
            confs: list[OrderConfirmationRecord] = []
            for entry in prepared:
                confs.append(
                    self._refresh_order_confirmation_row(
                        account=account,
                        trade_date=trade_date,
                        release_id=eff_rel,
                        code=entry.code,
                        side=entry.side,
                    )
                )
        return resp.model_copy(update={"confirmations": confs})

    def run_daily_workflow(
        self,
        slot: str,
        *,
        run_date: str | None = None,
        accounts: list[str] | None = None,
        profile_name: str | None = None,
        notify: bool = True,
        force: bool = False,
    ) -> DailyWorkflowResult:
        """Delegate daily automated preclose/review execution with trading-day gate."""
        from astock_quant.scheduler.daily_runner import run_daily_workflow as _run_daily

        return _run_daily(
            self,
            slot=slot,
            run_date=run_date,
            accounts=accounts,
            profile_name=profile_name,
            notify=notify,
            force=force,
        )

    # ---------- Ledger Convenience ----------

    def _resolve_effective_backup_dir(self) -> Path:
        if self.db.db_path.resolve() == self.config.resolve_db_path().resolve():
            return self.config.resolve_backup_dir()
        return self.db.db_path.parent / "backups"

    def _maybe_auto_backup_before_write(self, *, force: bool = False) -> None:
        if not force and not getattr(self.config.database, "auto_backup_enabled", True):
            return
        today = today_cn_str()
        if not force and self.db.get_meta("last_auto_backup_date") == today:
            return
        try:
            self.db.create_ledger_backup(
                self._resolve_effective_backup_dir(),
                keep_count=self.config.database.backup_keep_count,
            )
            self.db.set_meta("last_auto_backup_date", today)
        except Exception as exc:
            logger.warning("Auto-backup before write failed: %s", exc)

    def import_position(
        self,
        account: str,
        code: str,
        name: str,
        asset_type: AssetType,
        shares: int,
        avg_cost: float,
        entry_date: str,
        set_cash: float | None = None,
        entry_atr: float = 0.0,
        peak_price: float | None = None,
        available_shares: int | None = None,
    ) -> Position:
        """Import/override a position through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        return self.ledger.import_position(
            account=account,
            code=code,
            name=name,
            asset_type=asset_type,
            shares=shares,
            avg_cost=avg_cost,
            entry_date=entry_date,
            set_cash=set_cash,
            entry_atr=entry_atr,
            peak_price=peak_price,
            available_shares=available_shares,
        )

    def adjust_cash(
        self,
        account: str,
        new_cash: float,
        new_initial_capital: float | None = None,
    ) -> None:
        """Adjust account cash through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.adjust_cash(
            account=account,
            new_cash=new_cash,
            new_initial_capital=new_initial_capital,
        )

    def reset_account(
        self,
        account: str,
        initial_capital: float | None = None,
    ) -> None:
        """Reset an account with forced immediate pre-write backup ignoring same-day cooldown (R3-5)."""
        self._maybe_auto_backup_before_write(force=True)
        self.ledger.reset_account(account=account, initial_capital=initial_capital)

    def update_account_fees(self, account: str, fees: FeeConfig) -> None:
        """Update account fee configuration through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.update_account_fees(account, fees)

    def get_account_summary(self, account: str = "paper") -> AccountSummary:
        positions = self.db.list_positions(account)
        prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.get_account_summary(account, prices)

    def record_cash_flow(
        self,
        account: str,
        flow_date: str,
        amount: float,
        note: str = "",
    ) -> CashFlowRecord:
        self._maybe_auto_backup_before_write()
        positions = self.db.list_positions(account)
        latest_prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.record_cash_flow(
            account=account,
            flow_date=flow_date,
            amount=amount,
            latest_prices=latest_prices,
            note=note,
        )

    def _compute_cooldown_until(self, trade_date: str, cooldown_days: int) -> str:
        days = max(1, int(cooldown_days))
        future_dates = self.db.list_trading_dates(start_date=trade_date)
        later = [d for d in future_dates if d > trade_date]
        if len(later) >= days:
            return later[days - 1]

        base_str = later[-1] if later else trade_date
        remaining = days - len(later)
        try:
            dt = date.fromisoformat(str(base_str)[:10])
        except ValueError:
            return str(trade_date)
        steps = 0
        while steps < remaining:
            dt += timedelta(days=1)
            if dt.weekday() < 5:
                steps += 1
        return dt.isoformat()

    def _is_hard_stop_sell(
        self,
        norm_code: str,
        trade_date: str,
        sell_price: float,
        pos: Position | None,
        note: str,
    ) -> bool:
        upper_note = str(note or "").upper()
        if "硬止损" in str(note or "") or "HARD_STOP" in upper_note:
            return True
        if pos is None or pos.avg_cost <= 0.0:
            return False

        eff_config = self.config.resolve_effective_config()
        profile = eff_config.active_risk_profile
        eff_entry_atr = float(pos.entry_atr) if pos.entry_atr > 0.0 else 0.0
        if eff_entry_atr <= 0.0:
            df = self.get_symbol_bars(norm_code, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                eff_entry_atr = max(0.0, float(df.iloc[-1]["atr_raw"]))
        entry_atr_pct = (eff_entry_atr / pos.avg_cost) if eff_entry_atr > 0.0 else 0.0
        if entry_atr_pct > 0.0:
            hard_min = float(getattr(profile, "hard_stop_min_pct", 0.04))
            hard_dist = min(
                float(profile.hard_stop_pct),
                max(hard_min, float(profile.hard_stop_atr_mult) * entry_atr_pct),
            )
        else:
            hard_dist = float(profile.hard_stop_pct)
        hard_stop_price = round(max(0.001, pos.avg_cost * (1.0 - hard_dist)), 4)
        return float(sell_price) <= hard_stop_price + 1e-9

    def record_trade(
        self,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        shares: int,
        price: float,
        name: str = "",
        entry_atr: float = 0.0,
        custom_fee: float | None = None,
        note: str = "",
        override_t1: bool = False,
        *,
        idempotency_key: str | None = None,
        release_id: int | None = None,
        _skip_auto_backup: bool = False,
    ) -> TradeRecord:
        if not _skip_auto_backup:
            self._maybe_auto_backup_before_write()
        eff_config = self.config.resolve_effective_config()
        norm = normalize_code(code)
        wl = self.db.get_watchlist_item(norm)
        pos = self.db.get_position(account, norm)
        resolved_name = name or (wl.name if wl else (pos.name if pos else norm))
        atype = wl.asset_type if wl else (pos.asset_type if pos else detect_asset_type(norm))
        if entry_atr <= 0 and side == OrderSide.BUY:
            df = self.get_symbol_bars(norm, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                entry_atr = float(df.iloc[-1]["atr_raw"])
        cooldown_days = int(getattr(eff_config.strategy, "stop_loss_cooldown_days", 0))
        is_hard_stop = (
            side == OrderSide.SELL
            and cooldown_days > 0
            and self._is_hard_stop_sell(norm, trade_date, price, pos, note)
        )
        cooldown_until = self._compute_cooldown_until(trade_date, cooldown_days) if is_hard_stop else ""
        eff_release_id = release_id if release_id is not None else self.release_id
        with self.db.transaction():
            trade_rec = self.ledger.record_trade(
                account=account,
                trade_date=trade_date,
                code=norm,
                name=resolved_name,
                asset_type=atype,
                side=side,
                shares=shares,
                price=price,
                entry_atr=entry_atr,
                custom_fee=custom_fee,
                note=note,
                override_t1=override_t1,
                idempotency_key=idempotency_key,
                release_id=eff_release_id,
            )
            if is_hard_stop:
                self.db.upsert_stop_loss_cooldown(
                    StopLossCooldown(
                        account=account,
                        code=norm,
                        trigger_date=trade_date,
                        cooldown_until=cooldown_until,
                        reason=note or f"硬止损卖出触发 {cooldown_days} 交易日冷却",
                    )
                )
        return trade_rec

    # ---------- Backtest & Factor Lab ----------

    def _load_backtest_inputs(
        self,
        *,
        codes: list[str] | None,
        account_for_fees: str,
        initial_capital: float | None,
        empty_error_msg: str = "自选池为空，无法运行回测。",
    ) -> tuple[
        list[WatchlistItem],
        dict[str, pd.DataFrame],
        pd.DataFrame,
        dict[str, pd.DataFrame],
        dict[str, dict[str, CorporateAction]],
        dict[str, InstrumentMeta],
        FeeConfig,
        float,
    ]:
        items = self.list_watchlist(enabled_only=True)
        if codes:
            wanted = {normalize_code(c) for c in codes}
            items = [i for i in items if i.code in wanted]
        if not items:
            raise ValueError(empty_error_msg)

        primary_bench, bench_codes = self._collect_benchmark_codes(items)
        item_codes = [it.code for it in items]
        all_bars = self.db.get_bars_batch_df([*bench_codes, *item_codes])
        style_benchmark_dfs = {bc: all_bars.get(bc, pd.DataFrame()) for bc in bench_codes}
        bench_df = style_benchmark_dfs.get(primary_bench, pd.DataFrame())
        bars_by_code = {it.code: all_bars.get(it.code, pd.DataFrame()) for it in items}
        ca_batch = self.db.list_corporate_actions_batch(item_codes)
        corporate_actions_by_code = {
            item.code: (
                {a.ex_date: a for a in ca_batch[item.code]}
                if ca_batch.get(item.code)
                else self._get_merged_corporate_actions(item.code, bars_by_code[item.code])
            )
            for item in items
        }
        instruments_by_code = self.db.get_instruments_batch(item_codes)
        fee_cfg: FeeConfig = self.ledger.get_account_fees(account_for_fees)
        capital = (
            float(initial_capital)
            if initial_capital is not None
            else self.config.get_account_config(account_for_fees).initial_capital
        )
        return (
            items,
            bars_by_code,
            bench_df,
            style_benchmark_dfs,
            corporate_actions_by_code,
            instruments_by_code,
            fee_cfg,
            capital,
        )

    def _load_pit_snapshots(
        self,
        *,
        use_pit_snapshots: bool = True,
        end_date: str | None = None,
    ) -> dict[str, dict[str, Any]] | None:
        if not use_pit_snapshots:
            return None
        snaps = self.db.list_universe_snapshots_range(end_date=end_date)
        return snaps or None

    def _prepare_backtest_context(
        self,
        *,
        start_date: str | None,
        end_date: str | None,
        initial_capital: float | None,
        profile_name: str | None,
        account_for_fees: str,
        codes: list[str] | None,
        use_pit_snapshots: bool,
        empty_error_msg: str = "自选池为空，无法运行回测。",
    ) -> dict[str, Any]:
        (
            items,
            bars_by_code,
            bench_df,
            style_benchmark_dfs,
            corporate_actions_by_code,
            instruments_by_code,
            fee_cfg,
            capital,
        ) = self._load_backtest_inputs(
            codes=codes,
            account_for_fees=account_for_fees,
            initial_capital=initial_capital,
            empty_error_msg=empty_error_msg,
        )
        pit_snaps = self._load_pit_snapshots(use_pit_snapshots=use_pit_snapshots, end_date=end_date)
        return {
            "items": items,
            "bars_by_code": bars_by_code,
            "benchmark_df": bench_df,
            "start_date": start_date or self.config.backtest.default_start_date,
            "end_date": end_date,
            "initial_capital": capital,
            "profile_name": profile_name or self.config.strategy.active_profile,
            "fee_config": fee_cfg,
            "style_benchmark_dfs": style_benchmark_dfs,
            "corporate_actions_by_code": corporate_actions_by_code,
            "instruments_by_code": instruments_by_code,
            "pit_snapshots": pit_snaps,
        }

    def _make_backtest_engine(self) -> Any:
        from astock_quant.backtest.engine import BacktestEngine

        status_history = self.db.list_security_status_history() or None
        ds_hash = str(self.db.compute_current_data_version().get("dataset_hash") or "") or None
        return BacktestEngine(
            self.config,
            security_status_history=status_history,
            dataset_hash=ds_hash,
        )

    def run_backtest(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "close",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> BacktestResult:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
        )
        return self._make_backtest_engine().run(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_scoring_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "close",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> tuple[BacktestResult, BacktestResult]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
        )
        return self._make_backtest_engine().compare_scoring_modes(
            **ctx,
            fill_mode=fill_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_fill_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> tuple[BacktestResult, BacktestResult]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
        )
        return self._make_backtest_engine().compare_fill_modes(
            **ctx,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def compare_execution_modes(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        use_pit_snapshots: bool = True,
    ) -> ExecutionGapComparison:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            empty_error_msg="自选池为空，无法运行执行差距对照。",
        )
        return self._make_backtest_engine().compare_execution_modes(
            **ctx,
            scoring_mode=scoring_mode,
        )

    def run_walk_forward(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        train_days: int = 252,
        test_days: int = 126,
        step_days: int = 126,
        window_mode: str = "expanding",
        initial_capital: float | None = None,
        fill_mode: str = "close",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        codes: list[str] | None = None,
        scoring_mode: str | None = None,
        enable_intraday_stop: bool | None = None,
        use_pit_snapshots: bool = True,
    ) -> WalkForwardResult:
        from astock_quant.research.validation import run_walk_forward_validation

        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            empty_error_msg="自选池为空，无法运行 Walk-Forward 滚动验证。",
        )
        return run_walk_forward_validation(
            **ctx,
            config=self.config,
            train_days=train_days,
            test_days=test_days,
            step_days=step_days,
            window_mode=window_mode,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
            enable_intraday_stop=enable_intraday_stop,
        )

    def run_sensitivity_check(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float | None = None,
        fill_mode: str = "close",
        profile_name: str | None = None,
        account_for_fees: str = "paper",
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        use_pit_snapshots: bool = True,
    ) -> list[dict[str, Any]]:
        ctx = self._prepare_backtest_context(
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            profile_name=profile_name,
            account_for_fees=account_for_fees,
            codes=codes,
            use_pit_snapshots=use_pit_snapshots,
            empty_error_msg="自选池为空，无法运行参数敏感性检查。",
        )
        return self._make_backtest_engine().run_parameter_sensitivity(
            **ctx,
            fill_mode=fill_mode,
            scoring_mode=scoring_mode,
        )

    def run_factor_lab(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
        scoring_mode: str | None = None,
        codes: list[str] | None = None,
        account_for_fees: str = "paper",
        top_k: int | None = None,
        include_zoo: bool = False,
    ) -> FactorLabResult:
        items = self.list_watchlist(enabled_only=True)
        if codes:
            wanted = {normalize_code(c) for c in codes}
            items = [i for i in items if i.code in wanted]
        if not items:
            raise ValueError("自选池为空，无法运行因子检验。")

        _, bench_codes = self._collect_benchmark_codes(items)
        item_codes = [it.code for it in items]
        all_bars = self.db.get_bars_batch_df([*bench_codes, *item_codes])
        benchmark_dfs = {bc: all_bars.get(bc, pd.DataFrame()) for bc in bench_codes}
        bars_by_code = {it.code: all_bars.get(it.code, pd.DataFrame()) for it in items}
        instruments_by_code = self.db.get_instruments_batch(item_codes)
        fee_cfg = self.ledger.get_account_fees(account_for_fees)
        return run_factor_research(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_dfs=benchmark_dfs,
            config=self.config,
            start_date=start_date or self.config.backtest.default_start_date,
            end_date=end_date,
            scoring_mode=scoring_mode or self.config.strategy.scoring_mode,
            instruments_by_code=instruments_by_code,
            fee_config=fee_cfg,
            top_k=top_k,
            include_zoo=include_zoo,
        )

    def save_experiment(
        self,
        res: BacktestResult,
        *,
        tag: str = "",
        split_type: str = "full",
        notes: str = "",
    ) -> ExperimentRecord:
        cur_ver = self.db.compute_current_data_version()
        ds_hash = str(cur_ver.get("dataset_hash") or "")
        eff_tag = tag.strip() or format_experiment_tag("bt", ds_hash, res.scoring_mode, res.fill_mode)
        trial_count = self.db.count_experiments(dataset_hash=ds_hash) + 1
        data_ver = self.db.save_data_version({"experiment_tag": eff_tag, "split_type": split_type})
        rec = build_experiment_record(
            res=res,
            config=self.config,
            tag=eff_tag,
            split_type=split_type,
            trial_count=trial_count,
            notes=notes,
            data_version=data_ver,
        )
        return self.db.save_experiment(rec)

    def save_walk_forward_experiment(
        self,
        wf: WalkForwardResult,
        *,
        tag: str = "",
        notes: str = "",
    ) -> ExperimentRecord:
        """Persist stitched OOS walk-forward metrics + DSR as a `walk_forward` experiment."""
        from astock_quant.research.experiments import build_walk_forward_experiment_record

        cur_ver = self.db.compute_current_data_version()
        ds_hash = str(cur_ver.get("dataset_hash") or "")
        eff_tag = tag.strip() or format_experiment_tag("wf", ds_hash, wf.scoring_mode, wf.fill_mode)
        trial_count = self.db.count_experiments(dataset_hash=ds_hash) + 1
        data_ver = self.db.save_data_version({"experiment_tag": eff_tag, "split_type": "walk_forward"})
        rec = build_walk_forward_experiment_record(
            wf=wf,
            config=self.config,
            tag=eff_tag,
            trial_count=trial_count,
            notes=notes,
            data_version=data_ver,
        )
        return self.db.save_experiment(rec)

    def list_experiments(
        self,
        limit: int = 50,
        split_type: str | None = None,
        dataset_hash: str | None = None,
        current_dataset_only: bool = False,
    ) -> list[ExperimentRecord]:
        eff_hash = dataset_hash
        if current_dataset_only and eff_hash is None:
            eff_hash = str(self.db.compute_current_data_version().get("dataset_hash") or "") or None
        return self.db.list_experiments(limit=limit, split_type=split_type, dataset_hash=eff_hash)

    def delete_experiment(self, exp_id: int) -> bool:
        return self.db.delete_experiment(exp_id)

    # ---------- Storage Maintenance & Data Quality ----------

    def audit_data_quality(self, codes: list[str] | None = None) -> DataQualityReport:
        bench = normalize_code(self.config.market.benchmark_code, is_index=True)
        return audit_database_quality(self.db, codes=codes, benchmark_code=bench)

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
        pipeline = DecisionPipeline.from_config(eff_config)
        resolved_profile = self.resolve_profile_name(profile_name)
        profile = eff_config.profiles.get(resolved_profile, eff_config.active_risk_profile)
        bench_code = self._resolve_item_benchmark(selected_item)
        bench_df = self.market_data.get_bars(bench_code)
        if bench_df.empty:
            bench_code = normalize_code(eff_config.market.benchmark_code, is_index=True)
            bench_df = self.market_data.get_bars(bench_code)
        regime = pipeline.evaluate_regime(bench_df, profile, benchmark_code=bench_code)

        summary = self.get_account_summary(account)
        pos = next((p for p in summary.positions if p.code == selected_item.code), None)

        all_codes = list(dict.fromkeys([it.code for it in items] + [selected_item.code]))
        tail_limit = max(220, int(getattr(eff_config.strategy, "preclose_tail_bars", 260)))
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
            compute_triggers=True,
            scoring_mode=eff_config.strategy.scoring_mode,
            cross_section_bars=cross_bars,
            cross_section_items=items,
            instruments_by_code=inst_map,
        )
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

    def audit_preclose_readiness(self, reference_date: str | None = None) -> DataQualityReport:
        bench = normalize_code(self.config.market.benchmark_code, is_index=True)
        eff_ref = (reference_date or today_cn_str())[:10]
        return audit_preclose_readiness(self.db, reference_date=eff_ref, benchmark_code=bench)

    def backfill_storage(self, fetch_provider_ca: bool = False) -> dict[str, Any]:
        return self.market_data.backfill_corporate_actions(fetch_provider=fetch_provider_ca)

    def backup_database(self, dest_path: Path | str | None = None) -> Path:
        if dest_path is not None:
            return self.db.backup_to(dest_path)
        return self.db.create_rolling_backup(
            self._resolve_effective_backup_dir(),
            keep_count=self.config.database.backup_keep_count,
        )

    def prune_old_signal_reports(
        self,
        keep_days: int = 90,
        reference_date: str | None = None,
    ) -> int:
        return self.db.prune_old_signal_reports(
            keep_days=keep_days,
            reference_date=reference_date,
        )

    def export_bars_parquet(
        self,
        dest_dir: Path | str,
        codes: list[str] | None = None,
        per_symbol: bool = False,
    ) -> dict[str, str]:
        norm_codes = [normalize_code(c) for c in codes] if codes else None
        return self.db.export_bars_to_parquet(
            dest_dir=dest_dir,
            codes=norm_codes,
            per_symbol=per_symbol,
        )

    def export_data_snapshot(
        self,
        dest_dir: Path | str,
        *,
        as_of_date: str | None = None,
        codes: list[str] | None = None,
        per_symbol: bool = False,
    ) -> dict[str, Any]:
        norm_codes = [normalize_code(c) for c in codes] if codes else None
        return self.db.export_data_snapshot(
            dest_dir=dest_dir,
            as_of_date=as_of_date,
            codes=norm_codes,
            per_symbol=per_symbol,
        )

    def restore_database(self, backup_path: Path | str) -> dict[str, Any]:
        """Verify backup integrity, save a pre-restore copy, and restore SQLite DB (R2-2)."""
        from astock_quant.storage.maintenance import restore_database_from_backup

        return restore_database_from_backup(
            self.db.db_path,
            backup_path,
            safety_backup_dir=self._resolve_effective_backup_dir(),
        )

    def prune_database(
        self,
        *,
        keep_signal_days: int = 90,
        keep_intraday_days: int = 30,
        reference_date: str | None = None,
    ) -> dict[str, int]:
        """Prune expired rows from daily_signals and intraday_snapshots (R2-2)."""
        from astock_quant.storage.maintenance import prune_ephemeral_tables

        return prune_ephemeral_tables(
            self.db.db_path,
            keep_signal_days=keep_signal_days,
            keep_intraday_days=keep_intraday_days,
            reference_date=reference_date,
        )

    def vacuum_database(self) -> dict[str, Any]:
        """Checkpoint WAL and run VACUUM + ANALYZE on SQLite DB (R2-2)."""
        from astock_quant.storage.maintenance import vacuum_sqlite_database

        return vacuum_sqlite_database(self.db.db_path)

    def check_database_health(self) -> dict[str, Any]:
        """Run lightweight health check on SQLite DB, schema, and core tables (R2-2)."""
        from astock_quant.storage.maintenance import verify_sqlite_file

        ok, check_msg = verify_sqlite_file(self.db.db_path, full_check=False)
        db_size = self.db.db_path.stat().st_size if self.db.db_path.exists() else 0
        wal_path = Path(f"{self.db.db_path}-wal")
        wal_size = wal_path.stat().st_size if wal_path.exists() else 0
        stats = self.db.get_table_stats()
        return {
            "db_path": str(self.db.db_path),
            "quick_check_ok": ok,
            "quick_check": check_msg,
            "schema_version": self.db.get_schema_version(),
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latest_trading_date": self.db.get_latest_trading_date() or "",
            "table_stats": stats,
        }

    def skip_preclose_order(
        self,
        *,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        expected_active_release_id: int | None = None,
        reason: str = "",
    ) -> OrderConfirmationRecord:
        """Idempotently mark an actionable preclose order as skipped with release version guard."""
        from astock_quant.storage.releases import ReleaseRepository, RevisionConflictError

        if expected_active_release_id is not None:
            actual = ReleaseRepository(self.db).get_active_release_id()
            if actual is None or int(actual) != int(expected_active_release_id):
                raise RevisionConflictError(
                    f"活跃发布版本已变更（期望 release #{expected_active_release_id}，当前 #{actual}），请刷新后重试。"
                )

        norm = normalize_code(code)
        eff_rel = int(
            expected_active_release_id
            if expected_active_release_id is not None
            else (self.release_id or 0)
        )
        with self.db.transaction():
            self.mark_preclose_order_skipped(
                account=account,
                trade_date=trade_date,
                code=norm,
                side=side,
                release_id=eff_rel,
            )
        rec = self.db.get_order_confirmation(account, trade_date, eff_rel, norm, side)
        if rec is None:
            rec = OrderConfirmationRecord(
                account=account,
                trade_date=trade_date,
                release_id=eff_rel,
                code=norm,
                side=side,
                suggested_shares=0,
                confirmed_shares=0,
                remaining_shares=0,
                status="skipped",
                trade_ids=[],
            )
        return rec

    # ---------- Front-Desk Slim DTO Projections ----------

    def build_front_decision_dto(
        self,
        report: DecisionReport,
        *,
        top_n: int = 15,
    ) -> FrontDecisionDTO:
        """Project a full DecisionReport into a slim FrontDecisionDTO for front-desk consumption."""
        from astock_quant.storage.releases import ReleaseRepository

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
        pos_codes = {p.code for p in report.summary.positions if p.total_shares > 0}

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
            actionable.append(
                {
                    **o.model_dump(),
                    "suggested_shares": suggested,
                    "confirmed_shares": confirmed,
                    "remaining_shares": remaining,
                    "status": status,
                    "protected_holding": o.code in protected_codes,
                }
            )
        # Sells before buys for clear operator execution sequence
        actionable.sort(key=lambda x: (0 if x.get("side") == "SELL" else 1, -float(x.get("score", 0.0))))

        holdings = [
            {
                **p.model_dump(),
                "protected_holding": p.code in protected_codes,
                "signal_action": sig_map[p.code].action.value if p.code in sig_map else "",
                "signal_score": sig_map[p.code].score if p.code in sig_map else 0.0,
                "hard_stop_price": sig_map[p.code].risk.hard_stop_price if p.code in sig_map else None,
                "trailing_stop_price": sig_map[p.code].risk.trailing_stop_price if p.code in sig_map else None,
            }
            for p in report.summary.positions
        ]
        ranked = sorted(
            [s for s in report.signals if s.code not in pos_codes and s.code not in protected_codes],
            key=lambda s: (-s.score, s.code),
        )[: max(1, int(top_n))]
        top_candidates = [
            {
                "code": s.code,
                "name": s.name,
                "asset_type": s.asset_type.value,
                "action": s.action.value,
                "score": s.score,
                "price": s.price,
                "change_pct": s.change_pct,
                "reasons": list(s.breakdown.reasons[:3]),
            }
            for s in ranked
        ]

        return FrontDecisionDTO(
            account=report.account,
            mode=report.mode,
            profile_name=report.profile_name,
            release_id=report.release_id,
            version_tag=report.version_tag,
            content_hash=report.content_hash,
            has_newer_release=has_newer,
            as_of_date=report.as_of_date,
            generated_at=report.generated_at,
            age_seconds=age_sec,
            is_intraday_preview=report.is_intraday_preview,
            account_summary=report.summary.model_dump(exclude={"positions"}),
            market_regime=report.regime.model_dump(),
            dd_guard=report.drawdown_guard.model_dump() if report.drawdown_guard else None,
            pending_corporate_actions=list(report.pending_corporate_actions),
            actionable_orders=actionable,
            holdings=holdings,
            top_candidates=top_candidates,
            review_delta=report.review_delta.model_dump() if report.review_delta else None,
            daily_pnl_breakdown=report.daily_pnl.model_dump() if report.daily_pnl else None,
            conditional_orders=list(report.conditional_orders),
        )

    def get_symbol_diagnostics_dto(
        self,
        code: str,
        *,
        account: str = "paper",
        profile_name: str | None = None,
    ) -> FrontSymbolDetailDTO | None:
        """Return on-demand per-symbol diagnostics DTO for front-desk detail drawer."""
        norm = normalize_code(code)
        _, sig, _ = self.diagnose_symbol(norm, account=account, profile_name=profile_name)
        if sig is None:
            return None
        protected_codes = {
            it.code for it in self._collect_tracked_items(account=account) if getattr(it, "protected_holding", False)
        }
        return FrontSymbolDetailDTO(
            code=sig.code,
            name=sig.name,
            asset_type=sig.asset_type,
            action=sig.action,
            score=sig.score,
            price=sig.price,
            change_pct=sig.change_pct,
            protected_holding=sig.code in protected_codes,
            hard_stop_price=sig.risk.hard_stop_price,
            trailing_stop_price=sig.risk.trailing_stop_price,
            next_buy_trigger_price=sig.next_buy_trigger_price,
            next_sell_trigger_price=sig.next_sell_trigger_price,
            component_scores=dict(sig.breakdown.component_scores),
            reasons=list(sig.breakdown.reasons),
            block_reasons=list(sig.risk.block_reasons),
            warnings=list(sig.risk.warnings),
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
        for _, row in sliced.iterrows():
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
