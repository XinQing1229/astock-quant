from __future__ import annotations

from astock_quant.data.symbol import (
    resolve_lot_rule,
    round_buy_shares,
)
from astock_quant.models import (
    MarketRegime,
    OrderPlan,
    OrderSide,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.allocator_helpers import (
    _CAP_EXCEEDED_WAIT_WARNING,
    _INSUFFICIENT_LOT_CASH_WARNING,
    _NO_AVG_DOWN_REASON,
    _REGIME_FULL_WAIT_WARNING,
    _AllocContext,
    _allocate_target_additions,
    _dedupe,
    _effective_rebalance_deadband,
    _format_deadband_reason,
    _make_exec_plan,
    _position_pnl_pct,
    _record_risk_event,
    _ref_price,
    _resolve_style_regime,
)
from astock_quant.portfolio.fees import calculate_fees, max_affordable_shares
from astock_quant.portfolio.risk_model import (
    compute_correlated_cluster_weight,
    compute_correlation_discounts,
    compute_effective_vol_cap,
)


def _run_step2_classify_signals(ctx: _AllocContext) -> None:
    """Step 2: Classify remaining signals & block filters."""
    for sig in ctx.signals:
        if sig.code in ctx.handled_codes:
            continue

        pos = ctx.pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_mv = current_shares * price
        current_weight = (current_mv / ctx.total_equity) if ctx.total_equity > 0 else 0.0

        if pos is not None:
            ctx.post_sell_weights[sig.code] = current_weight
            ctx.post_sell_use_regime[sig.code] = bool(sig.use_market_regime)

        if (
            ((sig.use_market_regime and ctx.allow_equity_buy) or ((not sig.use_market_regime) and ctx.allow_defensive_buy))
            and sig.action == SignalAction.BUY
            and sig.risk.can_buy_today
        ):
            if sig.code in ctx.protected_set:
                prot_msg = "脱池保护态持仓：禁止新增买入或加仓，仅允许风控止损/减仓退出"
                if not ctx.fast_mode:
                    ctx.plans.append(
                        OrderPlan(
                            code=sig.code,
                            name=sig.name,
                            asset_type=sig.asset_type,
                            action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                            side=None,
                            score=sig.score,
                            current_shares=current_shares,
                            available_shares=available_shares,
                            target_shares=current_shares,
                            delta_shares=0,
                            ref_price=price,
                            est_gross_amount=0.0,
                            est_fee=0.0,
                            est_net_cash=0.0,
                            current_weight=current_weight,
                            target_weight=current_weight,
                            executable=False,
                            reasons=_dedupe([*sig.breakdown.reasons, prot_msg]),
                            warnings=_dedupe([*sig.risk.warnings, prot_msg]),
                            hard_stop_price=sig.risk.hard_stop_price,
                            trailing_stop_price=sig.risk.trailing_stop_price,
                            next_buy_trigger_price=sig.next_buy_trigger_price,
                            next_sell_trigger_price=sig.next_sell_trigger_price,
                        )
                    )
                _record_risk_event(
                    ctx.risk_events,
                    trade_date=sig.trade_date or ctx.event_trade_date,
                    code=sig.code,
                    rule_name="PROTECTED_HOLDING_NO_BUY",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=0.0,
                    detail="" if ctx.fast_mode else prot_msg,
                    fast_construct=ctx.fast_mode,
                )
                ctx.handled_codes.add(sig.code)
                continue

            if sig.use_market_regime and ctx.drawdown_guard is not None and ctx.drawdown_guard.halt_new_buys:
                guard_msg = ctx.drawdown_guard.message or "触发账户回撤熔断，暂停新开仓"
                if not ctx.fast_mode:
                    ctx.plans.append(
                        OrderPlan(
                            code=sig.code,
                            name=sig.name,
                            asset_type=sig.asset_type,
                            action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                            side=None,
                            score=sig.score,
                            current_shares=current_shares,
                            available_shares=available_shares,
                            target_shares=current_shares,
                            delta_shares=0,
                            ref_price=price,
                            est_gross_amount=0.0,
                            est_fee=0.0,
                            est_net_cash=0.0,
                            current_weight=current_weight,
                            target_weight=current_weight,
                            executable=False,
                            reasons=_dedupe([*sig.breakdown.reasons, guard_msg]),
                            warnings=_dedupe([*sig.risk.warnings, guard_msg]),
                            hard_stop_price=sig.risk.hard_stop_price,
                            trailing_stop_price=sig.risk.trailing_stop_price,
                            next_buy_trigger_price=sig.next_buy_trigger_price,
                            next_sell_trigger_price=sig.next_sell_trigger_price,
                        )
                    )
                _record_risk_event(
                    ctx.risk_events,
                    trade_date=sig.trade_date or ctx.event_trade_date,
                    code=sig.code,
                    rule_name="DRAWDOWN_HALT",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=round(ctx.active_profile.max_single_weight * ctx.total_equity, 2),
                    detail="" if ctx.fast_mode else guard_msg,
                    fast_construct=ctx.fast_mode,
                )
                ctx.handled_codes.add(sig.code)
                continue

            if sig.use_market_regime and ctx.style_by_bm:
                bm_code, st_reg = _resolve_style_regime(
                    sig.code, sig.asset_type, sig.name, sig, ctx.style_by_bm, ctx.config
                )
                if st_reg is not None and (
                    st_reg.regime == MarketRegime.CRASH or st_reg.max_total_exposure <= 1e-9
                ):
                    crash_msg = f"风格基准({bm_code})处于极端下跌(CRASH)，暂停新开仓"
                    if not ctx.fast_mode:
                        ctx.plans.append(
                            OrderPlan(
                                code=sig.code,
                                name=sig.name,
                                asset_type=sig.asset_type,
                                action=SignalAction.HOLD if pos is not None else SignalAction.WAIT,
                                side=None,
                                score=sig.score,
                                current_shares=current_shares,
                                available_shares=available_shares,
                                target_shares=current_shares,
                                delta_shares=0,
                                ref_price=price,
                                est_gross_amount=0.0,
                                est_fee=0.0,
                                est_net_cash=0.0,
                                current_weight=current_weight,
                                target_weight=current_weight,
                                executable=False,
                                reasons=_dedupe([*sig.breakdown.reasons, crash_msg]),
                                warnings=_dedupe([*sig.risk.warnings, crash_msg]),
                                hard_stop_price=sig.risk.hard_stop_price,
                                trailing_stop_price=sig.risk.trailing_stop_price,
                                next_buy_trigger_price=sig.next_buy_trigger_price,
                                next_sell_trigger_price=sig.next_sell_trigger_price,
                            )
                        )
                    _record_risk_event(
                        ctx.risk_events,
                        trade_date=sig.trade_date or ctx.event_trade_date,
                        code=sig.code,
                        rule_name="STYLE_CRASH_BLOCK",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(ctx.active_profile.max_single_weight * ctx.total_equity, 2),
                        detail="" if ctx.fast_mode else crash_msg,
                        fast_construct=ctx.fast_mode,
                    )
                    ctx.handled_codes.add(sig.code)
                    continue

            if pos is not None:
                pnl_pct = _position_pnl_pct(pos, price)
                if pnl_pct < ctx.config.strategy.no_average_down_pnl:
                    if not ctx.fast_mode:
                        ctx.plans.append(
                            OrderPlan(
                                code=sig.code,
                                name=sig.name,
                                asset_type=sig.asset_type,
                                action=SignalAction.HOLD,
                                side=None,
                                score=sig.score,
                                current_shares=current_shares,
                                available_shares=available_shares,
                                target_shares=current_shares,
                                delta_shares=0,
                                ref_price=price,
                                est_gross_amount=0.0,
                                est_fee=0.0,
                                est_net_cash=0.0,
                                current_weight=current_weight,
                                target_weight=current_weight,
                                executable=False,
                                reasons=_dedupe([*sig.breakdown.reasons, _NO_AVG_DOWN_REASON]),
                                warnings=_dedupe(list(sig.risk.warnings)),
                                hard_stop_price=sig.risk.hard_stop_price,
                                trailing_stop_price=sig.risk.trailing_stop_price,
                                next_buy_trigger_price=sig.next_buy_trigger_price,
                                next_sell_trigger_price=sig.next_sell_trigger_price,
                            )
                        )
                    # Only record a risk event when portfolio actually has spare cash, exposure budget,
                    # and headroom exceeding deadband + 1 minimum lot (avoids phantom attribution drag).
                    eff_single_cap_nad = (
                        ctx.active_profile.max_single_weight if sig.use_market_regime else ctx.def_max_single
                    )
                    single_headroom = max(0.0, eff_single_cap_nad - current_weight)
                    if sig.use_market_regime:
                        cur_sleeve_w = sum(
                            w for c, w in ctx.post_sell_weights.items() if ctx.post_sell_use_regime.get(c, True)
                        )
                        budget_headroom = max(0.0, ctx.regime_cap - cur_sleeve_w)
                    else:
                        cur_sleeve_w = sum(
                            w for c, w in ctx.post_sell_weights.items() if not ctx.post_sell_use_regime.get(c, True)
                        )
                        def_cap_nad = min(ctx.def_max_total, max(0.0, 1.0 - ctx.regime_cap))
                        budget_headroom = max(0.0, def_cap_nad - cur_sleeve_w)
                    cash_headroom = (ctx.projected_cash / ctx.total_equity) if ctx.total_equity > 0.0 else 0.0
                    actual_add_w = min(single_headroom, budget_headroom, cash_headroom)
                    eff_db_nad = _effective_rebalance_deadband(sig, ctx.config)
                    lot_rule_nad = resolve_lot_rule(sig.code, sig.asset_type)
                    min_lot_notional_nad = float(lot_rule_nad.min_buy_shares) * price
                    actual_notional_nad = round(actual_add_w * ctx.total_equity, 2)
                    if (
                        actual_add_w >= eff_db_nad
                        and actual_notional_nad >= min_lot_notional_nad
                        and min_lot_notional_nad > 0.0
                    ):
                        _record_risk_event(
                            ctx.risk_events,
                            trade_date=sig.trade_date or ctx.event_trade_date,
                            code=sig.code,
                            rule_name="NO_AVERAGE_DOWN",
                            action_taken="BLOCK_BUY",
                            ref_price=price,
                            notional_amount=actual_notional_nad,
                            detail="" if ctx.fast_mode else _NO_AVG_DOWN_REASON,
                            fast_construct=ctx.fast_mode,
                        )
                    ctx.handled_codes.add(sig.code)
                    continue

            ctx.buy_candidates.append(sig)
            ctx.candidate_current_weights[sig.code] = current_weight
            continue

        if sig.risk.pretrade_blocked:
            _record_risk_event(
                ctx.risk_events,
                trade_date=sig.trade_date or ctx.event_trade_date,
                code=sig.code,
                rule_name="PRETRADE_GATE",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(
                    max(0.0, ctx.active_profile.max_single_weight - current_weight) * ctx.total_equity,
                    2,
                ),
                detail="" if ctx.fast_mode else "；".join(sig.risk.block_reasons[:2]),
                fast_construct=ctx.fast_mode,
            )

        # Held non-BUY (or buy blocked by risk) -> HOLD; non-held -> WAIT.
        if not ctx.fast_mode:
            if pos is not None:
                warnings = _dedupe([*sig.risk.block_reasons, *sig.risk.warnings])
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=_dedupe(list(sig.breakdown.reasons)),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            else:
                warnings = _dedupe([*sig.risk.block_reasons, *sig.risk.warnings])
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=_dedupe(list(sig.breakdown.reasons)),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        ctx.handled_codes.add(sig.code)


def _run_step25_rank_entry_and_presize(ctx: _AllocContext) -> None:
    """Step 2.5: Rank Entry Filter & Top-K Slot Pre-Sizing."""
    filter_tradable_entry = bool(getattr(ctx.config.strategy, "filter_tradable_before_rank", False))
    active_held_codes = {code for code, w in ctx.post_sell_weights.items() if w > 1e-9}
    active_equity_held_codes = {
        code
        for code, w in ctx.post_sell_weights.items()
        if w > 1e-9 and ctx.post_sell_use_regime.get(code, True)
    }
    held_industry_counts: dict[str, int] = {}
    if ctx.industries:
        for code in active_held_codes:
            ind_val = str(ctx.industries.get(code, "") or "").strip()
            if ind_val:
                held_industry_counts[ind_val] = held_industry_counts.get(ind_val, 0) + 1

    held_buy_candidates: list[SignalResult] = []
    new_buy_candidates: list[SignalResult] = []
    defensive_buy_candidates: list[SignalResult] = []
    raw_new_equity_candidates: list[SignalResult] = []
    for sig in sorted(ctx.buy_candidates, key=lambda s: (-s.score, s.code)):
        if not sig.use_market_regime:
            defensive_buy_candidates.append(sig)
            continue
        if sig.code in active_held_codes:
            held_buy_candidates.append(sig)
            continue
        raw_new_equity_candidates.append(sig)

    def _emit_step25_wait(sig: SignalResult, price: float, msg: str, rule_name: str, notional: float) -> None:
        if not ctx.fast_mode:
            ctx.plans.append(
                OrderPlan(
                    code=sig.code,
                    name=sig.name,
                    asset_type=sig.asset_type,
                    action=SignalAction.WAIT,
                    side=None,
                    score=sig.score,
                    current_shares=0,
                    available_shares=0,
                    target_shares=0,
                    delta_shares=0,
                    ref_price=price,
                    est_gross_amount=0.0,
                    est_fee=0.0,
                    est_net_cash=0.0,
                    current_weight=0.0,
                    target_weight=0.0,
                    executable=False,
                    reasons=_dedupe([*sig.breakdown.reasons, msg]),
                    warnings=_dedupe([*sig.risk.warnings, msg]),
                    hard_stop_price=sig.risk.hard_stop_price,
                    trailing_stop_price=sig.risk.trailing_stop_price,
                    next_buy_trigger_price=sig.next_buy_trigger_price,
                    next_sell_trigger_price=sig.next_sell_trigger_price,
                )
            )
        _record_risk_event(
            ctx.risk_events,
            trade_date=sig.trade_date or ctx.event_trade_date,
            code=sig.code,
            rule_name=rule_name,
            action_taken="BLOCK_BUY",
            ref_price=price,
            notional_amount=round(notional, 2),
            detail="" if ctx.fast_mode else msg,
            fast_construct=ctx.fast_mode,
        )
        ctx.handled_codes.add(sig.code)

    if filter_tradable_entry:
        # Section 3.2: Entry-only structural filter (1-lot cap, industry count cap, safety floor) before Top-K
        struct_tradable_new: list[SignalResult] = []
        for sig in raw_new_equity_candidates:
            price = _ref_price(sig, None)
            rule_s = resolve_lot_rule(sig.code, sig.asset_type)
            min_lot_notional = float(rule_s.min_buy_shares) * price
            one_lot_w = (min_lot_notional / ctx.total_equity) if (price > 0.0 and ctx.total_equity > 0.0) else 0.0
            if one_lot_w > ctx.active_profile.max_single_weight + 1e-9:
                msg = (
                    f"1手金额超出单标的/组合仓位上限"
                    f"（起买{rule_s.min_buy_shares}股¥{min_lot_notional:,.0f}，占比{one_lot_w:.1%} > 单标上限{ctx.active_profile.max_single_weight:.0%}），暂不开仓"
                )
                _emit_step25_wait(sig, price, msg, "ONE_LOT_EXCEEDS_CAP", min_lot_notional)
                continue
            ind_val = str(ctx.industries.get(sig.code, "") or "").strip() if ctx.industries else ""
            if ctx.max_ind_pos > 0 and ind_val and held_industry_counts.get(ind_val, 0) >= ctx.max_ind_pos:
                msg = f"同行业({ind_val})持仓只数已达上限({ctx.max_ind_pos}只)，暂不开新仓"
                _emit_step25_wait(sig, price, msg, "INDUSTRY_COUNT_CAP", min_lot_notional)
                continue
            raw_rank = ctx.rank_map.get(sig.code, 999999)
            if ctx.use_rank_hyst and ctx.exit_rank_top_k > 0 and raw_rank > ctx.exit_rank_top_k:
                msg = f"全池排名第{raw_rank}名，超出入场安全底线(Top{ctx.exit_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", ctx.active_profile.max_single_weight * ctx.total_equity
                )
                continue
            struct_tradable_new.append(sig)

        for t_rank, sig in enumerate(struct_tradable_new, start=1):
            price = _ref_price(sig, None)
            if ctx.use_rank_hyst and ctx.enter_rank_top_k > 0 and t_rank > ctx.enter_rank_top_k:
                msg = f"可买池排名第{t_rank}名，超出新开仓门槛(Top{ctx.enter_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", ctx.active_profile.max_single_weight * ctx.total_equity
                )
                continue
            if ctx.max_pos > 0 and len(active_equity_held_codes) >= ctx.max_pos:
                msg = f"当前持仓已达上限({ctx.max_pos}只)，暂不开新仓"
                _emit_step25_wait(
                    sig, price, msg, "MAX_POSITIONS_CAP", ctx.active_profile.max_single_weight * ctx.total_equity
                )
                continue
            new_buy_candidates.append(sig)
    else:
        for sig in raw_new_equity_candidates:
            rank = ctx.rank_map.get(sig.code, 999999)
            price = _ref_price(sig, None)
            if ctx.use_rank_hyst and ctx.enter_rank_top_k > 0 and rank > ctx.enter_rank_top_k:
                msg = f"全池排名第{rank}名，超出新开仓门槛(Top{ctx.enter_rank_top_k})，暂不开仓"
                _emit_step25_wait(
                    sig, price, msg, "RANK_ENTER_FILTER", ctx.active_profile.max_single_weight * ctx.total_equity
                )
                continue
            if ctx.max_pos > 0 and len(active_equity_held_codes) >= ctx.max_pos:
                msg = f"当前持仓已达上限({ctx.max_pos}只)，暂不开新仓"
                _emit_step25_wait(
                    sig, price, msg, "MAX_POSITIONS_CAP", ctx.active_profile.max_single_weight * ctx.total_equity
                )
                continue
            new_buy_candidates.append(sig)

    ctx.buy_candidates = [*held_buy_candidates, *new_buy_candidates, *defensive_buy_candidates]
    if ctx.max_pos > 0 and new_buy_candidates:
        open_slots = max(0, ctx.max_pos - len(active_equity_held_codes))
        tentative_ind_counts = dict(held_industry_counts)
        waterfill_new: list[SignalResult] = []
        for sig in new_buy_candidates:
            if len(waterfill_new) >= open_slots:
                break
            ind_val = str(ctx.industries.get(sig.code, "") or "").strip() if ctx.industries else ""
            if ctx.max_ind_pos > 0 and ind_val and tentative_ind_counts.get(ind_val, 0) >= ctx.max_ind_pos:
                continue
            px = _ref_price(sig, None)
            rule_w = resolve_lot_rule(sig.code, sig.asset_type)
            one_lot_w = (float(rule_w.min_buy_shares) * px / ctx.total_equity) if (px > 0 and ctx.total_equity > 0) else 0.0
            if one_lot_w > ctx.active_profile.max_single_weight + 1e-9:
                continue
            waterfill_new.append(sig)
            if ind_val:
                tentative_ind_counts[ind_val] = tentative_ind_counts.get(ind_val, 0) + 1
        ctx.waterfill_candidates = [*held_buy_candidates, *waterfill_new, *defensive_buy_candidates]
    else:
        ctx.waterfill_candidates = [*held_buy_candidates, *new_buy_candidates, *defensive_buy_candidates]

    ctx.equity_waterfill = [s for s in ctx.waterfill_candidates if s.use_market_regime]
    ctx.defensive_waterfill = [s for s in ctx.waterfill_candidates if not s.use_market_regime]


