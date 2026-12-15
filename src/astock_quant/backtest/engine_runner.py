from __future__ import annotations

from collections import deque
import math
import sys
from typing import Any

import numpy as np

from astock_quant.backtest.engine_matrices import (
    _assemble_backtest_result,
    _build_aligned_matrices,
    _compute_local_corr_cov,
    _evaluate_day_style_regimes,
    _precompute_item_tradability,
)
from astock_quant.backtest.metrics import (
    compute_backtest_metrics,
    compute_risk_attribution,
)
from astock_quant.backtest.prepared_data import (
    _BenchArrays,
    _FastBreakdown,
    _FastRisk,
    _FastSignal,
    _PreparedBacktestData,
    _SymbolArrays,
    _build_pit_status_lookup,
    _is_limit_down,
    _is_limit_up,
)
from astock_quant.config import AppConfig, FeeConfig, RiskProfile
from astock_quant.core.utils import (
    parse_iso_date as _parse_iso_date,
    safe_float as _safe_float,
)
from astock_quant.data.corporate_actions import calc_ex_reference_price
from astock_quant.data.symbol import (
    compute_style_weights,
    default_style_benchmark,
    normalize_code,
    resolve_lot_rule,
    resolve_pit_limit_pct,
    resolve_pit_limit_pct_fast,
    resolve_slippage_rate,
    round_buy_shares,
    round_sell_shares,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestResult,
    InstrumentMeta,
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEventRecord,
    SecurityStatusRecord,
    SignalAction,
    StopLossCooldown,
    TradeRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.fees import calculate_fees, max_affordable_shares
from astock_quant.portfolio.fill_kernel import apply_fill as _default_apply_fill
from astock_quant.portfolio.risk_model import evaluate_drawdown_guard
from astock_quant.strategy.rebalance import (
    resolve_rebalance_day_backtest,
    should_trigger_right_side_refill,
)
from astock_quant.strategy.risk_rules import (
    compute_hard_stop_price,
    compute_trailing_stop_price,
    evaluate_position_stops,
)
from astock_quant.strategy.scorer import decide_action


def _resolve_apply_fill() -> Any:
    """Resolve apply_fill dynamically via engine module so test monkeypatches stay effective."""
    eng_mod = sys.modules.get("astock_quant.backtest.engine")
    if eng_mod is not None:
        return getattr(eng_mod, "apply_fill", _default_apply_fill)
    return _default_apply_fill


class BacktestRunnerMixin:
    """Core causal day-by-day simulation loop for BacktestEngine."""

    config: AppConfig
    _default_security_status_history: list[SecurityStatusRecord] | None
    _default_dataset_hash: str | None

    def _run_prepared(
        self,
        items: list[WatchlistItem],
        prepared: _PreparedBacktestData,
        start_date: str,
        end_date: str | None,
        initial_capital: float,
        fill_mode: str,
        profile_name: str,
        profile: RiskProfile,
        fee_config: FeeConfig,
        scoring_mode: str | None = None,
        instruments_by_code: dict[str, InstrumentMeta] | None = None,
        enable_intraday_stop: bool | None = None,
        pit_snapshots: dict[str, dict[str, UniverseSnapshotRow]] | None = None,
        security_status_history: list[SecurityStatusRecord] | None = None,
        dataset_hash: str | None = None,
        pit_financials: list[dict[str, object]] | None = None,
        earnings_forecasts: list[Any] | None = None,
        enable_dividend_tax: bool | None = None,
        enable_pending_sell_carryover: bool | None = None,
        pending_sell_ttl_days: int | None = None,
        slippage_override: float | None = None,
        config_override: AppConfig | None = None,
        industry_history: list[dict[str, str]] | None = None,
    ) -> BacktestResult:
        if fill_mode not in ("next_open", "next_vwap"):
            raise ValueError(
                f"Unsupported fill_mode: {fill_mode!r}; expected 'next_open' or 'next_vwap'"
            )
        if initial_capital <= 0.0:
            raise ValueError(f"initial_capital must be positive, got {initial_capital}")

        base_cfg = config_override or self.config
        eff_scoring_mode = scoring_mode or base_cfg.strategy.scoring_mode
        eff_config = base_cfg.resolve_effective_config(eff_scoring_mode)
        eff_status_history = (
            security_status_history
            if security_status_history is not None
            else self._default_security_status_history
        )
        eff_dataset_hash = dataset_hash if dataset_hash is not None else self._default_dataset_hash
        status_records_by_code, _pit_status_on = _build_pit_status_lookup(eff_status_history)

        calendar = prepared.calendar
        if not calendar:
            empty_metrics = compute_backtest_metrics(
                equity_curve=[],
                trades=[],
                initial_capital=initial_capital,
            )
            return BacktestResult(
                start_date=start_date,
                end_date=end_date or start_date,
                initial_capital=initial_capital,
                fill_mode=fill_mode,
                profile_name=profile_name,
                scoring_mode=eff_scoring_mode,
                metrics=empty_metrics,
                equity_curve=[],
                trades=[],
                in_sample_metrics=None,
                out_of_sample_metrics=None,
                regime_breakdown={},
                risk_attribution=compute_risk_attribution(
                    [],
                    prepared.symbol_dfs,
                    [],
                    horizon_days=10,
                    preindexed_bars=prepared.preindexed_risk_bars or None,
                ),
                execution_bias_note=(
                    "next_vwap 模式采用次日全日成交均价近似（amount/(volume*100)），严格因果但不可等同于 14:35–14:50 分钟级可执行 VWAP。"
                    if fill_mode == "next_vwap"
                    else ""
                ),
            )

        slippage_rate = max(0.0, float(self.config.backtest.slippage_rate))
        benchmark_code = normalize_code(self.config.market.benchmark_code, is_index=True)
        item_map: dict[str, WatchlistItem] = {item.code: item for item in items}
        inst_map: dict[str, InstrumentMeta] = {}
        if instruments_by_code:
            for raw_c, meta in instruments_by_code.items():
                inst_map[raw_c] = meta
                try:
                    inst_map.setdefault(normalize_code(raw_c), meta)
                except ValueError:
                    pass
        industries: dict[str, str] = {}
        item_bm_codes: dict[str, str] = {}
        for item in items:
            meta = inst_map.get(item.code)
            if meta is not None and meta.industry and meta.industry.strip():
                industries[item.code] = meta.industry.strip()
            if item.code in prepared.item_bm_codes:
                item_bm_codes[item.code] = prepared.item_bm_codes[item.code]
            else:
                raw_bm = (item.benchmark_code or "").strip()
                if raw_bm:
                    try:
                        item_bm_codes[item.code] = normalize_code(raw_bm, is_index=True)
                    except ValueError:
                        item_bm_codes[item.code] = benchmark_code
                else:
                    item_bm_codes[item.code] = default_style_benchmark(
                        item.code,
                        item.asset_type,
                        item.name,
                        self.config.market.style_benchmarks,
                    )

        style_weights = compute_style_weights(items, self.config.market.style_benchmarks)
        cal_pos_map: dict[str, int] = {d: idx for idx, d in enumerate(calendar)}

        scores_by_code = self._get_or_compute_scores(  # type: ignore[attr-defined]
            prepared,
            items,
            eff_scoring_mode,
            instruments_by_code=instruments_by_code,
            pit_snapshots=pit_snapshots,
            eff_config=eff_config,
            security_status_history=eff_status_history,
            dataset_hash=eff_dataset_hash,
            pit_financials=pit_financials,
            earnings_forecasts=earnings_forecasts,
            industry_history=industry_history,
        )

        bench_nav, bh_nav, ma20_nav = self._build_comparison_curves(  # type: ignore[attr-defined]
            items=items,
            prepared=prepared,
            fill_mode=fill_mode,
            fee_config=fee_config,
            slippage_rate=slippage_rate,
        )

        # Precompute per-item constants and base tradability arrays once
        n_items = len(items)
        sym_arrs: list[_SymbolArrays] = [prepared.symbol_arrays[it.code] for it in items]
        score_arrs: list[np.ndarray] = [scores_by_code[it.code] for it in items]
        item_bm_list: list[str] = [item_bm_codes[it.code] for it in items]
        code_to_col: dict[str, int] = {c: idx for idx, c in enumerate(prepared.item_codes)}

        strat = eff_config.strategy
        enable_pretrade = bool(strat.enable_pretrade_gate)
        block_st = bool(strat.block_st_buy)
        min_listing_days = max(0, int(strat.min_listing_days))
        enable_anomaly = bool(strat.enable_price_anomaly_guard)
        min_adv = float(strat.min_avg_daily_amount)
        etf_min_adv = getattr(strat, "etf_min_avg_daily_amount", None)
        def_scoring_mode = str(getattr(strat, "defensive_etf_scoring_mode", "legacy") or "legacy")
        enable_same_day_def = bool(getattr(strat, "enable_same_day_defensive_takeover", False))
        enable_early_refill = bool(getattr(strat, "enable_right_side_early_refill", False))
        refill_min_jump = float(getattr(strat, "right_side_refill_min_score_jump", 0.25))
        refill_min_gap = float(getattr(strat, "right_side_refill_min_gap", 0.20))
        adv_ratio = float(strat.max_order_adv_ratio)
        min_history_bars = int(strat.min_history_bars)
        sell_threshold = float(strat.sell_score_threshold)
        enable_time_stop = bool(getattr(strat, "enable_time_stop", False))
        time_stop_days = int(getattr(strat, "time_stop_days", 25))
        time_stop_min_pnl = float(getattr(strat, "time_stop_min_pnl", 0.02))
        time_stop_max_score = float(getattr(strat, "time_stop_max_score", 60.0))
        enable_corr_pen = bool(strat.enable_correlation_penalty)
        corr_lookback = max(2, int(strat.correlation_lookback_days))
        corr_min_obs = max(5, min(15, corr_lookback // 3))
        enable_vol_tgt = bool(strat.enable_vol_targeting)
        vol_lookback = max(2, int(strat.vol_lookback_days))
        vol_min_obs = max(5, min(15, vol_lookback // 3))
        rebal_freq = str(getattr(strat, "rebalance_frequency", "weekly") or "weekly").lower()
        rebal_interval = max(1, int(getattr(strat, "rebalance_interval_days", 5)))
        enable_continuous_reg = bool(getattr(strat, "enable_continuous_regime", True))
        enable_asym_reg = bool(getattr(strat, "enable_asymmetric_regime", False))
        enable_composite_reg = bool(getattr(strat, "enable_composite_regime_benchmark", False))
        composite_reg_weights = getattr(strat, "composite_regime_weights", None)
        downside_damper_only = bool(getattr(strat, "regime_downside_vol_damper_only", False))
        deep_bear_min_exp = float(getattr(strat, "deep_bear_min_exposure", 0.25))
        def_etf_buy_th = float(getattr(strat, "defensive_etf_buy_threshold", 60.0))
        last_rebal_idx: int | None = None
        regime_score_history: list[float] = []
        breadth_b20_map: dict[str, float] = {}
        breadth_b60_map: dict[str, float] = {}
        breadth_b20_chg5_map: dict[str, float] = {}
        if not prepared.breadth_df.empty:
            bdf = prepared.breadth_df
            b_dates = [str(d) for d in bdf.index]
            b20_vals = bdf["breadth_ma20"].to_numpy(dtype=float, copy=False)
            b60_vals = bdf["breadth_ma60"].to_numpy(dtype=float, copy=False)
            chg5_vals = (
                bdf["breadth_ma20_chg5"].to_numpy(dtype=float, copy=False)
                if "breadth_ma20_chg5" in bdf.columns
                else None
            )
            for idx_b, dt_s in enumerate(b_dates):
                v20 = b20_vals[idx_b]
                if math.isfinite(v20):
                    breadth_b20_map[dt_s] = float(v20)
                v60 = b60_vals[idx_b]
                if math.isfinite(v60):
                    breadth_b60_map[dt_s] = float(v60)
                if chg5_vals is not None:
                    vc5 = chg5_vals[idx_b]
                    if math.isfinite(vc5):
                        breadth_b20_chg5_map[dt_s] = float(vc5)

        tradability = _precompute_item_tradability(
            items=items,
            sym_arrs=sym_arrs,
            inst_map=inst_map,
            status_records_by_code=status_records_by_code,
            min_listing_days=min_listing_days,
        )
        delist_arr = tradability.delist_arr
        item_board_map = tradability.item_board_map
        item_default_lim_map = tradability.item_default_lim_map

        style_bm_items: list[tuple[str, _BenchArrays]] = [
            (bm_code, bm_arr)
            for bm_code, bm_arr in prepared.bench_arrays.items()
            if bm_code == benchmark_code or len(bm_arr.dates) > 0
        ]
        weighted_style_pairs = [
            (k, float(w))
            for k, w in (style_weights or {}).items()
            if _safe_float(w, 0.0) > 0.0
        ]

        cash = float(initial_capital)
        positions: dict[str, Position] = {}
        holding_lots: dict[str, deque[list[Any]]] = {}
        trades: list[TradeRecord] = []
        risk_events: list[RiskEventRecord] = []
        fast_pretrade_days: list[tuple[int, np.ndarray, float]] = []
        stop_loss_cooldowns: dict[str, StopLossCooldown] = {}
        pending_orders: list[OrderPlan] = []
        pending_hard_stop_codes: set[str] = set()
        carried_sells: dict[str, tuple[OrderPlan, int, bool]] = {}
        total_dividend_tax: float = 0.0
        missed_sell_count: int = 0
        carried_sell_filled_count: int = 0
        carried_sell_expired_count: int = 0
        partial_fill_count: int = 0
        volume_capped_count: int = 0
        delisted_forced_exit_count: int = 0
        long_suspended_position_days: int = 0
        consecutive_suspended_days: dict[str, int] = {}
        last_known_close: dict[str, float] = {}
        equity_curve: list[dict[str, Any]] = []
        equity_peak = float(initial_capital)
        prev_dd_level = "NORMAL"
        dd_halted_days = 0
        dd_probation_anchor: float | None = None
        active_day_profile: RiskProfile = profile
        eff_intraday_stop = (
            bool(getattr(base_cfg.backtest, "enable_intraday_stop_sim", False))
            if enable_intraday_stop is None
            else bool(enable_intraday_stop)
        )
        extra_stop_slip = max(
            0.0, float(getattr(base_cfg.backtest, "intraday_stop_extra_slippage", 0.003))
        )
        eff_dividend_tax = (
            bool(getattr(base_cfg.backtest, "enable_dividend_tax", False))
            if enable_dividend_tax is None
            else bool(enable_dividend_tax)
        )
        eff_carryover = (
            bool(getattr(base_cfg.backtest, "enable_pending_sell_carryover", False))
            if enable_pending_sell_carryover is None
            else bool(enable_pending_sell_carryover)
        )
        eff_carryover_ttl = max(
            1,
            int(getattr(base_cfg.backtest, "pending_sell_ttl_days", 5))
            if pending_sell_ttl_days is None
            else int(pending_sell_ttl_days),
        )
        eff_vol_cap = bool(getattr(base_cfg.backtest, "enable_volume_participation_cap", False))
        eff_max_part_rate = max(
            0.001,
            min(1.0, float(getattr(base_cfg.backtest, "max_volume_participation_rate", 0.10))),
        )
        eff_delist_haircut = max(
            0.0,
            min(1.0, float(getattr(base_cfg.backtest, "delist_liquidation_haircut", 0.0))),
        )
        eff_long_susp_days = max(
            1, int(getattr(base_cfg.backtest, "long_suspension_valuation_days", 20))
        )

        def _queue_carried_sell(
            plan: OrderPlan,
            is_hard_stop: bool,
            remaining_shares: int | None = None,
            count_missed: bool = True,
        ) -> None:
            nonlocal missed_sell_count
            pos_chk = positions.get(plan.code)
            if pos_chk is None or pos_chk.available_shares <= 0:
                return
            if count_missed:
                missed_sell_count += 1
            if not eff_carryover:
                return
            eff_plan = plan
            if remaining_shares is not None and remaining_shares > 0:
                rem = min(int(remaining_shares), pos_chk.available_shares)
                eff_plan = plan.model_copy(
                    update={
                        "delta_shares": -rem,
                        "target_shares": max(0, pos_chk.total_shares - rem),
                    }
                )
            prev_entry = carried_sells.get(plan.code)
            if prev_entry is not None:
                _, prev_ttl, prev_hard = prev_entry
                merged_hard = bool(prev_hard or is_hard_stop)
                merged_ttl = eff_carryover_ttl if is_hard_stop else max(prev_ttl, eff_carryover_ttl)
                carried_sells[plan.code] = (eff_plan, merged_ttl, merged_hard)
            else:
                carried_sells[plan.code] = (eff_plan, eff_carryover_ttl, bool(is_hard_stop))

        def execute_sell(
            plan: OrderPlan,
            trade_date: str,
            raw_price: float,
            prev_raw_close: float,
            suspended: bool,
            note: str,
            raw_high: float | None = None,
            lot_scale: float = 1.0,
            daily_volume_shares: float | None = None,
        ) -> tuple[int, int]:
            nonlocal cash, total_dividend_tax, partial_fill_count, volume_capped_count
            if suspended or raw_price <= 0.0:
                return 0, 0
            pos = positions.get(plan.code)
            if pos is None or pos.available_shares <= 0:
                return 0, 0
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st == "SUSPENDED":
                return 0, 0
            eff_is_st = (
                (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
            )
            board_s = item_board_map.get(plan.code)
            if board_s is not None:
                limit_pct = resolve_pit_limit_pct_fast(
                    board_s,
                    plan.asset_type,
                    item_default_lim_map.get(plan.code, 0.10),
                    trade_date,
                    is_st=eff_is_st
                    or ("ST" in (item.name if item is not None else plan.name).upper()),
                )
            else:
                limit_pct = resolve_pit_limit_pct(
                    plan.code,
                    plan.asset_type,
                    trade_date,
                    name=item.name if item is not None else plan.name,
                    is_st=eff_is_st,
                )
            tick = meta.price_tick if meta is not None else None
            if _is_limit_down(
                raw_price,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return 0, 0
            if raw_high is not None and _is_limit_down(
                raw_high,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return 0, 0

            requested = int(round(abs(int(plan.delta_shares)) * lot_scale))
            if plan.target_shares == 0 and lot_scale > 1.0 + 1e-9:
                requested = pos.available_shares
            desired_sell = min(requested, pos.available_shares)
            if desired_sell <= 0:
                return 0, 0
            sell_shares = desired_sell
            was_partial = False
            if eff_vol_cap and daily_volume_shares is not None:
                max_part = int(
                    math.floor(max(0.0, float(daily_volume_shares)) * eff_max_part_rate)
                )
                if sell_shares > max_part:
                    volume_capped_count += 1
                    lot_rule_s = resolve_lot_rule(plan.code, plan.asset_type, trade_date)
                    capped = round_sell_shares(
                        max_part, pos.available_shares, lot_rule_s, full_exit=False
                    )
                    if capped <= 0:
                        return 0, desired_sell
                    sell_shares = min(sell_shares, capped)
                    was_partial = sell_shares < desired_sell

            item_slippage = (
                max(0.0, float(slippage_override))
                if slippage_override is not None
                else resolve_slippage_rate(
                    plan.code, plan.asset_type, limit_pct, base_cfg.backtest
                )
            )
            fill_px = round(raw_price * (1.0 - item_slippage), 4)
            if fill_px <= 0.0:
                return 0, desired_sell
            gross = round(sell_shares * fill_px, 2)
            fees = calculate_fees(plan.asset_type, OrderSide.SELL, gross, fee_config)
            apply_fill_fn = _resolve_apply_fill()
            outcome = apply_fill_fn(
                cash,
                pos,
                account="backtest",
                trade_date=trade_date,
                code=plan.code,
                name=plan.name,
                asset_type=plan.asset_type,
                side=OrderSide.SELL,
                shares=sell_shares,
                price=fill_px,
                total_fee=fees.total_fee,
                override_t1=False,
                enforce_lot_100=False,
            )
            cash = outcome.new_cash
            # P1-1: FIFO holding-lot dividend tax on A-share stock sells (<=30d 20%, 31-365d 10%, >365d 0%)
            lots_q = holding_lots.get(plan.code)
            if lots_q:
                rem = int(sell_shares)
                sell_div_tax = 0.0
                td_dt_sell = _parse_iso_date(trade_date) if eff_dividend_tax else None
                while rem > 0 and lots_q:
                    lot = lots_q[0]
                    lot_dt_s, lot_sh, lot_div = str(lot[0]), int(lot[1]), float(lot[2])
                    take = min(rem, lot_sh)
                    if (
                        eff_dividend_tax
                        and plan.asset_type == AssetType.STOCK
                        and lot_div > 0.0
                        and td_dt_sell is not None
                    ):
                        buy_dt_lot = _parse_iso_date(lot_dt_s)
                        held_cal = (
                            (td_dt_sell - buy_dt_lot).days if buy_dt_lot is not None else 0
                        )
                        tax_rate = 0.20 if held_cal <= 30 else (0.10 if held_cal <= 365 else 0.0)
                        if tax_rate > 0.0:
                            sell_div_tax += take * lot_div * tax_rate
                    rem -= take
                    if take >= lot_sh:
                        lots_q.popleft()
                    else:
                        lot[1] = lot_sh - take
                if sell_div_tax > 0.0:
                    tax_rounded = round(sell_div_tax, 2)
                    cash = round(max(0.0, cash - tax_rounded), 2)
                    total_dividend_tax = round(total_dividend_tax + tax_rounded, 2)
            if outcome.new_position is None:
                positions.pop(plan.code, None)
                holding_lots.pop(plan.code, None)
            else:
                positions[plan.code] = outcome.new_position

            trades.append(
                TradeRecord(
                    account="backtest",
                    trade_date=trade_date,
                    code=plan.code,
                    name=plan.name,
                    asset_type=plan.asset_type,
                    side=OrderSide.SELL,
                    shares=sell_shares,
                    price=fill_px,
                    gross_amount=outcome.gross_amount,
                    commission=fees.commission,
                    stamp_duty=fees.stamp_duty,
                    transfer_fee=fees.transfer_fee,
                    total_fee=outcome.total_fee,
                    net_cash_flow=outcome.net_cash_flow,
                    note=(f"{note}_partial" if was_partial else note),
                )
            )
            if was_partial:
                partial_fill_count += 1
            return sell_shares, desired_sell

        def execute_buy(
            plan: OrderPlan,
            trade_date: str,
            raw_price: float,
            prev_raw_close: float,
            suspended: bool,
            entry_atr: float,
            note: str,
            raw_low: float | None = None,
            lot_scale: float = 1.0,
            daily_volume_shares: float | None = None,
        ) -> None:
            nonlocal cash, partial_fill_count, volume_capped_count
            if suspended or raw_price <= 0.0:
                return
            item = item_map.get(plan.code)
            meta = inst_map.get(plan.code)
            pit_st = _pit_status_on(plan.code, trade_date)
            if pit_st in ("SUSPENDED", "DELISTED"):
                return
            eff_is_st = (
                (pit_st == "ST") if pit_st is not None else bool(meta is not None and meta.is_st)
            )
            board_b = item_board_map.get(plan.code)
            if board_b is not None:
                limit_pct = resolve_pit_limit_pct_fast(
                    board_b,
                    plan.asset_type,
                    item_default_lim_map.get(plan.code, 0.10),
                    trade_date,
                    is_st=eff_is_st
                    or ("ST" in (item.name if item is not None else plan.name).upper()),
                )
            else:
                limit_pct = resolve_pit_limit_pct(
                    plan.code,
                    plan.asset_type,
                    trade_date,
                    name=item.name if item is not None else plan.name,
                    is_st=eff_is_st,
                )
            tick = meta.price_tick if meta is not None else None
            if _is_limit_up(
                raw_price,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return
            if raw_low is not None and _is_limit_up(
                raw_low,
                prev_raw_close,
                limit_pct,
                asset_type=plan.asset_type,
                price_tick=tick,
            ):
                return

            lot_rule = resolve_lot_rule(plan.code, plan.asset_type, trade_date)
            requested = int(round(int(plan.delta_shares) * lot_scale))
            if lot_scale > 1.0 + 1e-9:
                requested = round_buy_shares(requested, lot_rule)
            if requested < lot_rule.min_buy_shares:
                return
            buy_was_partial = False
            if eff_vol_cap and daily_volume_shares is not None:
                max_part_b = int(
                    math.floor(max(0.0, float(daily_volume_shares)) * eff_max_part_rate)
                )
                if requested > max_part_b:
                    volume_capped_count += 1
                    capped_b = round_buy_shares(max_part_b, lot_rule)
                    if capped_b < lot_rule.min_buy_shares:
                        return
                    buy_was_partial = capped_b < requested
                    requested = capped_b

            item_slippage = (
                max(0.0, float(slippage_override))
                if slippage_override is not None
                else resolve_slippage_rate(
                    plan.code, plan.asset_type, limit_pct, base_cfg.backtest
                )
            )
            fill_px = round(raw_price * (1.0 + item_slippage), 4)
            if fill_px <= 0.0:
                return

            affordable = max_affordable_shares(
                available_cash=cash,
                price=fill_px,
                asset_type=plan.asset_type,
                fee_config=fee_config,
                buffer_ratio=0.0,
                lot_rule=lot_rule,
            )
            buy_shares = round_buy_shares(min(requested, affordable), lot_rule)
            if buy_shares < lot_rule.min_buy_shares:
                return
            if buy_was_partial:
                partial_fill_count += 1

            gross = round(buy_shares * fill_px, 2)
            fees = calculate_fees(plan.asset_type, OrderSide.BUY, gross, fee_config)
            total_cost = round(gross + fees.total_fee, 2)
            step = max(1, lot_rule.buy_step)
            while buy_shares >= lot_rule.min_buy_shares and total_cost > cash + 1e-9:
                buy_shares -= step
                if buy_shares < lot_rule.min_buy_shares:
                    return
                gross = round(buy_shares * fill_px, 2)
                fees = calculate_fees(plan.asset_type, OrderSide.BUY, gross, fee_config)
                total_cost = round(gross + fees.total_fee, 2)

            safe_atr = max(0.0, _safe_float(entry_atr, 0.0))
            apply_fill_fn = _resolve_apply_fill()
            outcome = apply_fill_fn(
                cash,
                positions.get(plan.code),
                account="backtest",
                trade_date=trade_date,
                code=plan.code,
                name=plan.name,
                asset_type=plan.asset_type,
                side=OrderSide.BUY,
                shares=buy_shares,
                price=fill_px,
                total_fee=fees.total_fee,
                entry_atr=safe_atr,
                enforce_lot_100=True,
            )
            cash = outcome.new_cash
            if outcome.new_position is not None:
                positions[plan.code] = outcome.new_position
                holding_lots.setdefault(plan.code, deque()).append(
                    [trade_date, int(buy_shares), 0.0]
                )

            trades.append(
                TradeRecord(
                    account="backtest",
                    trade_date=trade_date,
                    code=plan.code,
                    name=plan.name,
                    asset_type=plan.asset_type,
                    side=OrderSide.BUY,
                    shares=buy_shares,
                    price=fill_px,
                    gross_amount=outcome.gross_amount,
                    commission=fees.commission,
                    stamp_duty=fees.stamp_duty,
                    transfer_fee=fees.transfer_fee,
                    total_fee=outcome.total_fee,
                    net_cash_flow=outcome.net_cash_flow,
                    note=note,
                )
            )

        def _record_hard_stop_cooldown(code: str, trigger_date: str, day_idx: int) -> None:
            cd_days = int(self.config.strategy.stop_loss_cooldown_days)
            if cd_days <= 0:
                return
            until_idx = min(len(calendar) - 1, day_idx + cd_days)
            stop_loss_cooldowns[code] = StopLossCooldown(
                account="backtest",
                code=code,
                trigger_date=trigger_date,
                cooldown_until=calendar[until_idx],
                reason="HARD_STOP",
            )

        pit_dates = sorted(pit_snapshots.keys()) if pit_snapshots else []
        pit_ptr = -1
        cached_pit_ptr = -2
        cached_pit_industries: dict[str, str] | None = industries or None
        enable_fund_filter = bool(
            getattr(getattr(self.config, "universe", None), "enable_fundamental_filter", True)
        )

        mats = _build_aligned_matrices(
            calendar=calendar,
            cal_pos_map=cal_pos_map,
            items=items,
            item_map=item_map,
            inst_map=inst_map,
            sym_arrs=sym_arrs,
            score_arrs=score_arrs,
            item_bm_list=item_bm_list,
            tradability=tradability,
            prepared=prepared,
            status_records_by_code=status_records_by_code,
            pit_snapshots=pit_snapshots,
            pit_dates=pit_dates,
            enable_pretrade=enable_pretrade,
            enable_anomaly=enable_anomaly,
            block_st=block_st,
            min_listing_days=min_listing_days,
            min_adv=min_adv,
            etf_min_adv=etf_min_adv,
            enable_fund_filter=enable_fund_filter,
            min_history_bars=min_history_bars,
        )
        code_to_item_idx = mats.code_to_item_idx
        item_use_regime_arr = mats.item_use_regime_arr
        code_tiebreak_arr = mats.code_tiebreak_arr
        unique_bms = mats.unique_bms
        item_bm_idx_arr = mats.item_bm_idx_arr
        pos_idx_mat = mats.pos_idx_mat
        raw_close_mat = mats.raw_close_mat
        adj_close_mat = mats.adj_close_mat
        ma20_filled_mat = mats.ma20_filled_mat
        ma60_filled_mat = mats.ma60_filled_mat
        adv20_mat = mats.adv20_mat
        base_buy_mat = mats.base_buy_mat
        base_sell_mat = mats.base_sell_mat
        pretrade_static_ok_mat = mats.pretrade_static_ok_mat
        pit_susp_mat = mats.pit_susp_mat
        valid_bar_mat = mats.valid_bar_mat
        enough_hist_mat = mats.enough_hist_mat
        eff_score_mat = mats.eff_score_mat
        actions_by_date = mats.actions_by_date
        last_known_close_arr = np.zeros(n_items, dtype=float)
        def_ma_ref_mat = ma60_filled_mat if def_scoring_mode == "trend_ma60" else ma20_filled_mat

        for cal_idx, t in enumerate(calendar):
            while pit_ptr + 1 < len(pit_dates) and pit_dates[pit_ptr + 1] <= t:
                pit_ptr += 1
            active_pit_map = (
                pit_snapshots[pit_dates[pit_ptr]]
                if (pit_snapshots and pit_ptr >= 0)
                else None
            )
            if pit_ptr != cached_pit_ptr:
                cached_pit_ptr = pit_ptr
                if active_pit_map is not None:
                    merged_ind = dict(industries)
                    for c_pit, r_pit in active_pit_map.items():
                        if r_pit.industry:
                            merged_ind[c_pit] = r_pit.industry
                    cached_pit_industries = merged_ind or None
                else:
                    cached_pit_industries = industries or None

            # 1. Unlock T+1 at start of day t
            for pos in positions.values():
                if pos.available_shares < pos.total_shares:
                    ref_date = pos.last_trade_date or pos.entry_date
                    if ref_date < t:
                        pos.available_shares = pos.total_shares

            # 1b. Auto-apply corporate actions on day t BEFORE next_open fills & mark-to-market
            day_actions = actions_by_date.get(t) or {}
            for code, ex_action in day_actions.items():
                cash_div = max(0.0, float(ex_action.cash_dividend_per_share))
                bonus_ratio = max(0.0, float(ex_action.bonus_shares_ratio))
                factor = 1.0 + bonus_ratio

                pos = positions.get(code)
                if pos is not None and pos.total_shares > 0:
                    dividend_cash = round(pos.total_shares * cash_div, 2)
                    if dividend_cash > 0.0:
                        cash = round(cash + dividend_cash, 2)
                    pos.total_shares = int(round(pos.total_shares * factor))
                    pos.available_shares = min(
                        pos.total_shares, int(round(pos.available_shares * factor))
                    )
                    pos.avg_cost = max(0.001, (pos.avg_cost - cash_div) / factor)
                    base_peak = pos.peak_price if pos.peak_price > 0.0 else pos.avg_cost
                    pos.peak_price = max(0.001, (base_peak - cash_div) / factor)
                    if pos.entry_atr > 0.0:
                        pos.entry_atr = pos.entry_atr / factor
                    lots_q = holding_lots.get(code)
                    if lots_q:
                        for lot in lots_q:
                            if cash_div > 0.0 and pos.asset_type == AssetType.STOCK:
                                lot[2] = float(lot[2]) + cash_div
                            if abs(factor - 1.0) > 1e-9:
                                lot[1] = int(round(int(lot[1]) * factor))
                                lot[2] = float(lot[2]) / factor

                c_idx = code_to_item_idx.get(code)
                if c_idx is not None and last_known_close_arr[c_idx] > 0.0:
                    ex_lkc = calc_ex_reference_price(float(last_known_close_arr[c_idx]), ex_action)
                    last_known_close_arr[c_idx] = ex_lkc
                    last_known_close[code] = ex_lkc
                else:
                    prev_lkc = last_known_close.get(code, 0.0)
                    if prev_lkc > 0.0:
                        last_known_close[code] = calc_ex_reference_price(prev_lkc, ex_action)

            # 1b2. P2-1: Optional delisting liquidation stress scenario
            if eff_delist_haircut > 0.0 and positions:
                for d_code, d_pos in list(positions.items()):
                    if d_pos.total_shares <= 0:
                        continue
                    d_idx = code_to_item_idx.get(d_code)
                    d_delist_dt = delist_arr[d_idx] if d_idx is not None else ""
                    d_pit_st = _pit_status_on(d_code, t)
                    is_delisted_now = (d_pit_st == "DELISTED") or bool(
                        d_delist_dt and t >= d_delist_dt
                    )
                    if not is_delisted_now:
                        continue
                    ref_px = last_known_close.get(d_code, d_pos.avg_cost)
                    if eff_delist_haircut >= 1.0:
                        liq_px = 0.0
                        gross_liq = 0.0
                        comm_liq = 0.0
                        stamp_liq = 0.0
                        transfer_liq = 0.0
                        total_fee_liq = 0.0
                        net_liq = 0.0
                    else:
                        liq_px = round(max(0.001, ref_px * (1.0 - eff_delist_haircut)), 4)
                        gross_liq = round(d_pos.total_shares * liq_px, 2)
                        fees_liq = calculate_fees(
                            d_pos.asset_type, OrderSide.SELL, gross_liq, fee_config
                        )
                        comm_liq = fees_liq.commission
                        stamp_liq = fees_liq.stamp_duty
                        transfer_liq = fees_liq.transfer_fee
                        total_fee_liq = fees_liq.total_fee
                        net_liq = max(0.0, round(gross_liq - total_fee_liq, 2))
                    cash = round(cash + net_liq, 2)
                    positions.pop(d_code, None)
                    holding_lots.pop(d_code, None)
                    carried_sells.pop(d_code, None)
                    consecutive_suspended_days.pop(d_code, None)
                    delisted_forced_exit_count += 1
                    trades.append(
                        TradeRecord(
                            account="backtest",
                            trade_date=t,
                            code=d_code,
                            name=d_pos.name,
                            asset_type=d_pos.asset_type,
                            side=OrderSide.SELL,
                            shares=d_pos.total_shares,
                            price=liq_px,
                            gross_amount=gross_liq,
                            commission=comm_liq,
                            stamp_duty=stamp_liq,
                            transfer_fee=transfer_liq,
                            total_fee=total_fee_liq,
                            net_cash_flow=net_liq,
                            note=f"delist_stress_liquidation(haircut={eff_delist_haircut:.0%})",
                        )
                    )
                    risk_events.append(
                        RiskEventRecord.model_construct(
                            trade_date=t,
                            code=d_code,
                            rule_name="DELIST_STRESS_LIQUIDATION",
                            action_taken="FORCE_SELL",
                            ref_price=liq_px,
                            notional_amount=gross_liq,
                            detail=f"退市清算压力情景（折价 {eff_delist_haircut:.0%}，原末次收盘 {ref_px:.3f}）",
                        )
                    )

            # 1c. P1-1 / P2-1: Retry carried-over sell orders blocked by prior limit-down/suspension/volume-cap
            if carried_sells:
                for c_code, (c_plan, ttl_left, c_is_hard) in list(carried_sells.items()):
                    c_pos = positions.get(c_code)
                    if c_pos is None or c_pos.available_shares <= 0:
                        carried_sells.pop(c_code, None)
                        continue
                    arr_c = prepared.symbol_arrays.get(c_code)
                    pos_idx_c = arr_c.date_to_pos.get(t) if arr_c is not None else None
                    if arr_c is None or pos_idx_c is None:
                        if ttl_left <= 1:
                            carried_sells.pop(c_code, None)
                            carried_sell_expired_count += 1
                        else:
                            carried_sells[c_code] = (c_plan, ttl_left - 1, c_is_hard)
                        continue
                    ex_act_c = day_actions.get(c_code)
                    lot_sc_c = (
                        (1.0 + max(0.0, float(ex_act_c.bonus_shares_ratio))) if ex_act_c else 1.0
                    )
                    c_fill_px = (
                        float(arr_c.raw_vwap[pos_idx_c])
                        if fill_mode == "next_vwap"
                        else float(arr_c.raw_open_or_close[pos_idx_c])
                    )
                    sold_sh_c, desired_sh_c = execute_sell(
                        plan=c_plan,
                        trade_date=t,
                        raw_price=c_fill_px,
                        prev_raw_close=float(arr_c.prev_raw_close_ex[pos_idx_c]),
                        suspended=bool(arr_c.is_exec_suspended[pos_idx_c]),
                        note="carried_sell",
                        raw_high=float(arr_c.raw_high_for_open[pos_idx_c]),
                        lot_scale=lot_sc_c,
                        daily_volume_shares=float(arr_c.volume_shares[pos_idx_c]),
                    )
                    if sold_sh_c > 0:
                        carried_sell_filled_count += 1
                        if c_is_hard:
                            _record_hard_stop_cooldown(c_code, t, cal_idx)
                        rem_c = max(0, desired_sh_c - sold_sh_c)
                        if (
                            rem_c > 0
                            and c_code in positions
                            and positions[c_code].available_shares > 0
                            and ttl_left > 1
                        ):
                            rem_plan_c = c_plan.model_copy(
                                update={
                                    "delta_shares": -min(
                                        rem_c, positions[c_code].available_shares
                                    ),
                                    "target_shares": max(0, positions[c_code].total_shares - rem_c),
                                }
                            )
                            carried_sells[c_code] = (rem_plan_c, ttl_left - 1, c_is_hard)
                        else:
                            carried_sells.pop(c_code, None)
                    elif ttl_left <= 1:
                        carried_sells.pop(c_code, None)
                        carried_sell_expired_count += 1
                    else:
                        carried_sells[c_code] = (c_plan, ttl_left - 1, c_is_hard)

            # 2. Execute pending orders from day t-1 at day t's raw_open / raw_vwap
            if fill_mode in ("next_open", "next_vwap") and pending_orders:
                orders_to_fill = pending_orders
                pending_orders = []
                exec_note_prefix = "next_vwap" if fill_mode == "next_vwap" else "next_open"

                sell_plans = [
                    p for p in orders_to_fill if p.side == OrderSide.SELL and p.delta_shares < 0
                ]
                buy_plans = [
                    p for p in orders_to_fill if p.side == OrderSide.BUY and p.delta_shares > 0
                ]

                for plan in sell_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        _queue_carried_sell(plan, plan.code in pending_hard_stop_codes)
                        continue
                    exec_px = (
                        float(arr.raw_vwap[pos_idx])
                        if fill_mode == "next_vwap"
                        else float(arr.raw_open_or_close[pos_idx])
                    )
                    raw_high = float(arr.raw_high_for_open[pos_idx])
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    ex_action = day_actions.get(plan.code)
                    lot_scale = (
                        (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    )
                    sold_sh, desired_sh = execute_sell(
                        plan=plan,
                        trade_date=t,
                        raw_price=exec_px,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        note=f"{exec_note_prefix}_sell",
                        raw_high=raw_high,
                        lot_scale=lot_scale,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )
                    if sold_sh > 0 and plan.code in pending_hard_stop_codes:
                        _record_hard_stop_cooldown(plan.code, t, cal_idx)
                    if sold_sh == 0:
                        _queue_carried_sell(plan, plan.code in pending_hard_stop_codes)
                    elif desired_sh > sold_sh:
                        _queue_carried_sell(
                            plan,
                            plan.code in pending_hard_stop_codes,
                            remaining_shares=desired_sh - sold_sh,
                            count_missed=False,
                        )

                pending_hard_stop_codes.clear()

                for plan in buy_plans:
                    arr = prepared.symbol_arrays.get(plan.code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None:
                        continue
                    exec_px = (
                        float(arr.raw_vwap[pos_idx])
                        if fill_mode == "next_vwap"
                        else float(arr.raw_open_or_close[pos_idx])
                    )
                    raw_low = float(arr.raw_low_for_open[pos_idx])
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    ex_action = day_actions.get(plan.code)
                    lot_scale = (
                        (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    )
                    causal_atr = float(arr.atr_raw[pos_idx - 1]) if pos_idx >= 1 else 0.0
                    if causal_atr > 0.0 and lot_scale > 1.0 + 1e-9:
                        causal_atr = causal_atr / lot_scale
                    execute_buy(
                        plan=plan,
                        trade_date=t,
                        raw_price=exec_px,
                        prev_raw_close=ref_prev_close,
                        suspended=bool(arr.is_exec_suspended[pos_idx]),
                        entry_atr=causal_atr,
                        note=f"{exec_note_prefix}_buy",
                        raw_low=raw_low,
                        lot_scale=lot_scale,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )

            # 2b. Optional intraday stop path approximation (if raw_low breaches stop level)
            if eff_intraday_stop and positions:
                for code, pos in list(positions.items()):
                    if pos.available_shares <= 0 or pos.avg_cost <= 0.0:
                        continue
                    arr = prepared.symbol_arrays.get(code)
                    if arr is None:
                        continue
                    pos_idx = arr.date_to_pos.get(t)
                    if pos_idx is None or arr.is_exec_suspended[pos_idx]:
                        continue
                    raw_open = float(arr.raw_open_or_close[pos_idx])
                    raw_high = float(arr.raw_high_for_open[pos_idx])
                    raw_low = float(arr.raw_low_for_open[pos_idx])
                    if raw_low <= 0.0:
                        continue

                    ex_action = day_actions.get(code)
                    lot_scale = (
                        (1.0 + max(0.0, float(ex_action.bonus_shares_ratio))) if ex_action else 1.0
                    )
                    causal_atr = float(arr.atr_raw[pos_idx - 1]) if pos_idx >= 1 else 0.0
                    if causal_atr > 0.0 and lot_scale > 1.0 + 1e-9:
                        causal_atr = causal_atr / lot_scale

                    hard_stop_px = compute_hard_stop_price(
                        avg_cost=pos.avg_cost,
                        entry_atr=pos.entry_atr,
                        current_atr=causal_atr,
                        hard_stop_pct=float(active_day_profile.hard_stop_pct),
                        hard_stop_min_pct=float(
                            getattr(active_day_profile, "hard_stop_min_pct", 0.04)
                        ),
                        hard_stop_atr_mult=float(active_day_profile.hard_stop_atr_mult),
                    )

                    prior_peak = max(pos.peak_price, pos.avg_cost)
                    _, trail_stop_px = compute_trailing_stop_price(
                        avg_cost=pos.avg_cost,
                        peak_price=prior_peak,
                        current_price=prior_peak,
                        current_atr=causal_atr,
                        already_activated=pos.trailing_activated,
                        trailing_activate_pct=float(active_day_profile.trailing_activate_pct),
                        trailing_drawdown_pct=float(active_day_profile.trailing_drawdown_pct),
                        trailing_min_pct=float(
                            getattr(active_day_profile, "trailing_min_pct", 0.035)
                        ),
                        trailing_atr_mult=float(active_day_profile.trailing_atr_mult),
                    )

                    hit_hard = hard_stop_px is not None and raw_low <= hard_stop_px
                    hit_trail = (not hit_hard) and (
                        trail_stop_px is not None and raw_low <= trail_stop_px
                    )
                    if not (hit_hard or hit_trail):
                        continue

                    stop_lvl = hard_stop_px if hit_hard else float(trail_stop_px)
                    rule_name = "INTRADAY_HARD_STOP" if hit_hard else "INTRADAY_TRAILING_STOP"
                    fill_base = (
                        raw_open
                        if raw_open <= stop_lvl
                        else max(raw_low, stop_lvl * (1.0 - extra_stop_slip))
                    )
                    ref_prev_close = float(arr.prev_raw_close_ex[pos_idx])
                    sell_plan = OrderPlan.model_construct(
                        code=code,
                        name=pos.name,
                        asset_type=pos.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=0.0,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=pos.total_shares - pos.available_shares,
                        delta_shares=-pos.available_shares,
                        ref_price=fill_base,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=True,
                        reasons=[],
                        warnings=[],
                        hard_stop_price=None,
                        trailing_stop_price=None,
                        next_buy_trigger_price=None,
                        next_sell_trigger_price=None,
                        suggested_limit_price=None,
                        bid1_price=None,
                        ask1_price=None,
                        spread_bps=None,
                        limit_price_note="",
                    )
                    sold_intra_sh, desired_intra_sh = execute_sell(
                        plan=sell_plan,
                        trade_date=t,
                        raw_price=fill_base,
                        prev_raw_close=ref_prev_close,
                        suspended=False,
                        note=rule_name.lower(),
                        raw_high=raw_high,
                        daily_volume_shares=float(arr.volume_shares[pos_idx]),
                    )
                    if sold_intra_sh > 0:
                        risk_events.append(
                            RiskEventRecord.model_construct(
                                trade_date=t,
                                code=code,
                                rule_name=rule_name,
                                action_taken="FORCE_SELL",
                                ref_price=round(fill_base, 4),
                                notional_amount=round(sold_intra_sh * fill_base, 2),
                                detail=f"盘中最低价 {raw_low:.3f} 击穿止损/止盈位 {stop_lvl:.3f}",
                            )
                        )
                        if hit_hard:
                            _record_hard_stop_cooldown(code, t, cal_idx)
                    if sold_intra_sh == 0:
                        _queue_carried_sell(sell_plan, hit_hard)
                    elif desired_intra_sh > sold_intra_sh:
                        _queue_carried_sell(
                            sell_plan,
                            hit_hard,
                            remaining_shares=desired_intra_sh - sold_intra_sh,
                            count_missed=False,
                        )

            # 3. Update latest prices and position peaks using day t raw_close (vectorized)
            rc_row = raw_close_mat[cal_idx]
            valid_bar_row = valid_bar_mat[cal_idx]
            last_known_close_arr[valid_bar_row] = rc_row[valid_bar_row]

            for code, pos in positions.items():
                c_idx = code_to_item_idx.get(code)
                if c_idx is not None:
                    rc = float(last_known_close_arr[c_idx])
                    if rc > 0.0:
                        last_known_close[code] = rc
                else:
                    rc = last_known_close.get(code, 0.0)
                if rc > pos.peak_price:
                    pos.peak_price = rc

            # 4. Refresh mark-to-market, evaluate drawdown guard & causal style regimes
            pre_mv = 0.0
            for code, pos in positions.items():
                mark_px = last_known_close.get(code, pos.avg_cost)
                mv = round(pos.total_shares * mark_px, 2)
                cost_basis = pos.total_shares * pos.avg_cost
                pos.last_price = mark_px
                pos.market_value = mv
                pos.unrealized_pnl = round(mv - cost_basis, 2)
                pos.unrealized_pnl_pct = (
                    (mark_px - pos.avg_cost) / pos.avg_cost if pos.avg_cost > 0.0 else 0.0
                )
                pre_mv += mv

            pre_mv = round(pre_mv, 2)
            pre_equity = round(cash + pre_mv, 2)
            pre_pnl = round(pre_equity - initial_capital, 2)

            dd_state = evaluate_drawdown_guard(
                current_equity=pre_equity,
                peak_equity=max(equity_peak, pre_equity),
                base_profile_name=profile_name,
                prev_level=prev_dd_level,
                config=base_cfg,
                halted_days=dd_halted_days,
                probation_anchor_drawdown=dd_probation_anchor,
            )
            if dd_state.active_level == "HALTED":
                dd_halted_days = 1 if prev_dd_level != "HALTED" else dd_halted_days + 1
            else:
                dd_halted_days = 0

            if dd_state.active_level == "HALTED" and prev_dd_level != "HALTED":
                risk_events.append(
                    RiskEventRecord.model_construct(
                        trade_date=t,
                        code="PORTFOLIO",
                        rule_name="DRAWDOWN_HALT",
                        action_taken="HALT",
                        ref_price=round(pre_equity, 2),
                        notional_amount=round(pre_mv, 2),
                        detail=dd_state.message or "触发账户回撤熔断",
                    )
                )

            prev_dd_level = dd_state.active_level
            dd_probation_anchor = dd_state.probation_anchor_drawdown
            if (
                dd_state.active_level != "NORMAL"
                and dd_state.effective_profile in base_cfg.profiles
            ):
                day_profile = base_cfg.profiles[dd_state.effective_profile]
            else:
                day_profile = profile
            active_day_profile = day_profile

            for pos in positions.values():
                if not pos.trailing_activated and pos.avg_cost > 0.0:
                    eff_peak = max(pos.peak_price, last_known_close.get(pos.code, 0.0))
                    if (
                        eff_peak > 0.0
                        and ((eff_peak - pos.avg_cost) / pos.avg_cost)
                        >= day_profile.trailing_activate_pct
                    ):
                        pos.trailing_activated = True

            day_b20 = breadth_b20_map.get(t)
            day_b60 = breadth_b60_map.get(t)
            day_b20_chg5 = breadth_b20_chg5_map.get(t)
            style_regimes, style_has_slice, regime = _evaluate_day_style_regimes(
                t=t,
                day_profile=day_profile,
                style_bm_items=style_bm_items,
                benchmark_code=benchmark_code,
                style_weights=style_weights,
                weighted_style_pairs=weighted_style_pairs,
                day_b20=day_b20,
                day_b60=day_b60,
                day_b20_chg5=day_b20_chg5,
                enable_continuous_reg=enable_continuous_reg,
                enable_asym_reg=enable_asym_reg,
                enable_composite_reg=enable_composite_reg,
                composite_reg_weights=composite_reg_weights,
                downside_damper_only=downside_damper_only,
                deep_bear_min_exp=deep_bear_min_exp,
            )

            summary = AccountSummary.model_construct(
                account="backtest",
                label="回测账户",
                initial_capital=initial_capital,
                cash=round(cash, 2),
                market_value=pre_mv,
                total_equity=pre_equity,
                total_pnl=pre_pnl,
                total_pnl_pct=(pre_pnl / initial_capital) if initial_capital > 0.0 else 0.0,
                position_ratio=(pre_mv / pre_equity) if pre_equity > 0.0 else 0.0,
                total_shares=0.0,
                unit_nav=1.0,
                net_cash_flow=0.0,
                positions=list(positions.values()),
            )

            # Strictly causal rebalance schedule check
            next_cal_dt = calendar[cal_idx + 1] if (cal_idx + 1) < len(calendar) else None
            is_rebalance_day = resolve_rebalance_day_backtest(
                cal_idx=cal_idx,
                trade_date=t,
                last_rebal_idx=last_rebal_idx,
                frequency=rebal_freq,
                interval_days=rebal_interval,
                next_trade_date=next_cal_dt,
            )
            if is_rebalance_day:
                last_rebal_idx = cal_idx

            prev_5d_score = regime_score_history[-5] if len(regime_score_history) >= 5 else None
            held_eq_w = (
                sum(
                    p.market_value
                    for p_c, p in positions.items()
                    if p_c in item_map and item_map[p_c].use_market_regime
                )
                / pre_equity
                if pre_equity > 0.0
                else 0.0
            )
            early_refill_triggered = should_trigger_right_side_refill(
                enabled=enable_early_refill,
                is_rebalance_day=is_rebalance_day,
                current_regime_score=float(regime.continuous_score),
                prev_5d_regime_score=prev_5d_score,
                target_equity_exposure=float(regime.max_total_exposure),
                held_equity_weight=held_eq_w,
                is_crash=(regime.regime == MarketRegime.CRASH),
                drawdown_halted=bool(dd_state.halt_new_buys),
                min_score_jump=refill_min_jump,
                min_gap=refill_min_gap,
            )
            regime_score_history.append(float(regime.continuous_score))

            position_held_days: dict[str, int] = {}
            for p_code, p_obj in positions.items():
                if p_obj.entry_date in cal_pos_map:
                    position_held_days[p_code] = max(0, cal_idx - cal_pos_map[p_obj.entry_date])
                else:
                    position_held_days[p_code] = 0

            t_iso_dt = _parse_iso_date(t) if (enable_pretrade and min_listing_days > 0) else None
            hard_stop_pct_prof = float(day_profile.hard_stop_pct)
            hard_min_prof = float(getattr(day_profile, "hard_stop_min_pct", 0.04))
            hard_atr_mult_prof = float(day_profile.hard_stop_atr_mult)
            trail_act_pct_prof = float(day_profile.trailing_activate_pct)
            trail_dd_pct_prof = float(day_profile.trailing_drawdown_pct)
            trail_min_prof = float(getattr(day_profile, "trailing_min_pct", 0.035))
            trail_atr_mult_prof = float(day_profile.trailing_atr_mult)

            signals: list[Any] = []
            max_order_notionals: dict[str, float] = {}
            day_hard_stop_codes: set[str] = set()

            # Vectorized daily pretrade / tradability / buy-candidate masks
            if stop_loss_cooldowns:
                day_pretrade_ok = pretrade_static_ok_mat[cal_idx].copy()
                for cd_code, cd in stop_loss_cooldowns.items():
                    if t <= cd.cooldown_until:
                        cd_idx = code_to_item_idx.get(cd_code)
                        if cd_idx is not None:
                            day_pretrade_ok[cd_idx] = False
            else:
                day_pretrade_ok = pretrade_static_ok_mat[cal_idx]

            enough_hist_row = enough_hist_mat[cal_idx]
            eff_score_row = eff_score_mat[cal_idx]
            adv_row = adv20_mat[cal_idx]
            can_buy_row = base_buy_mat[cal_idx] & day_pretrade_ok & enough_hist_row & valid_bar_row

            if enable_composite_reg:
                bm_reg_objs: list[RegimeStatus] = [regime for _ in unique_bms]
            else:
                bm_reg_objs = [
                    style_regimes.get(b, regime) if style_has_slice.get(b, False) else regime
                    for b in unique_bms
                ]
            bm_is_crash_arr = np.array(
                [r.regime == MarketRegime.CRASH for r in bm_reg_objs], dtype=bool
            )
            bm_buy_th_arr = np.array(
                [
                    max(float(r.buy_threshold), 999.0)
                    if r.regime == MarketRegime.CRASH
                    else float(r.buy_threshold)
                    for r in bm_reg_objs
                ],
                dtype=float,
            )
            item_is_crash = np.where(item_use_regime_arr, bm_is_crash_arr[item_bm_idx_arr], False)
            item_buy_th = np.where(item_use_regime_arr, bm_buy_th_arr[item_bm_idx_arr], def_etf_buy_th)
            def_ma_ok = item_use_regime_arr | (adj_close_mat[cal_idx] >= def_ma_ref_mat[cal_idx])
            nonheld_buy_mask = (
                can_buy_row & (~item_is_crash) & (eff_score_row >= item_buy_th) & def_ma_ok
            )

            held_indices: list[int] = []
            held_idx_set: set[int] = set()
            for p_code in positions:
                p_idx = code_to_item_idx.get(p_code)
                if p_idx is not None and valid_bar_row[p_idx]:
                    held_indices.append(p_idx)
                    held_idx_set.add(p_idx)

            has_buy_sig = False
            allow_full_buy_scan = is_rebalance_day or early_refill_triggered
            if allow_full_buy_scan:
                buy_cand_indices = np.flatnonzero(nonheld_buy_mask)
                active_indices: list[int] = list(held_indices)
                for b_i in buy_cand_indices:
                    bi = int(b_i)
                    if bi not in held_idx_set:
                        active_indices.append(bi)
            elif enable_same_day_def:
                def_buy_indices = np.flatnonzero(nonheld_buy_mask & (~item_use_regime_arr))
                active_indices = list(held_indices)
                for b_i in def_buy_indices:
                    bi = int(b_i)
                    if bi not in held_idx_set:
                        active_indices.append(bi)
            else:
                active_indices = held_indices

            # Build _FastSignal ONLY for held positions (+ buy candidates on rebalance/takeover/refill days)
            pos_row = pos_idx_mat[cal_idx]
            base_sell_row = base_sell_mat[cal_idx]
            pit_susp_row = pit_susp_mat[cal_idx]
            adj_row = adj_close_mat[cal_idx]
            ma20_row = ma20_filled_mat[cal_idx]
            def_ma_ref_row = def_ma_ref_mat[cal_idx]

            for item_idx in active_indices:
                item = items[item_idx]
                code = item.code
                pos_idx = int(pos_row[item_idx])
                arr = sym_arrs[item_idx]
                sym_regime = bm_reg_objs[int(item_bm_idx_arr[item_idx])]
                pretrade_can_buy = bool(day_pretrade_ok[item_idx])
                pretrade_blocked = not pretrade_can_buy
                if enable_pretrade and adv_ratio > 0.0:
                    adv_val = float(adv_row[item_idx])
                    if adv_val > 0.0:
                        max_order_notionals[code] = round(adv_val * adv_ratio, 2)

                raw_close = float(rc_row[item_idx])
                pos_obj = positions.get(code)

                if not enough_hist_row[item_idx]:
                    signals.append(
                        _FastSignal(
                            code=code,
                            name=item.name,
                            asset_type=item.asset_type,
                            trade_date=t,
                            price=round(raw_close, 4),
                            action=SignalAction.WAIT,
                            score=0.0,
                            breakdown=_FastBreakdown(),
                            risk=_FastRisk(
                                can_buy_today=False,
                                can_sell_today=True,
                                pretrade_blocked=pretrade_blocked,
                            ),
                            atr_raw=0.0,
                            use_market_regime=item.use_market_regime,
                            benchmark_code=sym_regime.benchmark_code,
                        )
                    )
                    continue

                total_score = float(eff_score_row[item_idx])
                safe_atr_raw = float(arr.atr_raw[pos_idx])
                can_buy_today = bool(can_buy_row[item_idx])
                can_sell_today = bool(base_sell_row[item_idx]) and (not bool(pit_susp_row[item_idx]))

                hard_stop_triggered = False
                trailing_stop_triggered = False
                time_stop_triggered = False
                trailing_activated = False
                hard_stop_price: float | None = None
                trailing_stop_price: float | None = None

                if pos_obj is not None and pos_obj.total_shares > 0:
                    if pos_obj.available_shares <= 0:
                        can_sell_today = False
                    trailing_activated = bool(pos_obj.trailing_activated)
                    avg_cost = float(pos_obj.avg_cost)
                    if avg_cost > 0.0 and raw_close > 0.0:
                        if enable_time_stop:
                            if pos_obj.entry_date in cal_pos_map:
                                held_days = max(0, cal_idx - cal_pos_map[pos_obj.entry_date])
                            else:
                                ed_dt = _parse_iso_date(pos_obj.entry_date)
                                td_dt = t_iso_dt or _parse_iso_date(t)
                                held_days = (td_dt - ed_dt).days if (td_dt and ed_dt) else 0
                        else:
                            held_days = 0
                        (
                            hard_stop_triggered,
                            trailing_stop_triggered,
                            time_stop_triggered,
                            trailing_activated,
                            hard_stop_price,
                            trailing_stop_price,
                        ) = evaluate_position_stops(
                            avg_cost=avg_cost,
                            peak_price=float(pos_obj.peak_price),
                            current_price=raw_close,
                            entry_atr=float(pos_obj.entry_atr),
                            current_atr=safe_atr_raw,
                            already_trailing_activated=trailing_activated,
                            hard_stop_pct=hard_stop_pct_prof,
                            hard_stop_min_pct=hard_min_prof,
                            hard_stop_atr_mult=hard_atr_mult_prof,
                            trailing_activate_pct=trail_act_pct_prof,
                            trailing_drawdown_pct=trail_dd_pct_prof,
                            trailing_min_pct=trail_min_prof,
                            trailing_atr_mult=trail_atr_mult_prof,
                            enable_time_stop=enable_time_stop,
                            held_days=held_days,
                            time_stop_days=time_stop_days,
                            time_stop_min_pnl=time_stop_min_pnl,
                            time_stop_max_score=time_stop_max_score,
                            current_score=total_score,
                        )
                    if trailing_activated:
                        pos_obj.trailing_activated = True

                action = decide_action(
                    total_score=total_score,
                    adj_close=float(adj_row[item_idx]),
                    ma20=float(ma20_row[item_idx]),
                    buy_threshold=float(item_buy_th[item_idx]),
                    sell_threshold=sell_threshold,
                    is_crash_blocked=bool(item_is_crash[item_idx]),
                    position=pos_obj,
                    risk_hard_stop=hard_stop_triggered,
                    risk_trailing_stop=trailing_stop_triggered,
                    risk_time_stop=time_stop_triggered,
                    can_buy_today=can_buy_today,
                    is_defensive=not item.use_market_regime,
                    ma_defensive_ok=(
                        bool(adj_row[item_idx] >= def_ma_ref_row[item_idx])
                        if not item.use_market_regime
                        else None
                    ),
                )

                if hard_stop_triggered:
                    day_hard_stop_codes.add(code)
                if action == SignalAction.BUY and can_buy_today and (
                    allow_full_buy_scan or (enable_same_day_def and not item.use_market_regime)
                ):
                    has_buy_sig = True

                signals.append(
                    _FastSignal(
                        code=code,
                        name=item.name,
                        asset_type=item.asset_type,
                        trade_date=t,
                        price=round(raw_close, 4),
                        action=action,
                        score=total_score,
                        breakdown=_FastBreakdown(),
                        risk=_FastRisk(
                            can_buy_today=can_buy_today,
                            can_sell_today=can_sell_today,
                            hard_stop_triggered=hard_stop_triggered,
                            trailing_stop_triggered=trailing_stop_triggered,
                            time_stop_triggered=time_stop_triggered,
                            trailing_activated=trailing_activated,
                            pretrade_blocked=pretrade_blocked,
                            hard_stop_price=hard_stop_price,
                            trailing_stop_price=trailing_stop_price,
                        ),
                        atr_raw=round(safe_atr_raw, 4),
                        use_market_regime=item.use_market_regime,
                        benchmark_code=sym_regime.benchmark_code,
                    )
                )

            # Defer PRETRADE_GATE risk attribution for excluded non-held blocked symbols
            blocked_excl_mask = valid_bar_row & (~day_pretrade_ok)
            if np.any(blocked_excl_mask):
                if active_indices:
                    blocked_excl_mask = blocked_excl_mask.copy()
                    blocked_excl_mask[active_indices] = False
                b_idx_arr = np.flatnonzero(blocked_excl_mask)
                if len(b_idx_arr) > 0:
                    fast_pretrade_days.append(
                        (cal_idx, b_idx_arr, round(day_profile.max_single_weight * pre_equity, 2))
                    )

            eq_valid_bar_mask = valid_bar_row & item_use_regime_arr
            eq_valid_count_all = int(np.count_nonzero(eq_valid_bar_mask))
            valid_eq_count_pos = int(np.count_nonzero(eq_valid_bar_mask & (eff_score_row > 0.0)))
            has_eq_signals_day = eq_valid_count_all > 0

            rank_map_override: dict[str, int] | None = None
            if allow_full_buy_scan and eq_valid_count_all > 0 and active_indices:
                eq_v_idx = np.flatnonzero(eq_valid_bar_mask)
                eq_order = np.lexsort((code_tiebreak_arr[eq_v_idx], -eff_score_row[eq_v_idx]))
                sorted_eq_idx = eq_v_idx[eq_order]
                rank_arr = np.empty(n_items, dtype=np.int32)
                rank_arr[sorted_eq_idx] = np.arange(1, len(sorted_eq_idx) + 1, dtype=np.int32)
                rank_map_override = {
                    items[idx].code: int(rank_arr[idx])
                    for idx in active_indices
                    if item_use_regime_arr[idx]
                }
            elif allow_full_buy_scan:
                rank_map_override = {}

            pos_in_all = prepared.all_cal_idx.get(t)
            need_corr = (
                enable_corr_pen
                and (not dd_state.halt_new_buys)
                and has_buy_sig
                and pos_in_all is not None
            )
            need_cov = (
                enable_vol_tgt and (bool(positions) or has_buy_sig) and pos_in_all is not None
            )
            if (need_corr or need_cov) and pos_in_all is not None:
                corr_df, cov_df = _compute_local_corr_cov(
                    need_corr=need_corr,
                    need_cov=need_cov,
                    pos_in_all=pos_in_all,
                    eff_config=eff_config,
                    valid_eq_count_pos=valid_eq_count_pos,
                    positions=positions,
                    valid_bar_row=valid_bar_row,
                    eff_score_row=eff_score_row,
                    code_tiebreak_arr=code_tiebreak_arr,
                    items=items,
                    code_to_col=code_to_col,
                    prepared=prepared,
                    corr_lookback=corr_lookback,
                    corr_min_obs=corr_min_obs,
                    vol_lookback=vol_lookback,
                    vol_min_obs=vol_min_obs,
                )
            else:
                corr_df = None
                cov_df = None

            orders = allocate_orders(
                signals=signals,
                summary=summary,
                regime=regime,
                config=eff_config,
                fee_config=fee_config,
                profile=day_profile,
                style_regimes=style_regimes,
                corr_matrix=corr_df,
                drawdown_guard=dd_state,
                cov_matrix=cov_df,
                industries=cached_pit_industries,
                max_order_notionals=max_order_notionals or None,
                risk_events=risk_events,
                executable_only=True,
                is_rebalance_day=is_rebalance_day,
                early_refill_triggered=early_refill_triggered,
                position_held_days=position_held_days,
                rank_map_override=rank_map_override,
                valid_eq_count_override=valid_eq_count_pos,
                equity_ranked_count_override=eq_valid_count_all,
                has_equity_signals_override=has_eq_signals_day,
            )

            # 5. Queue executable orders for day t+1 open/vwap
            if carried_sells and signals:
                sig_action_map = {s.code: s.action for s in signals}
                for c_code, (_, _, c_is_hard) in list(carried_sells.items()):
                    if not c_is_hard and sig_action_map.get(c_code) in (
                        SignalAction.BUY,
                        SignalAction.HOLD,
                    ):
                        carried_sells.pop(c_code, None)

            pending_orders = [
                p for p in orders if p.executable and p.side is not None and p.delta_shares != 0
            ]
            pending_hard_stop_codes = {
                p.code
                for p in pending_orders
                if p.side == OrderSide.SELL and p.code in day_hard_stop_codes
            }

            # 6. End-of-day mark-to-market & long-suspension tracking
            post_mv = 0.0
            for code, p in positions.items():
                c_idx = code_to_item_idx.get(code)
                arr_p = prepared.symbol_arrays.get(code)
                p_pos_idx = arr_p.date_to_pos.get(t) if arr_p is not None else None
                is_susp_eod = (
                    (p_pos_idx is None)
                    or bool(arr_p is not None and arr_p.is_exec_suspended[p_pos_idx])
                    or (_pit_status_on(code, t) == "SUSPENDED")
                )
                if is_susp_eod:
                    consecutive_suspended_days[code] = consecutive_suspended_days.get(code, 0) + 1
                    if consecutive_suspended_days[code] >= eff_long_susp_days:
                        long_suspended_position_days += 1
                else:
                    consecutive_suspended_days[code] = 0
                if c_idx is not None and last_known_close_arr[c_idx] > 0.0:
                    mk_px = float(last_known_close_arr[c_idx])
                else:
                    mk_px = last_known_close.get(code, p.avg_cost)
                post_mv += p.total_shares * mk_px
            for stale_c in list(consecutive_suspended_days.keys()):
                if stale_c not in positions:
                    consecutive_suspended_days.pop(stale_c, None)
            post_mv = round(post_mv, 2)
            equity = round(cash + post_mv, 2)
            nav = equity / initial_capital
            pos_ratio = (post_mv / equity) if equity > 0.0 else 0.0
            if equity > equity_peak:
                equity_peak = equity
            drawdown = ((equity_peak - equity) / equity_peak) if equity_peak > 0.0 else 0.0
            drawdown = min(1.0, max(0.0, drawdown))

            equity_curve.append(
                {
                    "trade_date": t,
                    "equity": equity,
                    "nav": round(nav, 6),
                    "cash": round(cash, 2),
                    "position_ratio": round(pos_ratio, 6),
                    "benchmark_nav": round(bench_nav.get(t, 1.0), 6),
                    "buy_hold_nav": round(bh_nav.get(t, 1.0), 6),
                    "ma20_nav": round(ma20_nav.get(t, 1.0), 6),
                    "drawdown": round(drawdown, 6),
                    "regime": regime.regime.value,
                    "regime_exposure": round(float(regime.max_total_exposure), 4),
                    "breadth_ma20": round(float(day_b20), 4) if day_b20 is not None else None,
                    "breadth_ma60": round(float(day_b60), 4) if day_b60 is not None else None,
                    "is_rebalance_day": bool(is_rebalance_day),
                    "effective_profile": dd_state.effective_profile,
                }
            )

        return _assemble_backtest_result(
            calendar=calendar,
            items=items,
            prepared=prepared,
            equity_curve=equity_curve,
            trades=trades,
            risk_events=risk_events,
            fast_pretrade_days=fast_pretrade_days,
            initial_capital=initial_capital,
            fill_mode=fill_mode,
            profile_name=profile_name,
            eff_scoring_mode=eff_scoring_mode,
            total_dividend_tax=total_dividend_tax,
            missed_sell_count=missed_sell_count,
            carried_sell_filled_count=carried_sell_filled_count,
            carried_sell_expired_count=carried_sell_expired_count,
            partial_fill_count=partial_fill_count,
            volume_capped_count=volume_capped_count,
            delisted_forced_exit_count=delisted_forced_exit_count,
            long_suspended_position_days=long_suspended_position_days,
            eff_delist_haircut=eff_delist_haircut,
            eff_long_susp_days=eff_long_susp_days,
        )
