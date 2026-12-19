"""决策生成（盘后复盘 / 尾盘确认）、缓存指纹、除权处理与每日工作流服务。"""

from __future__ import annotations

import logging
import time
from bisect import bisect_right
from typing import Any

import pandas as pd

from astock_quant.core.time_utils import now_cn_iso
from astock_quant.data.symbol import compute_style_weights, infer_price_tick
from astock_quant.models import (
    CorporateAction,
    DailyPnlBreakdown,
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
from astock_quant.services.decision_context import DecisionContextMixin
from astock_quant.services.decision_workflow import DecisionWorkflowMixin
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.strategy.rebalance import (
    resolve_rebalance_day_live,
    should_trigger_right_side_refill,
)
from astock_quant.strategy.scorer import build_signal_result

logger = logging.getLogger(__name__)

__all__ = [
    "DecisionContextMixin",
    "DecisionServiceMixin",
    "DecisionWorkflowMixin",
]


class DecisionServiceMixin(DecisionContextMixin, DecisionWorkflowMixin):
    """Decision pipeline orchestration, caching, corporate actions, and daily workflow."""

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