def _run_step17_vol_budget_and_deadband(ctx: _AllocContext) -> None:
    """Step 1.7: Volatility targeting budget scaling, waterfill, deadband pre-filter & reflow."""
    current_total_held_weight = sum(ctx.post_sell_weights.values())
    current_regime_held_weight = sum(
        w for code, w in ctx.post_sell_weights.items() if ctx.post_sell_use_regime.get(code, True)
    )

    effective_overall_cap = 1.0
    has_equity_vol_inputs = (
        any(w > 1e-9 and ctx.post_sell_use_regime.get(c, True) for c, w in ctx.post_sell_weights.items())
        or bool(ctx.equity_waterfill)
    )
    if (
        ctx.config.strategy.enable_vol_targeting
        and ctx.cov_matrix is not None
        and not ctx.cov_matrix.empty
        and (any(w > 1e-9 for w in ctx.post_sell_weights.values()) or ctx.waterfill_candidates)
    ):
        if has_equity_vol_inputs:
            vol_weights = {
                c: w
                for c, w in ctx.post_sell_weights.items()
                if w > 1e-9 and ctx.post_sell_use_regime.get(c, True)
            }
            vol_cands = ctx.equity_waterfill
        else:
            vol_weights = {c: w for c, w in ctx.post_sell_weights.items() if w > 1e-9}
            vol_cands = ctx.waterfill_candidates
        cand_slot = min(
            ctx.active_profile.max_single_weight,
            1.0 / max(1, len(vol_cands) + len(vol_weights)),
        )
        for sig in vol_cands:
            vol_weights[sig.code] = max(vol_weights.get(sig.code, 0.0), cand_slot)

        vol_scale, port_ann_vol = compute_effective_vol_cap(
            weights=vol_weights,
            cov_matrix=ctx.cov_matrix,
            target_annual_vol=ctx.active_profile.target_annual_vol,
            annual_days=252,
            normalize_weights=True,
        )
        effective_overall_cap = vol_scale
        if vol_scale < 0.9999:
            _record_risk_event(
                ctx.risk_events,
                trade_date=ctx.event_trade_date,
                code="PORTFOLIO",
                rule_name="VOL_TARGETING",
                action_taken="VOL_SCALE",
                ref_price=port_ann_vol,
                notional_amount=round(max(0.0, 1.0 - effective_overall_cap) * ctx.total_equity, 2),
                detail=(
                    f"组合预期年化波动率 {port_ann_vol:.1%} > 目标 {ctx.active_profile.target_annual_vol:.1%}，"
                    f"权益预算上限缩放至 {effective_overall_cap:.1%}"
                ),
            )

    max_equity_exposure = max(0.0, float(ctx.regime.max_total_exposure))
    current_defensive_held_weight = max(0.0, current_total_held_weight - current_regime_held_weight)
    equity_exposure_cap = min(max_equity_exposure, effective_overall_cap)
    if ctx.has_equity_signals:
        defensive_sleeve_cap = min(
            ctx.def_max_total,
            max(0.0, 1.0 - equity_exposure_cap),
        )
        total_portfolio_cap = min(1.0, equity_exposure_cap + defensive_sleeve_cap)
    else:
        defensive_sleeve_cap = min(ctx.def_max_total, effective_overall_cap)
        total_portfolio_cap = defensive_sleeve_cap
    ctx.defensive_add_budget = max(0.0, defensive_sleeve_cap - current_defensive_held_weight)
    ctx.overall_add_budget = max(0.0, total_portfolio_cap - current_total_held_weight)
    ctx.regime_add_budget = max(0.0, equity_exposure_cap - current_regime_held_weight)

    if (
        ctx.config.strategy.enable_correlation_penalty
        and ctx.corr_matrix is not None
        and not ctx.corr_matrix.empty
        and ctx.buy_candidates
    ):
        held_codes_after_sells = {
            code for code, w in ctx.post_sell_weights.items() if w > 1e-9
        }
        ctx.corr_discounts, ctx.corr_notes = compute_correlation_discounts(
            candidates=ctx.buy_candidates,
            held_codes=held_codes_after_sells,
            corr_matrix=ctx.corr_matrix,
            threshold=ctx.config.strategy.correlation_threshold,
            min_discount=ctx.config.strategy.correlation_discount_min,
        )

    ctx.target_additions = _allocate_target_additions(
        candidates=ctx.equity_waterfill,
        current_weights={s.code: ctx.candidate_current_weights.get(s.code, 0.0) for s in ctx.equity_waterfill},
        max_single_weight=ctx.active_profile.max_single_weight,
        regime_add_budget=ctx.regime_add_budget,
        overall_add_budget=ctx.overall_add_budget,
        corr_discounts=ctx.corr_discounts,
    )
    if (
        ctx.enable_def_rollover
        and ctx.regime.regime in (MarketRegime.BEAR, MarketRegime.CRASH)
        and ctx.defensive_waterfill
        and (len(ctx.defensive_waterfill) * ctx.def_max_single < defensive_sleeve_cap - 1e-6)
    ):
        ctx.eff_def_max_single = max(ctx.def_max_single, min(ctx.def_rollover_max_single, defensive_sleeve_cap))

    if ctx.defensive_waterfill and ctx.defensive_add_budget > 1e-9:
        def_alloc = _allocate_target_additions(
            candidates=ctx.defensive_waterfill,
            current_weights={s.code: ctx.candidate_current_weights.get(s.code, 0.0) for s in ctx.defensive_waterfill},
            max_single_weight=ctx.eff_def_max_single,
            regime_add_budget=ctx.defensive_add_budget,
            overall_add_budget=min(ctx.overall_add_budget, ctx.defensive_add_budget),
            corr_discounts=ctx.corr_discounts,
        )
        ctx.target_additions.update(def_alloc)

    # Pre-filter held candidates suppressed by deadband, then reflow freed budget (2nd pass).
    waterfill_codes = {s.code for s in ctx.waterfill_candidates}
    for sig in ctx.buy_candidates:
        pos = ctx.pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_weight = ctx.candidate_current_weights.get(sig.code, 0.0)
        planned_add = ctx.target_additions.get(sig.code, 0.0)
        eff_single_cap_prefilter = (
            ctx.active_profile.max_single_weight if sig.use_market_regime else ctx.eff_def_max_single
        )
        tentative_target = min(eff_single_cap_prefilter, current_weight + planned_add)
        eff_deadband = _effective_rebalance_deadband(sig, ctx.config)

        if (
            current_shares > 0
            and sig.code in waterfill_codes
            and abs(tentative_target - current_weight) < eff_deadband
        ):
            if not ctx.fast_mode:
                reasons = _dedupe([*sig.breakdown.reasons, _format_deadband_reason(eff_deadband)])
                warnings = _dedupe(
                    [*sig.risk.warnings, ctx.corr_notes[sig.code]]
                    if sig.code in ctx.corr_notes
                    else list(sig.risk.warnings)
                )
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            ctx.handled_codes.add(sig.code)
        else:
            ctx.active_buy_candidates.append(sig)

    active_codes = {s.code for s in ctx.active_buy_candidates}
    active_waterfill = [s for s in ctx.waterfill_candidates if s.code in active_codes]
    if len(active_waterfill) < len(ctx.waterfill_candidates):
        if active_waterfill:
            act_eq = [s for s in active_waterfill if s.use_market_regime]
            act_def = [s for s in active_waterfill if not s.use_market_regime]
            ctx.target_additions = _allocate_target_additions(
                candidates=act_eq,
                current_weights={s.code: ctx.candidate_current_weights.get(s.code, 0.0) for s in act_eq},
                max_single_weight=ctx.active_profile.max_single_weight,
                regime_add_budget=ctx.regime_add_budget,
                overall_add_budget=ctx.overall_add_budget,
                corr_discounts=ctx.corr_discounts,
            )
            if act_def and ctx.defensive_add_budget > 1e-9:
                ctx.target_additions.update(
                    _allocate_target_additions(
                        candidates=act_def,
                        current_weights={s.code: ctx.candidate_current_weights.get(s.code, 0.0) for s in act_def},
                        max_single_weight=ctx.eff_def_max_single,
                        regime_add_budget=ctx.defensive_add_budget,
                        overall_add_budget=min(ctx.overall_add_budget, ctx.defensive_add_budget),
                        corr_discounts=ctx.corr_discounts,
                    )
                )
        else:
            ctx.target_additions = {}


