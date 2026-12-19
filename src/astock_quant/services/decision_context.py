"""决策上下文准备、缓存指纹、基准解析与除权处理 Mixin。"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

import pandas as pd

from astock_quant.config import AppConfig
from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.corporate_actions import (
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.symbol import (
    compute_style_weights,
    default_style_benchmark,
    normalize_code,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CorporateAction,
    DecisionReport,
    HistoryFreshnessResult,
    Position,
    RealtimeQuote,
    WatchlistItem,
)
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.strategy.models import ALPHA_MODEL_REGISTRY
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.strategy.regime import compute_market_breadth_series

logger = logging.getLogger(__name__)


class DecisionContextMixin:
    """Decision fingerprinting, cache lookup, corporate actions, and market-context preparation."""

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
