"""决策生成（盘后复盘 / 尾盘确认）、缓存指纹、除权处理与每日工作流服务。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from bisect import bisect_right
from typing import Any

import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.core.time_utils import now_cn_iso, today_cn_str
from astock_quant.data.corporate_actions import (
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.symbol import (
    compute_style_weights,
    default_style_benchmark,
    infer_price_tick,
    normalize_code,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CorporateAction,
    DailyPnlBreakdown,
    DailyWorkflowResult,
    DecisionReport,
    FactorBreakdown,
    HistoryFreshnessResult,
    InstrumentMeta,
    MarketRegime,
    Position,
    RealtimeQuote,
    ReviewDeltaSummary,
    SignalAction,
    SignalResult,
    StopLossCooldown,
    WatchlistItem,
)
from astock_quant.notify.webhook import format_decision_markdown, send_webhook
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.conditional_orders import build_conditional_orders
from astock_quant.portfolio.risk_model import (
    build_portfolio_risk_snapshot,
    compute_return_correlation_matrix,
    compute_shrunk_covariance_matrix,
    evaluate_drawdown_guard,
    resolve_local_cov_top_k,
)
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.strategy.rebalance import (
    resolve_rebalance_day_live,
    should_trigger_right_side_refill,
)
from astock_quant.strategy.regime import compute_market_breadth_series
from astock_quant.strategy.scorer import build_signal_result

logger = logging.getLogger(__name__)


class DecisionServiceMixin:
    """Decision pipeline orchestration, caching, corporate actions, and daily workflow."""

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

    def list_pending_corporate_actions(
        self,
        account: str,
        as_of_date: str | None = None,
    ) -> list[CorporateAction]:
        """List unapplied corporate actions affecting current open positions up to `as_of_date`."""
        positions = self.list_positions(account)
        applied = self.db.list_applied_corporate_actions(account)
        eff_date = (as_of_date or today_cn_str())[:10]
        pending: list[CorporateAction] = []
        for pos in positions:
            if pos.total_shares <= 0:
                continue
            merged = self._get_merged_corporate_actions(pos.code)
            for ex_date, act in sorted(merged.items()):
                if pos.entry_date < ex_date <= eff_date and (pos.code, ex_date) not in applied:
                    pending.append(act)
        return pending

    def apply_pending_corporate_action(
        self,
        account: str,
        code: str,
        ex_date: str,
    ) -> Position | None:
        """Apply a pending corporate action to a paper position and mark it applied."""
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
        bootstrap_strategies()
        configured_tail = int(getattr(eff_config.strategy, "preclose_tail_bars", 160))
        min_bars_floor = int(eff_config.strategy.min_history_bars) + 60
        model_required_bars = ALPHA_MODEL_REGISTRY.required_history_bars(
            eff_config.strategy.scoring_mode,
            eff_config,
        )
        asym_floor = 260 if bool(getattr(eff_config.strategy, "enable_asymmetric_regime", False)) else 0
        tail_limit = (
            max(min_bars_floor, configured_tail, model_required_bars, asym_floor)
            if mode == "preclose"
            else max(200, min_bars_floor, configured_tail, model_required_bars, asym_floor)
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
        day_b20_chg5: float | None = None
        if not breadth_df.empty:
            b_row = breadth_df.loc[as_of_date] if as_of_date in breadth_df.index else breadth_df.iloc[-1]
            if pd.notna(b_row.get("breadth_ma20")):
                day_b20 = float(b_row["breadth_ma20"])
            if pd.notna(b_row.get("breadth_ma60")):
                day_b60 = float(b_row["breadth_ma60"])
            if pd.notna(b_row.get("breadth_ma20_chg5")):
                day_b20_chg5 = float(b_row["breadth_ma20_chg5"])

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
        pit_fin_rows: list[dict[str, object]] | None = None
        need_pit_fin = (
            float(getattr(eff_config.strategy.weights, "fundamental_quality", 0.0)) > 0.0
            or bool(getattr(eff_config.universe, "use_float_mv_neutralize", False))
            or eff_config.strategy.scoring_mode == "alpha_ml"
            or bool(getattr(eff_config.strategy, "enable_pit_financial_risk_mask", False))
        )
        if need_pit_fin and hasattr(self.db, "list_pit_financials"):
            loaded_pit = self.db.list_pit_financials(codes=[it.code for it in scoring_items])
            if loaded_pit:
                pit_fin_rows = loaded_pit
        earnings_fc_rows: list[dict[str, object]] | None = None
        active_fac_map = getattr(eff_config.strategy, "active_factors", None) or {}
        need_ef = any(
            "earnings_surprise_pos" in (facs or [])
            for facs in active_fac_map.values()
        )
        if need_ef and hasattr(self.db, "list_pit_earnings_forecasts"):
            loaded_ef = self.db.list_pit_earnings_forecasts(
                codes=[it.code for it in scoring_items],
                end_announce_date=as_of_date,
            )
            if loaded_ef:
                earnings_fc_rows = loaded_ef
        ca_lists_for_score = (
            {c: list(m.values()) for c, m in merged_actions_by_code.items() if m}
            if pit_fin_rows
            else None
        )
        # Kernel Zero-Intrusion (G5): protected_holding items are excluded from cross-sectional scoring
        # so they never contaminate universe z-scores/rankings, while still evaluated for exits/stops.
        ind_history = self.db.list_industry_history(
            codes=[it.code for it in scoring_items],
            end_date=as_of_date,
        ) or None
        cross_breakdowns = pipeline.score_cross_section(
            items=scoring_items,
            bars_by_code=bars_by_code,
            as_of_date=as_of_date,
            benchmark_df=bench_dfs.get(primary_bench),
            instruments_by_code=instruments_map,
            scoring_mode=eff_config.strategy.scoring_mode,
            security_status_history=sec_status_history,
            dataset_hash=ds_hash,
            pit_financials=pit_fin_rows,
            corporate_actions_by_code=ca_lists_for_score,
            earnings_forecasts=earnings_fc_rows,
            industry_history=ind_history,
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
            "day_b20_chg5": day_b20_chg5,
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
        force_rebalance: bool = False,
        progress_cb: Any = None,
        allow_degraded_data: bool = False,
        _market_context: dict[str, Any] | None = None,
    ) -> DecisionReport:
        if mode not in ("review", "preclose"):
            raise ValueError(f"Unsupported decision mode: {mode!r}")

        if self.strategy_key == "etf_rotation" or self.config.strategy.scoring_mode == "etf_rotation":
            from astock_quant.strategy.plugin import get_strategy_plugin

            return get_strategy_plugin("etf_rotation").generate_decision(
                self,
                account=account,
                mode=mode,
                profile_name=profile_name,
                save_report=save_report,
                update_nav=update_nav,
                notify=notify,
                auto_sync=auto_sync,
                auto_sync_stale=auto_sync_stale,
                prefetched_quotes=prefetched_quotes,
                record_snapshots=record_snapshots,
                reference_date=reference_date,
                force_data_gate=force_data_gate,
                force_rebalance=force_rebalance,
                progress_cb=progress_cb,
            )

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
        day_b20_chg5: float | None = ctx.get("day_b20_chg5")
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
            breadth_ma20_chg5=day_b20_chg5,
            enable_continuous=bool(getattr(eff_config.strategy, "enable_continuous_regime", True)),
        )
        regime = regime.model_copy(update={"is_rebalance_day": is_rebal_day})
        early_refill_triggered = False
        if (
            bool(getattr(eff_config.strategy, "enable_right_side_early_refill", False))
            and not is_rebal_day
            and bench_dfs
        ):
            prev_bench_dfs = {
                k: v.iloc[:-5]
                for k, v in bench_dfs.items()
                if v is not None and len(v) > 5
            }
            if primary_bench in prev_bench_dfs:
                prev_reg, _ = pipeline.evaluate_style_regimes(
                    benchmark_dfs=prev_bench_dfs,
                    profile=effective_profile,
                    primary_benchmark=primary_bench,
                    style_weights=style_weights or None,
                    enable_continuous=bool(getattr(eff_config.strategy, "enable_continuous_regime", True)),
                )
                item_use_map = {it.code: bool(it.use_market_regime) for it in items}
                held_eq_w = (
                    sum(
                        p.market_value
                        for p in summary.positions
                        if item_use_map.get(p.code, True)
                    ) / float(summary.total_equity)
                    if float(summary.total_equity) > 0.0
                    else 0.0
                )
                early_refill_triggered = should_trigger_right_side_refill(
                    enabled=True,
                    is_rebalance_day=is_rebal_day,
                    current_regime_score=float(regime.continuous_score),
                    prev_5d_regime_score=float(prev_reg.continuous_score),
                    target_equity_exposure=float(regime.max_total_exposure),
                    held_equity_weight=held_eq_w,
                    is_crash=(regime.regime == MarketRegime.CRASH),
                    drawdown_halted=bool(drawdown_guard is not None and drawdown_guard.halt_new_buys),
                    min_score_jump=float(getattr(eff_config.strategy, "right_side_refill_min_score_jump", 0.25)),
                    min_gap=float(getattr(eff_config.strategy, "right_side_refill_min_gap", 0.20)),
                )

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

        # P1: Batch-load local SQLite event risk tables once (zero network calls on 14:30 path)
        event_future_tds = self.db.list_trading_dates(start_date=as_of_date)
        unlocks_by_code: dict[str, list[Any]] = {}
        forecasts_by_code: dict[str, list[Any]] = {}
        tracked_codes = [it.code for it in items]
        if getattr(eff_config.strategy, "enable_unlock_event_guard", True) and hasattr(
            self.db, "list_upcoming_unlocks"
        ):
            from datetime import date, timedelta

            lookahead_tds = max(1, int(getattr(eff_config.strategy, "unlock_lookahead_trading_days", 15)))
            future_only = [d for d in event_future_tds if d > as_of_date]
            if len(future_only) >= lookahead_tds:
                unlock_end = future_only[lookahead_tds - 1]
            else:
                try:
                    unlock_end = (
                        date.fromisoformat(as_of_date[:10]) + timedelta(days=int(lookahead_tds * 1.6) + 5)
                    ).isoformat()
                except ValueError:
                    unlock_end = as_of_date
            for ev in self.db.list_upcoming_unlocks(as_of_date, unlock_end, codes=tracked_codes):
                unlocks_by_code.setdefault(ev.code, []).append(ev)
        if getattr(eff_config.strategy, "enable_earnings_forecast_warning", True) and hasattr(
            self.db, "list_recent_earnings_forecasts"
        ):
            for ev in self.db.list_recent_earnings_forecasts(
                as_of_date, lookback_days=90, codes=tracked_codes
            ):
                forecasts_by_code.setdefault(ev.code, []).append(ev)

        t_alloc_start = time.perf_counter()
        signals: list[SignalResult] = []
        position_held_days: dict[str, int] = {}
        enable_comp_reg = bool(getattr(eff_config.strategy, "enable_composite_regime_benchmark", False))
        for item in items:
            df, vol_scale, preview = symbol_frames[item.code]
            bm_code = self._resolve_item_benchmark(item)
            bm_df = bench_dfs.get(bm_code)
            if enable_comp_reg or bm_df is None or bm_df.empty:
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
                upcoming_unlocks=unlocks_by_code.get(item.code),
                recent_forecasts=forecasts_by_code.get(item.code),
                trading_dates=event_future_tds,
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
        valid_eq_count = sum(1 for s in signals if s.use_market_regime and float(s.score) > 0.0)
        local_top_k = resolve_local_cov_top_k(eff_config, valid_eq_count)
        ranked_sig_codes = [s.code for s in sorted(signals, key=lambda s: (-s.score, s.code))]
        focus_codes = {p.code for p in summary.positions if p.total_shares > 0} | (
            set(ranked_sig_codes[:local_top_k]) if local_top_k > 0 else set()
        )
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
            early_refill_triggered=early_refill_triggered,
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

        filter_funnel = {
            "enabled_total": len(items),
            "has_bars": sum(1 for it in items if not bars_by_code.get(it.code, pd.DataFrame()).empty),
            "after_pretrade_gate": sum(1 for s in signals if not s.risk.pretrade_blocked),
            "scored_positive": sum(1 for s in signals if float(s.score) > 0.0),
            "buy_candidates": sum(1 for s in signals if s.action == SignalAction.BUY),
            "actionable_orders": sum(1 for o in orders if o.executable and o.delta_shares != 0),
        }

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
            filter_funnel=filter_funnel,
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

    def auto_fill_paper_orders(
        self,
        account: str,
        report: DecisionReport,
        *,
        mode: str,
    ) -> list[Any]:
        """Auto-fill executable orders for paper accounts configured with preclose_ref or review_close."""
        from astock_quant.models import OrderSide

        acct_row = self.db.get_account(account)
        if acct_row is None:
            return []
        if str(acct_row.get("account_type") or "paper") != "paper":
            return []

        af_mode = str(acct_row.get("auto_fill_mode") or "manual").strip().lower()
        if mode == "preclose":
            if af_mode != "preclose_ref":
                return []
            if report.is_intraday_preview:
                return []
        elif mode == "review":
            if af_mode != "review_close":
                return []
        else:
            return []

        actionable = [
            o for o in report.orders
            if o.executable and o.delta_shares != 0 and o.side is not None
        ]
        if not actionable:
            return []

        # Execute SELLs before BUYs so proceeds are available for buys.
        actionable.sort(key=lambda o: (0 if o.side == OrderSide.SELL else 1, o.code))
        trade_date = str(report.as_of_date)[:10]
        eff_rel = int(report.release_id or self.release_id or 0)
        mode_label = "尾盘参考价" if af_mode == "preclose_ref" else "盘后收盘价"

        conf_map = {
            (c.code, c.side): c
            for c in self.db.list_order_confirmations(account, trade_date, release_id=eff_rel)
        }
        existing_trades = self.db.list_trades_on_date(account, trade_date)
        existing_idemp = {
            str(t.idempotency_key)
            for t in existing_trades
            if getattr(t, "idempotency_key", None)
        }

        filled_records: list[Any] = []
        skipped_notes: list[str] = []
        for order in actionable:
            assert order.side is not None
            conf = conf_map.get((order.code, order.side))
            if conf is not None and conf.status in ("filled", "skipped"):
                continue

            idemp_key = f"autofill:{af_mode}:{account}:{trade_date}:{eff_rel}:{order.code}:{order.side.value}"
            if idemp_key in existing_idemp:
                continue

            shares = abs(int(order.delta_shares))
            if af_mode == "preclose_ref":
                price = (
                    float(order.suggested_limit_price)
                    if (order.suggested_limit_price and order.suggested_limit_price > 0)
                    else float(order.ref_price)
                )
            else:
                price = float(order.ref_price)

            if shares <= 0 or price <= 0.0:
                continue

            try:
                rec = self.record_trade(
                    account=account,
                    trade_date=trade_date,
                    code=order.code,
                    side=order.side,
                    shares=shares,
                    price=price,
                    name=order.name,
                    note=f"模拟盘自动入账（{mode_label}）",
                    idempotency_key=idemp_key,
                    release_id=eff_rel if eff_rel > 0 else self.release_id,
                    _skip_auto_backup=True,
                )
                filled_records.append(rec)
                existing_idemp.add(idemp_key)
                if mode == "preclose":
                    self._refresh_order_confirmation_row(
                        account=account,
                        trade_date=trade_date,
                        release_id=eff_rel,
                        code=order.code,
                        side=order.side,
                        suggested_shares=shares,
                    )
            except Exception as exc:
                logger.warning(
                    "Auto-fill skipped for %s %s %s (%s): %s",
                    account,
                    order.code,
                    order.side.value,
                    af_mode,
                    exc,
                )
                skipped_notes.append(f"{order.code}({exc})")

        if filled_records:
            if mode == "review":
                latest_prices = {
                    s.code: float(s.price) for s in report.signals if float(s.price) > 0.0
                }
                for o in report.orders:
                    if o.code not in latest_prices and float(o.ref_price) > 0.0:
                        latest_prices[o.code] = float(o.ref_price)
                if latest_prices:
                    try:
                        self.ledger.record_nav_snapshot(account, trade_date, latest_prices)
                    except Exception as exc:
                        logger.warning("Failed to refresh NAV after review auto-fill for %s: %s", account, exc)
            report.notes.append(
                f"模拟盘自动入账（{mode_label}）：已自动成交 {len(filled_records)} 笔。"
            )
        if skipped_notes:
            report.notes.append(
                f"模拟盘自动入账部分跳过：{'；'.join(skipped_notes[:4])}"
            )
        return filled_records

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
        auto_fill_paper: bool = True,
        reference_date: str | None = None,
        force_data_gate: bool = False,
        allow_degraded_data: bool = False,
    ) -> dict[str, DecisionReport]:
        """Generate decisions for multiple accounts (default all active accounts), grouped by bound strategy/release."""
        from astock_quant.service import QuantService
        from astock_quant.storage.releases import MissingActiveReleaseError

        if mode not in ("review", "preclose"):
            raise ValueError(f"Unsupported decision mode: {mode!r}")

        if accounts is None:
            active_rows = self.db.list_accounts(active_only=True)
            target_accounts = [str(r["account"]) for r in active_rows] or ["paper"]
        else:
            target_accounts = list(dict.fromkeys(accounts))
        if not target_accounts:
            return {}

        eff_force_gate = bool(force_data_gate or allow_degraded_data)

        # Group accounts by their bound release so accounts sharing a strategy reuse one MarketContext.
        groups: dict[int | None, list[str]] = {}
        group_services: dict[int | None, Any] = {}
        for acct in target_accounts:
            acct_row = self.db.get_account(acct)
            has_explicit_binding = bool(
                acct_row and (acct_row.get("release_id") is not None or acct_row.get("strategy_key"))
            )
            if self.release_id is None and not has_explicit_binding:
                rel_key: int | None = None
            else:
                try:
                    rel = QuantService.resolve_account_release(self.db, acct)
                    rel_key = int(rel.release_id)
                except MissingActiveReleaseError:
                    rel_key = self.release_id

            if rel_key not in groups:
                groups[rel_key] = []
                if rel_key is None or rel_key == self.release_id:
                    group_services[rel_key] = self
                else:
                    g_svc = QuantService.for_account(self.db, self.config, acct)
                    g_svc.market_data.provider = self.market_data.provider
                    group_services[rel_key] = g_svc
            groups[rel_key].append(acct)

        # If multiple strategy groups run in preclose mode, fetch realtime quotes once across all groups.
        shared_quotes: dict[str, RealtimeQuote] | None = None
        if mode == "preclose" and len(groups) > 1:
            all_items_map: dict[str, WatchlistItem] = {}
            all_bench_codes: list[str] = []
            for rel_key, acct_list in groups.items():
                g_svc = group_services[rel_key]
                g_items: list[WatchlistItem] = []
                for acct in acct_list:
                    for it in g_svc._collect_tracked_items(account=acct):
                        if it.code not in all_items_map:
                            all_items_map[it.code] = it
                        g_items.append(it)
                _, b_codes = g_svc._collect_benchmark_codes(g_items)
                for bc in b_codes:
                    if bc not in all_bench_codes:
                        all_bench_codes.append(bc)
            bench_items = [
                WatchlistItem(
                    code=bc,
                    name=bc,
                    asset_type=AssetType.INDEX,
                    limit_pct=0.10,
                    use_market_regime=False,
                )
                for bc in all_bench_codes
            ]
            try:
                shared_quotes = self.market_data.fetch_realtime_quotes(
                    [*bench_items, *all_items_map.values()]
                )
            except Exception as exc:
                logger.warning("Shared realtime quote prefetch failed across multi-strategy groups: %s", exc)
                shared_quotes = None

        reports: dict[str, DecisionReport] = {}
        did_sync = False
        for rel_key, acct_list in groups.items():
            g_svc = group_services[rel_key]
            g_eff_config = g_svc.config.resolve_effective_config()
            union_items: list[WatchlistItem] = []
            seen_codes: set[str] = set()
            for acct in acct_list:
                for item in g_svc._collect_tracked_items(account=acct):
                    if item.code not in seen_codes:
                        union_items.append(item)
                        seen_codes.add(item.code)

            shared_ctx = g_svc._prepare_decision_market_context(
                items=union_items,
                mode=mode,
                eff_config=g_eff_config,
                auto_sync=(auto_sync and mode == "review" and not did_sync),
                auto_sync_stale=auto_sync,
                prefetched_quotes=shared_quotes,
                save_report=save_report,
                record_snapshots=(not did_sync),
                reference_date=reference_date,
                force_data_gate=eff_force_gate,
            )
            did_sync = True

            for acct in acct_list:
                acct_row = self.db.get_account(acct)
                eff_profile = profile_name
                if eff_profile is None and acct_row and acct_row.get("profile_name"):
                    eff_profile = str(acct_row["profile_name"])
                rep = g_svc.generate_decision(
                    account=acct,
                    mode=mode,
                    profile_name=eff_profile,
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
                if auto_fill_paper and save_report:
                    g_svc.auto_fill_paper_orders(acct, rep, mode=mode)
                reports[acct] = rep
        return reports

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