def _run_step3_greedy_placement(ctx: _AllocContext) -> None:
    """Step 3: Dynamic anchor greedy placement by score descending."""
    remaining_overall_budget = ctx.overall_add_budget
    remaining_regime_budget = min(ctx.regime_add_budget, ctx.overall_add_budget)
    remaining_defensive_budget = min(ctx.defensive_add_budget, ctx.overall_add_budget)
    max_daily_turnover = max(0.0, float(ctx.config.strategy.max_daily_turnover))
    # Enforce strict two-sided daily turnover cap: sell_weight_used + buy_weight_used <= max_daily_turnover
    remaining_buy_turnover = max(0.0, max_daily_turnover - ctx.sell_weight_used)
    if ctx.same_day_def_active:
        remaining_buy_turnover = max(
            remaining_buy_turnover,
            min(ctx.deleverage_freed_weight, remaining_defensive_budget),
        )

    active_weights: dict[str, float] = {
        code: w for code, w in ctx.post_sell_weights.items() if w > 1e-9
    }
    equity_active_codes: set[str] = {
        code for code, w in active_weights.items() if ctx.post_sell_use_regime.get(code, True)
    }
    industry_weights: dict[str, float] = {}
    industry_counts: dict[str, int] = {}
    if ctx.industries:
        for code, w in active_weights.items():
            ind = str(ctx.industries.get(code, "") or "").strip()
            if ind:
                industry_weights[ind] = industry_weights.get(ind, 0.0) + w
                industry_counts[ind] = industry_counts.get(ind, 0) + 1

    cluster_limit = (
        ctx.active_profile.max_single_weight * float(ctx.config.strategy.max_correlated_cluster_mult)
    )

    for sig in sorted(ctx.active_buy_candidates, key=lambda s: (-s.score, s.code)):
        pos = ctx.pos_map.get(sig.code)
        price = _ref_price(sig, pos)
        current_shares = pos.total_shares if pos else 0
        available_shares = pos.available_shares if pos else 0
        current_mv = current_shares * price
        current_weight = (current_mv / ctx.total_equity) if ctx.total_equity > 0 else 0.0

        reasons = [] if ctx.fast_mode else _dedupe(list(sig.breakdown.reasons))
        warnings = (
            []
            if ctx.fast_mode
            else _dedupe(
                [*sig.risk.warnings, ctx.corr_notes[sig.code]]
                if sig.code in ctx.corr_notes
                else list(sig.risk.warnings)
            )
        )
        ind = str(ctx.industries.get(sig.code, "") or "").strip() if ctx.industries else ""
        is_new_entry = (sig.code not in active_weights) and (current_shares == 0)

        if sig.use_market_regime and is_new_entry and ctx.max_pos > 0 and len(equity_active_codes) >= ctx.max_pos:
            cap_msg = f"当前持仓已达上限({ctx.max_pos}只)，暂不开新仓"
            if not ctx.fast_mode:
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, cap_msg]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            _record_risk_event(
                ctx.risk_events,
                trade_date=sig.trade_date or ctx.event_trade_date,
                code=sig.code,
                rule_name="MAX_POSITIONS_CAP",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(100.0 * price, 2),
                detail="" if ctx.fast_mode else cap_msg,
                fast_construct=ctx.fast_mode,
            )
            continue

        if is_new_entry and ctx.max_ind_pos > 0 and ind and industry_counts.get(ind, 0) >= ctx.max_ind_pos:
            ind_msg = f"同行业({ind})持仓只数已达上限({ctx.max_ind_pos}只)，暂不开新仓"
            if not ctx.fast_mode:
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, ind_msg]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            _record_risk_event(
                ctx.risk_events,
                trade_date=sig.trade_date or ctx.event_trade_date,
                code=sig.code,
                rule_name="INDUSTRY_COUNT_CAP",
                action_taken="BLOCK_BUY",
                ref_price=price,
                notional_amount=round(100.0 * price, 2),
                detail="" if ctx.fast_mode else ind_msg,
                fast_construct=ctx.fast_mode,
            )
            continue

        effective_add_budget = (
            min(remaining_overall_budget, remaining_regime_budget)
            if sig.use_market_regime
            else min(remaining_overall_budget, remaining_defensive_budget)
        )
        eff_single_cap_limit = (
            ctx.active_profile.max_single_weight
            if sig.use_market_regime
            else ctx.eff_def_max_single
        )

        single_cap = max(0.0, eff_single_cap_limit - current_weight)
        budget_cap = max(0.0, effective_add_budget)

        if (
            ctx.corr_matrix is not None
            and not ctx.corr_matrix.empty
            and float(ctx.config.strategy.max_correlated_cluster_mult) > 0.0
        ):
            cluster_weight = compute_correlated_cluster_weight(
                code=sig.code,
                active_weights=active_weights,
                corr_matrix=ctx.corr_matrix,
                threshold=ctx.config.strategy.correlation_threshold,
            )
            cluster_cap = max(0.0, cluster_limit - cluster_weight)
        else:
            cluster_cap = float("inf")

        if ind:
            industry_cap = max(
                0.0,
                float(ctx.config.strategy.max_industry_weight) - industry_weights.get(ind, 0.0),
            )
        else:
            industry_cap = float("inf")

        if (
            ctx.max_order_notionals
            and sig.code in ctx.max_order_notionals
            and float(ctx.max_order_notionals[sig.code]) > 0.0
            and ctx.total_equity > 0.0
        ):
            adv_cap = max(0.0, float(ctx.max_order_notionals[sig.code]) / ctx.total_equity)
        else:
            adv_cap = float("inf")

        turnover_cap = max(0.0, remaining_buy_turnover)

        # Correlation discount `disc` was already applied in `_allocate_target_additions`;
        # do NOT multiply `disc` a second time here.
        max_add_by_caps = min(
            single_cap,
            budget_cap,
            cluster_cap,
            industry_cap,
            adv_cap,
            turnover_cap,
        )
        raw_target_add = (
            ctx.target_additions[sig.code]
            if sig.code in ctx.target_additions
            else max_add_by_caps
        )
        planned_addition = min(raw_target_add, max_add_by_caps)
        target_weight = min(
            eff_single_cap_limit,
            current_weight + planned_addition,
        )

        eff_deadband = _effective_rebalance_deadband(sig, ctx.config)
        if current_shares > 0 and abs(target_weight - current_weight) < eff_deadband:
            if not ctx.fast_mode:
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=_dedupe([*reasons, _format_deadband_reason(eff_deadband)]),
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            continue

        lot_rule = resolve_lot_rule(sig.code, sig.asset_type)
        min_lot_shares = int(lot_rule.min_buy_shares)
        min_lot_notional = float(min_lot_shares) * price
        desired_delta_value = target_weight * ctx.total_equity - current_mv
        buy_shares = 0
        max_shares_by_target = 0
        max_shares_by_cash = 0
        one_lot_weight = (min_lot_notional / ctx.total_equity) if (price > 0 and ctx.total_equity > 0) else 0.0

        if price > 0 and ctx.total_equity > 0:
            if desired_delta_value > 0:
                max_shares_by_target = round_buy_shares((desired_delta_value + 1e-6) / price, lot_rule)

            # Promote a top-scoring new entry just below min_lot_shares if hard caps still allow 1 min lot.
            if (
                current_shares == 0
                and max_shares_by_target < min_lot_shares
                and planned_addition > 1e-9
                and one_lot_weight <= max_add_by_caps + 1e-9
            ):
                max_shares_by_target = min_lot_shares

            max_shares_by_cash = max_affordable_shares(
                available_cash=ctx.projected_cash,
                price=price,
                asset_type=sig.asset_type,
                fee_config=ctx.fee_config,
                buffer_ratio=ctx.config.strategy.cash_buffer_ratio,
                lot_rule=lot_rule,
            )
            buy_shares = round_buy_shares(min(max_shares_by_target, max_shares_by_cash), lot_rule)

        if buy_shares >= min_lot_shares:
            est_gross = round(buy_shares * price, 2)
            est_fee = calculate_fees(sig.asset_type, OrderSide.BUY, est_gross, ctx.fee_config).total_fee
            est_net_cash = -round(est_gross + est_fee, 2)
            ctx.projected_cash = max(0.0, round(ctx.projected_cash - (est_gross + est_fee), 2))
            added_weight = (buy_shares * price / ctx.total_equity) if ctx.total_equity > 0 else 0.0
            remaining_overall_budget = max(0.0, remaining_overall_budget - added_weight)
            if sig.use_market_regime:
                remaining_regime_budget = max(0.0, remaining_regime_budget - added_weight)
            else:
                remaining_defensive_budget = max(0.0, remaining_defensive_budget - added_weight)
            remaining_buy_turnover = max(0.0, remaining_buy_turnover - added_weight)

            target_shares = current_shares + buy_shares
            actual_target_weight = (target_shares * price / ctx.total_equity) if ctx.total_equity > 0 else 0.0
            # Only executed buys (>= 100 shares) enter dynamic anchor weights.
            active_weights[sig.code] = actual_target_weight
            if sig.use_market_regime:
                equity_active_codes.add(sig.code)
            if ind:
                industry_weights[ind] = industry_weights.get(ind, 0.0) + added_weight
                if is_new_entry:
                    industry_counts[ind] = industry_counts.get(ind, 0) + 1

            if ctx.fast_mode:
                ctx.plans.append(
                    _make_exec_plan(
                        True,
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.BUY,
                        side=OrderSide.BUY,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=target_shares,
                        delta_shares=buy_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=actual_target_weight,
                        executable=True,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            else:
                if buy_shares < max_shares_by_target:
                    warnings = _dedupe([*warnings, "可用现金受限，已按可用资金缩减买入股数"])

                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.BUY,
                        side=OrderSide.BUY,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=target_shares,
                        delta_shares=buy_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=actual_target_weight,
                        executable=True,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        elif current_shares > 0:
            if not ctx.fast_mode:
                if max_shares_by_target >= min_lot_shares and max_shares_by_cash < min_lot_shares:
                    warnings = _dedupe([*warnings, _INSUFFICIENT_LOT_CASH_WARNING if min_lot_shares == 100 else f"可用现金不足买入最小起买单位({min_lot_shares}股)"])
                elif max_add_by_caps < one_lot_weight - 1e-9:
                    warnings = _dedupe([*warnings, _CAP_EXCEEDED_WAIT_WARNING])
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.HOLD,
                        side=None,
                        score=sig.score,
                        current_shares=current_shares,
                        available_shares=available_shares,
                        target_shares=current_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
        else:
            if one_lot_weight > eff_single_cap_limit + 1e-9:
                wait_warn = (
                    f"1手金额超出单标的/组合仓位上限"
                    f"（1手¥{min_lot_notional:,.0f}，占比{one_lot_weight:.1%} > 单标上限{eff_single_cap_limit:.0%}），暂不开仓"
                )
                _record_risk_event(
                    ctx.risk_events,
                    trade_date=sig.trade_date or ctx.event_trade_date,
                    code=sig.code,
                    rule_name="ONE_LOT_EXCEEDS_CAP",
                    action_taken="BLOCK_BUY",
                    ref_price=price,
                    notional_amount=round(min_lot_notional, 2),
                    detail="" if ctx.fast_mode else wait_warn,
                    fast_construct=ctx.fast_mode,
                )
            elif budget_cap <= 1e-9 or (
                ctx.target_additions.get(sig.code, 0.0) <= 1e-9 and budget_cap < one_lot_weight - 1e-9
            ):
                wait_warn = _REGIME_FULL_WAIT_WARNING
            elif max_add_by_caps < one_lot_weight - 1e-9 or max_shares_by_target < min_lot_shares:
                wait_warn = _CAP_EXCEEDED_WAIT_WARNING
                if cluster_cap < one_lot_weight - 1e-9 and cluster_cap <= min(
                    single_cap, budget_cap, industry_cap, adv_cap, turnover_cap
                ):
                    _record_risk_event(
                        ctx.risk_events,
                        trade_date=sig.trade_date or ctx.event_trade_date,
                        code=sig.code,
                        rule_name="CORR_CLUSTER_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if ctx.fast_mode else f"高相关簇累计权重达上限({cluster_limit:.1%})",
                        fast_construct=ctx.fast_mode,
                    )
                elif industry_cap < one_lot_weight - 1e-9 and industry_cap <= min(
                    single_cap, budget_cap, cluster_cap, adv_cap, turnover_cap
                ):
                    _record_risk_event(
                        ctx.risk_events,
                        trade_date=sig.trade_date or ctx.event_trade_date,
                        code=sig.code,
                        rule_name="INDUSTRY_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if ctx.fast_mode else f"行业({ind})集中度达上限({ctx.config.strategy.max_industry_weight:.0%})",
                        fast_construct=ctx.fast_mode,
                    )
                elif adv_cap < one_lot_weight - 1e-9 and adv_cap <= min(
                    single_cap, budget_cap, cluster_cap, industry_cap, turnover_cap
                ):
                    _record_risk_event(
                        ctx.risk_events,
                        trade_date=sig.trade_date or ctx.event_trade_date,
                        code=sig.code,
                        rule_name="ADV_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if ctx.fast_mode else "1手金额超出近20日日均成交额限额",
                        fast_construct=ctx.fast_mode,
                    )
                elif turnover_cap < one_lot_weight - 1e-9 and turnover_cap <= min(
                    single_cap, budget_cap, cluster_cap, industry_cap, adv_cap
                ):
                    _record_risk_event(
                        ctx.risk_events,
                        trade_date=sig.trade_date or ctx.event_trade_date,
                        code=sig.code,
                        rule_name="TURNOVER_CAP",
                        action_taken="BLOCK_BUY",
                        ref_price=price,
                        notional_amount=round(100.0 * price, 2),
                        detail="" if ctx.fast_mode else f"触发单日最大换手率上限({ctx.config.strategy.max_daily_turnover:.0%})",
                        fast_construct=ctx.fast_mode,
                    )
            else:
                wait_warn = _INSUFFICIENT_LOT_CASH_WARNING

            if not ctx.fast_mode:
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.WAIT,
                        side=None,
                        score=sig.score,
                        current_shares=0,
                        available_shares=0,
                        target_shares=0,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=0.0,
                        target_weight=0.0,
                        executable=False,
                        reasons=reasons,
                        warnings=_dedupe([*warnings, wait_warn]),
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
