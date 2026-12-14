from __future__ import annotations

import math

import pandas as pd

from astock_quant.config import AppConfig, RiskProfile
from astock_quant.models import (
    CorporateAction,
    FactorBreakdown,
    InstrumentMeta,
    MarketRegime,
    Position,
    RealtimeQuote,
    RegimeStatus,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.indicators import INDICATOR_COLUMNS, compute_indicators
from astock_quant.strategy.pretrade_gate import PreTradeCheckResult
from astock_quant.strategy.risk import apply_pending_ex_actions, evaluate_risk
from astock_quant.core.utils import safe_float as _safe_float


def _has_indicators(df: pd.DataFrame) -> bool:
    if df.empty:
        return True
    cols = set(df.columns)
    return all(col in cols for col in INDICATOR_COLUMNS)


def resolve_buy_threshold(
    item: WatchlistItem,
    regime: RegimeStatus,
    profile: RiskProfile,
    config: AppConfig | None = None,
) -> tuple[float, bool]:
    """Return (effective_buy_threshold, is_crash_blocked)."""
    if item.use_market_regime:
        is_crash_blocked = regime.regime == MarketRegime.CRASH
        threshold = float(regime.buy_threshold)
        if is_crash_blocked:
            threshold = max(threshold, 999.0)
        return threshold, is_crash_blocked

    def_th = (
        float(getattr(config.strategy, "defensive_etf_buy_threshold", 60.0))
        if config is not None
        else 60.0
    )
    return def_th, False


def decide_action(
    *,
    total_score: float,
    adj_close: float,
    ma20: float,
    buy_threshold: float,
    sell_threshold: float,
    is_crash_blocked: bool,
    position: Position | None,
    risk_hard_stop: bool,
    risk_trailing_stop: bool,
    risk_time_stop: bool,
    can_buy_today: bool,
    is_defensive: bool = False,
    ma_defensive_ok: bool | None = None,
) -> SignalAction:
    eff_def_ma_ok = (adj_close >= ma20) if ma_defensive_ok is None else bool(ma_defensive_ok)
    is_held = position is not None and position.total_shares > 0
    if is_held:
        if risk_hard_stop or risk_trailing_stop or risk_time_stop:
            return SignalAction.SELL
        if total_score < sell_threshold and adj_close < ma20:
            return SignalAction.SELL
        if is_defensive and (not eff_def_ma_ok) and total_score < max(45.0, sell_threshold + 5.0):
            return SignalAction.SELL
        if not is_crash_blocked and total_score >= buy_threshold and (not is_defensive or eff_def_ma_ok):
            return SignalAction.BUY
        return SignalAction.HOLD

    if (
        not is_crash_blocked
        and total_score >= buy_threshold
        and (not is_defensive or eff_def_ma_ok)
        and can_buy_today
    ):
        return SignalAction.BUY
    return SignalAction.WAIT


def estimate_reference_triggers(
    *,
    item: WatchlistItem,
    latest: pd.Series,
    position: Position | None,
    risk_hard_stop_price: float | None,
    risk_trailing_stop_price: float | None,
    is_buy_candidate: bool,
) -> tuple[float | None, float | None]:
    """Fast analytical next-day observation trigger prices (no 25-point brute-force loop)."""
    digits = 3 if item.asset_type.value == "ETF" else 2
    raw_close = _safe_float(latest.get("raw_close"), 0.0)
    adj_close = _safe_float(latest.get("adj_close"), raw_close)
    ma20 = _safe_float(latest.get("ma20"), adj_close)
    atr_raw = max(0.0, _safe_float(latest.get("atr_raw"), 0.0))

    adj_factor = (adj_close / raw_close) if (raw_close > 0.0 and adj_close > 0.0) else 1.0
    ma20_raw = (ma20 / adj_factor) if adj_factor > 0.0 else ma20

    next_buy: float | None = None
    next_sell: float | None = None

    if position is not None and position.total_shares > 0:
        stop_candidates = [
            p
            for p in (risk_hard_stop_price, risk_trailing_stop_price)
            if p is not None and p > 0.0
        ]
        if ma20_raw > 0.0 and raw_close >= ma20_raw:
            stop_candidates.append(ma20_raw * 0.995)
        if stop_candidates:
            next_sell = round(max(stop_candidates), digits)
        if raw_close > 0.0:
            reclaim_anchor = max(
                ma20_raw if ma20_raw > 0.0 else raw_close,
                raw_close + 0.5 * atr_raw if atr_raw > 0.0 else raw_close * 1.01,
            )
            next_buy = round(min(raw_close * 1.08, max(raw_close * 1.005, reclaim_anchor)), digits)
    elif raw_close > 0.0:
        if not item.use_market_regime and ma20_raw > 0.0:
            # Defensive ETF triggers on MA20 trend break/reclaim
            next_buy = round(max(ma20_raw, raw_close * 0.99 if is_buy_candidate else ma20_raw), digits)
        elif is_buy_candidate:
            # For Alpha candidates: healthy pullback entry zone near MA20 or -0.5 ATR
            pullback_anchor = raw_close - 0.5 * atr_raw if atr_raw > 0.0 else raw_close * 0.985
            if ma20_raw > 0.0:
                pullback_anchor = max(pullback_anchor, ma20_raw * 0.99)
            next_buy = round(max(0.01, pullback_anchor), digits)

    return next_buy, next_sell


def build_signal_result(
    *,
    item: WatchlistItem,
    bars_df: pd.DataFrame,
    breakdown: FactorBreakdown,
    regime: RegimeStatus,
    position: Position | None,
    config: AppConfig,
    profile: RiskProfile | None = None,
    mode: str = "review",
    compute_triggers: bool = True,
    is_intraday_preview: bool = False,
    volume_scale_factor: float = 1.0,
    scoring_mode: str | None = None,
    ex_action: CorporateAction | None = None,
    etf_premium_rate: float | None = None,
    pending_ex_actions: list[CorporateAction] | None = None,
    pretrade_result: PreTradeCheckResult | None = None,
    limit_up: float | None = None,
    limit_down: float | None = None,
    price_tick: float | None = None,
    holding_trading_days: int | None = None,
    quote: RealtimeQuote | None = None,
) -> SignalResult:
    """Assemble a complete SignalResult from a precomputed cross-sectional FactorBreakdown."""
    active_profile = profile or config.active_risk_profile
    eff_scoring_mode = scoring_mode or config.strategy.scoring_mode
    n_bars = 0 if bars_df is None else len(bars_df)

    if bars_df is None or n_bars < config.strategy.min_history_bars:
        trade_date = ""
        price = 0.0
        prev_close = 0.0
        change_pct = 0.0
        if bars_df is not None and n_bars > 0:
            last = bars_df.iloc[-1]
            trade_date = str(last.get("trade_date", ""))
            price = _safe_float(last.get("raw_close"), _safe_float(last.get("adj_close"), 0.0))
            if n_bars >= 2:
                prev = bars_df.iloc[-2]
                prev_close = _safe_float(prev.get("raw_close"), _safe_float(prev.get("adj_close"), price))
                prev_adj = _safe_float(prev.get("adj_close"), 0.0)
                curr_adj = _safe_float(last.get("adj_close"), 0.0)
                if prev_adj > 0.0 and curr_adj > 0.0:
                    change_pct = (curr_adj / prev_adj) - 1.0
                elif prev_close > 0.0:
                    change_pct = (price / prev_close) - 1.0
            else:
                prev_close = _safe_float(last.get("raw_open"), price)

        warn = f"历史K线不足({n_bars}/{config.strategy.min_history_bars}根)，暂不生成买卖信号"
        early_risk = evaluate_risk(
            item=item,
            latest_row=bars_df.iloc[-1] if (bars_df is not None and n_bars > 0) else pd.Series(dtype=float),
            prev_row=None,
            position=position,
            profile=active_profile,
            atr_raw=0.0,
            ex_action=ex_action,
            etf_premium_rate=etf_premium_rate,
            etf_max_premium_rate=config.strategy.etf_max_premium_rate,
            price_tick=price_tick,
            limit_up=limit_up,
            limit_down=limit_down,
            pending_ex_actions=pending_ex_actions,
            quote=quote,
        )
        early_risk.can_buy_today = False
        if warn not in early_risk.warnings:
            early_risk.warnings.append(warn)
        if pretrade_result is not None and not pretrade_result.can_buy:
            early_risk.pretrade_blocked = True
            for r in pretrade_result.block_reasons:
                if r not in early_risk.block_reasons:
                    early_risk.block_reasons.append(r)

        return SignalResult(
            code=item.code,
            name=item.name,
            asset_type=item.asset_type,
            trade_date=trade_date,
            mode=mode,
            price=round(price, 4),
            prev_close=round(prev_close, 4),
            change_pct=round(change_pct, 6),
            action=SignalAction.WAIT,
            score=0.0,
            breakdown=FactorBreakdown(
                trend_quality_score=50.0,
                tail_stability_score=50.0,
                volume_price_score=50.0,
                pullback_score=50.0,
                total_score=0.0,
                reasons=[warn],
                metrics={},
            ),
            risk=early_risk,
            atr_raw=0.0,
            use_market_regime=item.use_market_regime,
            benchmark_code=regime.benchmark_code,
            scoring_mode=eff_scoring_mode,
            etf_premium_rate=etf_premium_rate,
            next_buy_trigger_price=None,
            next_sell_trigger_price=None,
            is_intraday_preview=is_intraday_preview,
            volume_scale_factor=volume_scale_factor,
        )

    df = bars_df if _has_indicators(bars_df) else compute_indicators(bars_df)
    latest = df.iloc[-1]
    prev = df.iloc[-2] if len(df) >= 2 else None

    trade_date = str(latest.get("trade_date", ""))
    price = _safe_float(latest.get("raw_close"), _safe_float(latest.get("adj_close"), 0.0))
    prev_close = (
        _safe_float(prev.get("raw_close"), _safe_float(prev.get("adj_close"), price))
        if prev is not None
        else _safe_float(latest.get("raw_open"), price)
    )
    change_pct = _safe_float(latest.get("ret_1d"), 0.0)
    atr_raw = max(0.0, _safe_float(latest.get("atr_raw"), 0.0))

    bd = breakdown.model_copy(deep=True)
    risk = evaluate_risk(
        item=item,
        latest_row=latest,
        prev_row=prev,
        position=position,
        profile=active_profile,
        atr_raw=atr_raw,
        ex_action=ex_action,
        etf_premium_rate=etf_premium_rate,
        etf_max_premium_rate=config.strategy.etf_max_premium_rate,
        price_tick=price_tick,
        limit_up=limit_up,
        limit_down=limit_down,
        pending_ex_actions=pending_ex_actions,
        enable_time_stop=bool(getattr(config.strategy, "enable_time_stop", False)),
        time_stop_days=int(getattr(config.strategy, "time_stop_days", 25)),
        time_stop_min_pnl=float(getattr(config.strategy, "time_stop_min_pnl", 0.02)),
        time_stop_max_score=float(getattr(config.strategy, "time_stop_max_score", 60.0)),
        current_score=bd.total_score,
        holding_trading_days=holding_trading_days,
        quote=quote,
        max_spread_bps=float(getattr(config.strategy, "max_spread_bps", 30.0)),
    )

    if pretrade_result is not None:
        for w in pretrade_result.warnings:
            if w not in risk.warnings:
                risk.warnings.append(w)
        if not pretrade_result.can_buy:
            risk.can_buy_today = False
            risk.pretrade_blocked = True
            for r in pretrade_result.block_reasons:
                if r not in risk.block_reasons:
                    risk.block_reasons.append(r)
                if r not in bd.reasons:
                    bd.reasons.append(r)

    buy_threshold, is_crash_blocked = resolve_buy_threshold(
        item=item,
        regime=regime,
        profile=active_profile,
        config=config,
    )
    sell_threshold = float(config.strategy.sell_score_threshold)
    bd.metrics["effective_buy_threshold"] = round(buy_threshold, 2)
    bd.metrics["sell_score_threshold"] = round(sell_threshold, 2)

    if is_crash_blocked:
        crash_msg = "大盘处于极端下跌(CRASH)，暂停新开仓"
        if crash_msg not in risk.block_reasons:
            risk.block_reasons.append(crash_msg)
        if crash_msg not in bd.reasons:
            bd.reasons.append(crash_msg)
    elif not item.use_market_regime:
        if "已豁免A股大盘过滤(跨类避险时序趋势承接)" not in bd.reasons:
            bd.reasons.append("已豁免A股大盘过滤(跨类避险时序趋势承接)")

    adj_close = _safe_float(latest.get("adj_close"), 0.0)
    ma20 = _safe_float(latest.get("ma20"), adj_close)
    ma_defensive_ok: bool | None = None
    if (
        not item.use_market_regime
        and config is not None
        and str(getattr(config.strategy, "defensive_etf_scoring_mode", "legacy") or "legacy") == "trend_ma60"
    ):
        ma60 = _safe_float(latest.get("ma60"), adj_close)
        ma_defensive_ok = adj_close >= ma60
    action = decide_action(
        total_score=bd.total_score,
        adj_close=adj_close,
        ma20=ma20,
        buy_threshold=buy_threshold,
        sell_threshold=sell_threshold,
        is_crash_blocked=is_crash_blocked,
        position=position,
        risk_hard_stop=risk.hard_stop_triggered,
        risk_trailing_stop=risk.trailing_stop_triggered,
        risk_time_stop=risk.time_stop_triggered,
        can_buy_today=risk.can_buy_today,
        is_defensive=not item.use_market_regime,
        ma_defensive_ok=ma_defensive_ok,
    )

    next_buy: float | None = None
    next_sell: float | None = None
    if compute_triggers:
        trigger_pos = position
        if position is not None and pending_ex_actions:
            trigger_pos, _ = apply_pending_ex_actions(
                position=position,
                pending_ex_actions=pending_ex_actions,
                trade_date=trade_date,
            )
        next_buy, next_sell = estimate_reference_triggers(
            item=item,
            latest=latest,
            position=trigger_pos,
            risk_hard_stop_price=risk.hard_stop_price,
            risk_trailing_stop_price=risk.trailing_stop_price,
            is_buy_candidate=(bd.total_score >= buy_threshold - 5.0),
        )

    return SignalResult(
        code=item.code,
        name=item.name,
        asset_type=item.asset_type,
        trade_date=trade_date,
        mode=mode,
        price=round(price, 4),
        prev_close=round(prev_close, 4),
        change_pct=round(change_pct, 6),
        action=action,
        score=bd.total_score,
        breakdown=bd,
        risk=risk,
        atr_raw=round(atr_raw, 4),
        use_market_regime=item.use_market_regime,
        benchmark_code=regime.benchmark_code,
        scoring_mode=eff_scoring_mode,
        etf_premium_rate=etf_premium_rate,
        next_buy_trigger_price=next_buy,
        next_sell_trigger_price=next_sell,
        is_intraday_preview=is_intraday_preview,
        volume_scale_factor=volume_scale_factor,
    )


def score_symbol(
    item: WatchlistItem,
    bars_df: pd.DataFrame,
    benchmark_df: pd.DataFrame | None,
    regime: RegimeStatus,
    position: Position | None,
    config: AppConfig,
    profile: RiskProfile | None = None,
    mode: str = "review",
    compute_triggers: bool = True,
    is_intraday_preview: bool = False,
    volume_scale_factor: float = 1.0,
    scoring_mode: str | None = None,
    ex_action: CorporateAction | None = None,
    etf_premium_rate: float | None = None,
    pending_ex_actions: list[CorporateAction] | None = None,
    pretrade_result: PreTradeCheckResult | None = None,
    limit_up: float | None = None,
    limit_down: float | None = None,
    price_tick: float | None = None,
    holding_trading_days: int | None = None,
    quote: RealtimeQuote | None = None,
    cross_section_bars: dict[str, pd.DataFrame] | None = None,
    cross_section_items: list[WatchlistItem] | None = None,
    instruments_by_code: dict[str, InstrumentMeta] | None = None,
) -> SignalResult:
    """Single-symbol scoring convenience wrapper backed by AlphaEngine."""
    eff_mode = scoring_mode or config.strategy.scoring_mode
    if bars_df is None or len(bars_df) < config.strategy.min_history_bars:
        empty_bd = FactorBreakdown(
            trend_quality_score=50.0,
            tail_stability_score=50.0,
            volume_price_score=50.0,
            pullback_score=50.0,
            total_score=0.0,
        )
        return build_signal_result(
            item=item,
            bars_df=bars_df,
            breakdown=empty_bd,
            regime=regime,
            position=position,
            config=config,
            profile=profile,
            mode=mode,
            compute_triggers=compute_triggers,
            is_intraday_preview=is_intraday_preview,
            volume_scale_factor=volume_scale_factor,
            scoring_mode=eff_mode,
            ex_action=ex_action,
            etf_premium_rate=etf_premium_rate,
            pending_ex_actions=pending_ex_actions,
            pretrade_result=pretrade_result,
            limit_up=limit_up,
            limit_down=limit_down,
            price_tick=price_tick,
            holding_trading_days=holding_trading_days,
            quote=quote,
        )

    df = bars_df if _has_indicators(bars_df) else compute_indicators(bars_df)
    all_items = list(cross_section_items) if cross_section_items else [item]
    if all(it.code != item.code for it in all_items):
        all_items.append(item)
    all_bars = dict(cross_section_bars) if cross_section_bars else {}
    all_bars[item.code] = df

    engine = AlphaEngine(config)
    target_dt = str(df.iloc[-1].get("trade_date", ""))
    bds = engine.score_cross_section(
        items=all_items,
        bars_by_code=all_bars,
        as_of_date=target_dt,
        benchmark_df=benchmark_df,
        instruments_by_code=instruments_by_code,
        scoring_mode=eff_mode,
    )
    bd = bds.get(
        item.code,
        FactorBreakdown(
            trend_quality_score=50.0,
            tail_stability_score=50.0,
            volume_price_score=50.0,
            pullback_score=50.0,
            total_score=50.0,
        ),
    )

    return build_signal_result(
        item=item,
        bars_df=df,
        breakdown=bd,
        regime=regime,
        position=position,
        config=config,
        profile=profile,
        mode=mode,
        compute_triggers=compute_triggers,
        is_intraday_preview=is_intraday_preview,
        volume_scale_factor=volume_scale_factor,
        scoring_mode=eff_mode,
        ex_action=ex_action,
        etf_premium_rate=etf_premium_rate,
        pending_ex_actions=pending_ex_actions,
        pretrade_result=pretrade_result,
        limit_up=limit_up,
        limit_down=limit_down,
        price_tick=price_tick,
        holding_trading_days=holding_trading_days,
        quote=quote,
    )
