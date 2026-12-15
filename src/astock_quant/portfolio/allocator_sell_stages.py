from __future__ import annotations

from astock_quant.data.symbol import (
    default_use_market_regime,
    resolve_lot_rule,
)
from astock_quant.models import (
    MarketRegime,
    OrderPlan,
    OrderSide,
    Position,
    RegimeStatus,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.allocator_helpers import (
    _AllocContext,
    _calc_trim_sell_shares,
    _dedupe,
    _emit_deleverage_sell,
    _make_exec_plan,
    _record_risk_event,
    _ref_price,
    _resolve_style_regime,
)
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.portfolio.risk_model import compute_effective_vol_cap


def _run_step1_sells(ctx: _AllocContext) -> None:
    """Step 1: Sells first & populate post-sell held weights."""
    for pos in ctx.summary.positions:
        if pos.code not in ctx.sig_map:
            px = pos.last_price if pos.last_price > 0 else pos.avg_cost
            ctx.post_sell_weights[pos.code] = (pos.total_shares * px / ctx.total_equity) if ctx.total_equity > 0 else 0.0
            ctx.post_sell_use_regime[pos.code] = default_use_market_regime(pos.code, pos.asset_type)

    for sig in ctx.signals:
        if sig.action != SignalAction.SELL or sig.code not in ctx.pos_map:
            continue

        pos = ctx.pos_map[sig.code]
        price = _ref_price(sig, pos)
        current_mv = pos.total_shares * price
        current_weight = (current_mv / ctx.total_equity) if ctx.total_equity > 0 else 0.0
        can_sell = bool(sig.risk.can_sell_today) and pos.available_shares > 0

        if sig.risk.hard_stop_triggered:
            sell_rule = "HARD_STOP"
        elif sig.risk.trailing_stop_triggered:
            sell_rule = "TRAILING_STOP"
        elif sig.risk.time_stop_triggered:
            sell_rule = "TIME_STOP"
        else:
            sell_rule = "SIGNAL_SELL"

        # Non-rebalance days execute ONLY protective risk stops (HARD/TRAILING/TIME_STOP).
        if not ctx.is_rebalance_day and sell_rule == "SIGNAL_SELL":
            continue

        if can_sell:
            sell_shares = pos.available_shares
            target_shares = pos.total_shares - sell_shares
            delta_shares = -sell_shares
            est_gross = round(sell_shares * price, 2)
            est_fee = calculate_fees(sig.asset_type, OrderSide.SELL, est_gross, ctx.fee_config).total_fee
            est_net_cash = round(est_gross - est_fee, 2)
            ctx.projected_cash = round(ctx.projected_cash + est_net_cash, 2)
            target_weight = (target_shares * price / ctx.total_equity) if ctx.total_equity > 0 else 0.0
            sold_weight = max(0.0, current_weight - target_weight)
            ctx.sell_weight_used += sold_weight

            if ctx.fast_mode:
                ctx.plans.append(
                    _make_exec_plan(
                        True,
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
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
                    rule_name=sell_rule,
                    action_taken="FORCE_SELL",
                    ref_price=price,
                    notional_amount=est_gross,
                    detail="",
                    fast_construct=True,
                )
            else:
                reasons = _dedupe(list(sig.breakdown.reasons))
                warnings = _dedupe(list(sig.risk.warnings))
                if target_shares > 0:
                    warnings = _dedupe([*warnings, "部分仓位受T+1锁定，本次仅卖出可用股数"])
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=target_shares,
                        delta_shares=delta_shares,
                        ref_price=price,
                        est_gross_amount=est_gross,
                        est_fee=est_fee,
                        est_net_cash=est_net_cash,
                        current_weight=current_weight,
                        target_weight=target_weight,
                        executable=True,
                        reasons=reasons,
                        warnings=warnings,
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
                    rule_name=sell_rule,
                    action_taken="FORCE_SELL",
                    ref_price=price,
                    notional_amount=est_gross,
                    detail="；".join(reasons[:2]),
                )
            if target_shares > 0:
                ctx.post_sell_weights[sig.code] = target_weight
                ctx.post_sell_use_regime[sig.code] = bool(sig.use_market_regime)
        else:
            if not ctx.fast_mode:
                reasons = _dedupe(list(sig.breakdown.reasons))
                warnings = _dedupe(list(sig.risk.warnings))
                block_warnings = _dedupe([*sig.risk.block_reasons, *warnings])
                if pos.available_shares <= 0 and not any("T+1" in w for w in block_warnings):
                    block_warnings.append("今日买入受T+1锁定，暂不可卖出")
                if not block_warnings:
                    block_warnings.append("受跌停/停牌或风控限制，当前不可卖出")

                # Blocked sell does NOT credit cash to projected_cash and retains portfolio weight.
                ctx.plans.append(
                    OrderPlan(
                        code=sig.code,
                        name=sig.name,
                        asset_type=sig.asset_type,
                        action=SignalAction.SELL,
                        side=OrderSide.SELL,
                        score=sig.score,
                        current_shares=pos.total_shares,
                        available_shares=pos.available_shares,
                        target_shares=pos.total_shares,
                        delta_shares=0,
                        ref_price=price,
                        est_gross_amount=0.0,
                        est_fee=0.0,
                        est_net_cash=0.0,
                        current_weight=current_weight,
                        target_weight=current_weight,
                        executable=False,
                        reasons=reasons,
                        warnings=block_warnings,
                        hard_stop_price=sig.risk.hard_stop_price,
                        trailing_stop_price=sig.risk.trailing_stop_price,
                        next_buy_trigger_price=sig.next_buy_trigger_price,
                        next_sell_trigger_price=sig.next_sell_trigger_price,
                    )
                )
            ctx.post_sell_weights[sig.code] = current_weight
            ctx.post_sell_use_regime[sig.code] = bool(sig.use_market_regime)

        ctx.handled_codes.add(sig.code)

    # Populate remaining held weights for Step 1.5 / 1.6 active de-leveraging
    for pos in ctx.summary.positions:
        if pos.code in ctx.handled_codes:
            continue
        sig = ctx.sig_map.get(pos.code)
        px = (
            _ref_price(sig, pos)
            if sig is not None
            else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        )
        ctx.post_sell_weights[pos.code] = (pos.total_shares * px / ctx.total_equity) if ctx.total_equity > 0 else 0.0
        ctx.post_sell_use_regime[pos.code] = (
            bool(sig.use_market_regime)
            if sig is not None
            else default_use_market_regime(pos.code, pos.asset_type)
        )


def _run_step12_rank_exit(ctx: _AllocContext) -> None:
    """Step 1.2: Rank Hysteresis Exit (rebalance days only, equity pool, min_holding_days)."""
    min_swap_delta = max(0.0, float(getattr(ctx.config.strategy, "min_swap_score_delta", 0.0)))
    sell_score_th = float(getattr(ctx.config.strategy, "sell_score_threshold", 35.0))
    filter_tradable_entry = bool(getattr(ctx.config.strategy, "filter_tradable_before_rank", False))
    if not (
        ctx.is_rebalance_day
        and ctx.use_rank_hyst
        and ctx.exit_rank_top_k > 0
        and ctx.equity_ranked_count > ctx.exit_rank_top_k
    ):
        return

    rank_exit_candidates: list[tuple[Position, int, float]] = []
    for pos in sorted(ctx.summary.positions, key=lambda p: p.code):
        if pos.code in ctx.handled_codes or pos.total_shares <= 0:
            continue
        if not ctx.post_sell_use_regime.get(pos.code, True):
            continue
        if ctx.position_held_days is not None and ctx.min_hold_days > 0:
            if ctx.position_held_days.get(pos.code, 0) < ctx.min_hold_days:
                continue
        rank = ctx.rank_map.get(pos.code)
        if rank is None or rank <= ctx.exit_rank_top_k:
            continue
        sig = ctx.sig_map.get(pos.code)
        h_score = float(sig.score) if sig is not None else 0.0
        rank_exit_candidates.append((pos, rank, h_score))

    replacements: list[SignalResult] = []
    rep_idx = 0
    if min_swap_delta > 0.0 and rank_exit_candidates:
        rank_exit_candidates.sort(key=lambda item: (item[2], item[0].code))
        cur_held_codes = {c for c, w in ctx.post_sell_weights.items() if w > 1e-9}
        cur_ind_counts: dict[str, int] = {}
        if ctx.industries:
            for c in cur_held_codes:
                ind_v = str(ctx.industries.get(c, "") or "").strip()
                if ind_v:
                    cur_ind_counts[ind_v] = cur_ind_counts.get(ind_v, 0) + 1
        halt_buys = ctx.drawdown_guard is not None and ctx.drawdown_guard.halt_new_buys
        if not halt_buys:
            for s in ctx.equity_ranked:
                if s.code in cur_held_codes or s.code in ctx.handled_codes or s.code in ctx.protected_set:
                    continue
                if s.action != SignalAction.BUY or not s.risk.can_buy_today:
                    continue
                if ctx.style_by_bm:
                    _, st_reg = _resolve_style_regime(
                        s.code, s.asset_type, s.name, s, ctx.style_by_bm, ctx.config
                    )
                    if st_reg is not None and (
                        st_reg.regime == MarketRegime.CRASH or st_reg.max_total_exposure <= 1e-9
                    ):
                        continue
                raw_r = ctx.rank_map.get(s.code, 999999)
                if filter_tradable_entry:
                    if ctx.exit_rank_top_k > 0 and raw_r > ctx.exit_rank_top_k:
                        continue
                else:
                    if ctx.enter_rank_top_k > 0 and raw_r > ctx.enter_rank_top_k:
                        continue
                px_s = _ref_price(s, None)
                rule_s = resolve_lot_rule(s.code, s.asset_type)
                one_lot_w = (float(rule_s.min_buy_shares) * px_s / ctx.total_equity) if (px_s > 0.0 and ctx.total_equity > 0.0) else 0.0
                if one_lot_w > ctx.active_profile.max_single_weight + 1e-9:
                    continue
                ind_s = str(ctx.industries.get(s.code, "") or "").strip() if ctx.industries else ""
                if ctx.max_ind_pos > 0 and ind_s and cur_ind_counts.get(ind_s, 0) >= ctx.max_ind_pos:
                    continue
                replacements.append(s)
                if filter_tradable_entry and ctx.enter_rank_top_k > 0 and len(replacements) >= ctx.enter_rank_top_k:
                    break

    for pos, rank, h_score in rank_exit_candidates:
        if min_swap_delta > 0.0 and h_score >= sell_score_th:
            if rep_idx >= len(replacements):
                break
            delta = float(replacements[rep_idx].score) - h_score
            if delta < min_swap_delta:
                break
            rep_idx += 1
        sig = ctx.sig_map.get(pos.code)
        price = _ref_price(sig, pos) if sig is not None else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
        can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
        reason_text = f"全池排名跌出缓冲线(第{rank}名 > Top{ctx.exit_rank_top_k})，执行排名轮出"
        sell_shares = pos.available_shares if can_sell else 0
        sold_weight = _emit_deleverage_sell(
            ctx,
            pos=pos,
            sig=sig,
            sell_shares=sell_shares,
            can_sell=can_sell and sell_shares > 0,
            price=price,
            current_weight=current_weight,
            reason_text=reason_text,
        )
        if can_sell and sell_shares > 0:
            ctx.sell_weight_used += sold_weight
            _record_risk_event(
                ctx.risk_events,
                trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
                code=pos.code,
                rule_name="RANK_EXIT",
                action_taken="FORCE_SELL",
                ref_price=price,
                notional_amount=round(sell_shares * price, 2),
                detail=reason_text,
            )


def _run_step15_regime_deleverage(ctx: _AllocContext) -> None:
    """Step 1.5: Style Bucket & Primary Regime De-leveraging."""
    if ctx.style_by_bm:
        bucket_groups: dict[str, list[Position]] = {}
        bucket_regimes: dict[str, RegimeStatus] = {}
        for pos in ctx.summary.positions:
            if pos.code in ctx.handled_codes or pos.total_shares <= 0:
                continue
            if not ctx.post_sell_use_regime.get(pos.code, True):
                continue
            sig = ctx.sig_map.get(pos.code)
            bm_code, st_reg = _resolve_style_regime(
                pos.code, pos.asset_type, pos.name, sig, ctx.style_by_bm, ctx.config
            )
            if st_reg is None:
                continue
            bucket_groups.setdefault(bm_code, []).append(pos)
            bucket_regimes[bm_code] = st_reg

        for bm_code in sorted(bucket_groups):
            st_reg = bucket_regimes[bm_code]
            group_positions = bucket_groups[bm_code]
            is_style_crash = (st_reg.regime == MarketRegime.CRASH) or (st_reg.max_total_exposure <= 1e-9)
            if not ctx.config.strategy.enable_style_bucket_caps and not (
                is_style_crash and st_reg.max_total_exposure <= 1e-9
            ):
                continue

            bucket_cap = max(0.0, float(st_reg.max_total_exposure))
            bucket_weight = sum(ctx.post_sell_weights.get(p.code, 0.0) for p in group_positions)
            bucket_excess = bucket_weight - bucket_cap
            eff_deadband = (
                ctx.config.strategy.deleverage_deadband
                if ctx.is_rebalance_day
                else max(ctx.config.strategy.deleverage_deadband, 0.15)
            )
            should_trim_bucket = (is_style_crash and bucket_excess > 1e-6) or (
                bucket_excess > eff_deadband
            )
            if not should_trim_bucket or bucket_excess <= 1e-6:
                continue

            group_positions.sort(
                key=lambda p: (ctx.sig_map[p.code].score if p.code in ctx.sig_map else 0.0, p.code)
            )
            for pos in group_positions:
                if bucket_excess <= 1e-6:
                    break
                sig = ctx.sig_map.get(pos.code)
                price = (
                    _ref_price(sig, pos)
                    if sig is not None
                    else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
                )
                current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
                can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
                if is_style_crash:
                    reason_text = (
                        f"风格基准({bm_code})处于极端下跌(CRASH，上限 {bucket_cap:.0%})，主动降仓控风险"
                    )
                else:
                    reason_text = (
                        f"风格基准({bm_code})仓位超限(上限 {bucket_cap:.0%})，主动减仓控风险"
                    )

                if not can_sell:
                    _emit_deleverage_sell(
                        ctx,
                        pos=pos,
                        sig=sig,
                        sell_shares=0,
                        can_sell=False,
                        price=price,
                        current_weight=current_weight,
                        reason_text=reason_text,
                    )
                    continue

                if price <= 0.0 or ctx.total_equity <= 0.0:
                    continue

                if bucket_cap <= 1e-9:
                    sell_shares = pos.available_shares
                else:
                    desired_sell_value = bucket_excess * ctx.total_equity
                    sell_shares = _calc_trim_sell_shares(
                        desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                    )

                if sell_shares <= 0:
                    continue

                sold_weight = _emit_deleverage_sell(
                    ctx,
                    pos=pos,
                    sig=sig,
                    sell_shares=sell_shares,
                    can_sell=True,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                bucket_excess = max(0.0, bucket_excess - sold_weight)
                ctx.sell_weight_used += sold_weight
                ctx.deleverage_freed_weight += sold_weight
                _record_risk_event(
                    ctx.risk_events,
                    trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
                    code=pos.code,
                    rule_name="STYLE_CRASH_DELEVERAGE" if is_style_crash else "STYLE_BUCKET_DELEVERAGE",
                    action_taken="DELEVERAGE",
                    ref_price=price,
                    notional_amount=round(sell_shares * price, 2),
                    detail=reason_text,
                )

    held_regime_weight = sum(
        w for code, w in ctx.post_sell_weights.items() if ctx.post_sell_use_regime.get(code, True)
    )
    excess = held_regime_weight - ctx.regime_cap
    is_main_crash = (ctx.regime.regime == MarketRegime.CRASH) or (ctx.regime_cap <= 1e-9)
    eff_main_deadband = (
        ctx.config.strategy.deleverage_deadband
        if ctx.is_rebalance_day
        else max(ctx.config.strategy.deleverage_deadband, 0.15)
    )
    should_deleverage = (is_main_crash and excess > 1e-6) or (
        excess > eff_main_deadband
    )

    if should_deleverage and excess > 1e-6:
        eligible_held = [
            pos
            for pos in ctx.summary.positions
            if pos.code not in ctx.handled_codes
            and pos.total_shares > 0
            and ctx.post_sell_use_regime.get(pos.code, True)
        ]
        eligible_held.sort(
            key=lambda p: (ctx.sig_map[p.code].score if p.code in ctx.sig_map else 0.0, p.code)
        )
        for pos in eligible_held:
            if excess <= 1e-6:
                break
            sig = ctx.sig_map.get(pos.code)
            price = (
                _ref_price(sig, pos)
                if sig is not None
                else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
            )
            current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
            can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
            reason_text = f"大盘处于{ctx.regime.regime.value}（总仓上限 {ctx.regime_cap:.0%}），主动减仓控制风险"

            if not can_sell:
                _emit_deleverage_sell(
                    ctx,
                    pos=pos,
                    sig=sig,
                    sell_shares=0,
                    can_sell=False,
                    price=price,
                    current_weight=current_weight,
                    reason_text=reason_text,
                )
                continue

            if price <= 0.0 or ctx.total_equity <= 0.0:
                continue

            if ctx.regime_cap <= 1e-9:
                sell_shares = pos.available_shares
            else:
                desired_sell_value = excess * ctx.total_equity
                sell_shares = _calc_trim_sell_shares(
                    desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
                )

            if sell_shares <= 0:
                continue

            sold_weight = _emit_deleverage_sell(
                ctx,
                pos=pos,
                sig=sig,
                sell_shares=sell_shares,
                can_sell=True,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            excess = max(0.0, excess - sold_weight)
            ctx.sell_weight_used += sold_weight
            ctx.deleverage_freed_weight += sold_weight
            _record_risk_event(
                ctx.risk_events,
                trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
                code=pos.code,
                rule_name="REGIME_DELEVERAGE",
                action_taken="DELEVERAGE",
                ref_price=price,
                notional_amount=round(sell_shares * price, 2),
                detail=reason_text,
            )


def _run_step152_vol_deleverage(ctx: _AllocContext) -> None:
    """Step 1.52: Active volatility-targeting de-leveraging for held equity."""
    if not (
        ctx.config.strategy.enable_vol_targeting
        and bool(getattr(ctx.config.strategy, "vol_targeting_active_deleverage", True))
        and ctx.cov_matrix is not None
        and not ctx.cov_matrix.empty
        and ctx.total_equity > 0.0
    ):
        return

    held_eq_weights = {
        c: w
        for c, w in ctx.post_sell_weights.items()
        if w > 1e-9 and ctx.post_sell_use_regime.get(c, True)
    }
    if not held_eq_weights:
        return

    held_vol_scale, held_port_ann_vol = compute_effective_vol_cap(
        weights=held_eq_weights,
        cov_matrix=ctx.cov_matrix,
        target_annual_vol=ctx.active_profile.target_annual_vol,
        annual_days=252,
        normalize_weights=False,
    )
    held_eq_total = sum(held_eq_weights.values())
    held_vol_cap = held_eq_total * held_vol_scale
    vol_excess = held_eq_total - held_vol_cap
    eff_vol_deadband = (
        ctx.config.strategy.deleverage_deadband
        if ctx.is_rebalance_day
        else max(ctx.config.strategy.deleverage_deadband, 0.15)
    )
    if not (held_vol_scale < 0.9999 and vol_excess > eff_vol_deadband and vol_excess > 1e-6):
        return

    vol_held = [
        pos
        for pos in ctx.summary.positions
        if pos.code not in ctx.handled_codes
        and pos.total_shares > 0
        and ctx.post_sell_use_regime.get(pos.code, True)
    ]
    vol_held.sort(
        key=lambda p: (ctx.sig_map[p.code].score if p.code in ctx.sig_map else 0.0, p.code)
    )
    for pos in vol_held:
        if vol_excess <= 1e-6:
            break
        sig = ctx.sig_map.get(pos.code)
        price = (
            _ref_price(sig, pos)
            if sig is not None
            else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        )
        current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
        can_sell = (
            bool(sig.risk.can_sell_today) if sig is not None else True
        ) and pos.available_shares > 0
        reason_text = (
            f"持仓预期年化波动率 {held_port_ann_vol:.1%} > 目标 {ctx.active_profile.target_annual_vol:.1%}，"
            f"主动降仓至 {held_vol_cap:.1%}"
        )
        if not can_sell:
            _emit_deleverage_sell(
                ctx,
                pos=pos,
                sig=sig,
                sell_shares=0,
                can_sell=False,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            continue
        if price <= 0.0:
            continue
        desired_sell_value = vol_excess * ctx.total_equity
        sell_shares = _calc_trim_sell_shares(
            desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
        )
        if sell_shares <= 0:
            continue
        sold_weight = _emit_deleverage_sell(
            ctx,
            pos=pos,
            sig=sig,
            sell_shares=sell_shares,
            can_sell=True,
            price=price,
            current_weight=current_weight,
            reason_text=reason_text,
        )
        vol_excess = max(0.0, vol_excess - sold_weight)
        ctx.sell_weight_used += sold_weight
        ctx.deleverage_freed_weight += sold_weight
        _record_risk_event(
            ctx.risk_events,
            trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
            code=pos.code,
            rule_name="VOL_TARGET_DELEVERAGE",
            action_taken="DELEVERAGE",
            ref_price=price,
            notional_amount=round(sell_shares * price, 2),
            detail=reason_text,
        )


def _run_step155_defensive_trim(ctx: _AllocContext) -> None:
    """Step 1.55: Symmetric defensive sleeve rebalance trim."""
    ctx.allow_equity_buy = bool(ctx.is_rebalance_day or ctx.early_refill_triggered)
    ctx.same_day_def_active = (
        (not ctx.allow_equity_buy)
        and bool(getattr(ctx.config.strategy, "enable_same_day_defensive_takeover", False))
        and (ctx.deleverage_freed_weight >= float(getattr(ctx.config.strategy, "same_day_defensive_min_freed_weight", 0.15)))
    )
    ctx.allow_defensive_buy = bool(ctx.allow_equity_buy or ctx.same_day_def_active)
    if not (
        ctx.allow_equity_buy
        and ctx.has_equity_signals
        and not (ctx.drawdown_guard is not None and ctx.drawdown_guard.halt_new_buys)
        and ctx.total_equity > 0.0
    ):
        return

    held_defensive_weight = sum(
        w for c, w in ctx.post_sell_weights.items() if not ctx.post_sell_use_regime.get(c, True)
    )
    target_def_cap = min(ctx.def_max_total, max(0.0, 1.0 - ctx.regime_cap))
    def_excess = held_defensive_weight - target_def_cap
    eff_def_trim_deadband = max(float(ctx.config.strategy.deleverage_deadband), 0.18)
    if not (def_excess > eff_def_trim_deadband and def_excess > 1e-6):
        return

    def_held = [
        pos
        for pos in ctx.summary.positions
        if pos.code not in ctx.handled_codes
        and pos.total_shares > 0
        and not ctx.post_sell_use_regime.get(pos.code, True)
    ]
    def_held.sort(
        key=lambda p: (ctx.sig_map[p.code].score if p.code in ctx.sig_map else 0.0, p.code)
    )
    for pos in def_held:
        if def_excess <= 1e-6:
            break
        sig = ctx.sig_map.get(pos.code)
        # Preserve trending defensive ETFs (gold/bond/US equity) unless their own trend weakens
        # or defensive sleeve massively exceeds target in a confirmed BULL market.
        if sig is not None and float(sig.score) >= 55.0:
            if ctx.regime.regime != MarketRegime.BULL or def_excess <= 0.30:
                continue
        price = (
            _ref_price(sig, pos)
            if sig is not None
            else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        )
        current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
        can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
        reason_text = f"权益风险敞口回升（避险袖珍上限 {target_def_cap:.0%}），再平衡释放避险仓位"
        if not can_sell:
            _emit_deleverage_sell(
                ctx,
                pos=pos,
                sig=sig,
                sell_shares=0,
                can_sell=False,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            continue
        if price <= 0.0:
            continue
        if target_def_cap <= 1e-9:
            sell_shares = pos.available_shares
        else:
            desired_sell_value = def_excess * ctx.total_equity
            sell_shares = _calc_trim_sell_shares(
                desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
            )
        if sell_shares <= 0:
            continue
        sold_weight = _emit_deleverage_sell(
            ctx,
            pos=pos,
            sig=sig,
            sell_shares=sell_shares,
            can_sell=True,
            price=price,
            current_weight=current_weight,
            reason_text=reason_text,
        )
        def_excess = max(0.0, def_excess - sold_weight)
        ctx.sell_weight_used += sold_weight
        _record_risk_event(
            ctx.risk_events,
            trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
            code=pos.code,
            rule_name="DEFENSIVE_REBALANCE_TRIM",
            action_taken="DELEVERAGE",
            ref_price=price,
            notional_amount=round(sell_shares * price, 2),
            detail=reason_text,
        )


def _run_step16_single_weight_trim(ctx: _AllocContext) -> None:
    """Step 1.6: Single-weight active trim (rebalance days only)."""
    if not (ctx.is_rebalance_day and ctx.config.strategy.enable_single_weight_trim and ctx.total_equity > 0.0):
        return

    trim_candidates = sorted(
        [
            pos
            for pos in ctx.summary.positions
            if pos.code not in ctx.handled_codes and pos.total_shares > 0
        ],
        key=lambda p: p.code,
    )
    for pos in trim_candidates:
        current_weight = ctx.post_sell_weights.get(pos.code, 0.0)
        if ctx.post_sell_use_regime.get(pos.code, True):
            pos_single_cap = ctx.active_profile.max_single_weight
        elif ctx.enable_def_rollover and ctx.regime.regime in (MarketRegime.BEAR, MarketRegime.CRASH):
            bear_def_cap = min(ctx.def_max_total, max(0.0, 1.0 - ctx.regime_cap))
            pos_single_cap = max(ctx.def_max_single, min(ctx.def_rollover_max_single, bear_def_cap))
        else:
            pos_single_cap = ctx.def_max_single
        if current_weight <= pos_single_cap + ctx.config.strategy.trim_deadband:
            continue

        sig = ctx.sig_map.get(pos.code)
        price = (
            _ref_price(sig, pos)
            if sig is not None
            else (pos.last_price if pos.last_price > 0 else pos.avg_cost)
        )
        can_sell = (bool(sig.risk.can_sell_today) if sig is not None else True) and pos.available_shares > 0
        reason_text = (
            f"单标持仓权重({current_weight:.1%})超过上限"
            f"({pos_single_cap:.0%}+{ctx.config.strategy.trim_deadband:.0%})，主动修剪至上限以内"
        )
        if not can_sell:
            _emit_deleverage_sell(
                ctx,
                pos=pos,
                sig=sig,
                sell_shares=0,
                can_sell=False,
                price=price,
                current_weight=current_weight,
                reason_text=reason_text,
            )
            continue

        if price <= 0.0:
            continue

        desired_sell_value = (current_weight - pos_single_cap) * ctx.total_equity
        sell_shares = _calc_trim_sell_shares(
            desired_sell_value, price, pos.total_shares, pos.available_shares, resolve_lot_rule(pos.code, pos.asset_type)
        )
        if sell_shares <= 0:
            continue

        sold_weight = _emit_deleverage_sell(
            ctx,
            pos=pos,
            sig=sig,
            sell_shares=sell_shares,
            can_sell=True,
            price=price,
            current_weight=current_weight,
            reason_text=reason_text,
        )
        ctx.sell_weight_used += sold_weight
        _record_risk_event(
            ctx.risk_events,
            trade_date=(sig.trade_date if sig is not None else "") or ctx.event_trade_date,
            code=pos.code,
            rule_name="SINGLE_WEIGHT_TRIM",
            action_taken="TRIM",
            ref_price=price,
            notional_amount=round(sell_shares * price, 2),
            detail=reason_text,
        )
