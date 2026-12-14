from __future__ import annotations

from datetime import date


def _parse_iso(raw: str) -> date | None:
    s = str(raw or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _is_scheduled_rebalance_date(
    trade_date: date,
    next_trade_date: date | None,
    frequency: str,
) -> bool:
    """Single source of truth for weekly / biweekly rebalance day alignment (D1-7).

    A trading day is a week-end rebalance day if it is a Friday OR if the next
    exchange trading day falls in a different ISO (year, week) — e.g., Wednesday
    or Thursday right before a Friday holiday (National Day, Spring Festival, etc.).
    """
    next_crosses_week = (
        next_trade_date is not None
        and next_trade_date.isocalendar()[:2] != trade_date.isocalendar()[:2]
    )
    is_week_end = (trade_date.weekday() == 4) or next_crosses_week
    if frequency == "biweekly":
        return is_week_end and (trade_date.isocalendar()[1] % 2 == 0)
    return is_week_end


def resolve_rebalance_day_live(
    *,
    as_of_date: str,
    future_trading_dates: list[str],
    frequency: str = "weekly",
    has_positions: bool = True,
) -> bool:
    """Unified rebalance-day check for live/review decision generation."""
    rebal_freq = str(frequency or "weekly").strip().lower()
    if rebal_freq == "daily" or not has_positions:
        return True

    as_of_dt = _parse_iso(as_of_date)
    if as_of_dt is None:
        return True

    next_td = next((d for d in future_trading_dates if d > as_of_date), None)
    next_dt = _parse_iso(next_td) if next_td else None
    return _is_scheduled_rebalance_date(as_of_dt, next_dt, rebal_freq)


def resolve_rebalance_day_backtest(
    *,
    cal_idx: int,
    trade_date: str,
    last_rebal_idx: int | None,
    frequency: str = "weekly",
    interval_days: int = 5,
    parsed_date: date | None = None,
    next_trade_date: str | None = None,
) -> bool:
    """Unified strictly causal rebalance-day check for event-driven backtesting.

    Shares `_is_scheduled_rebalance_date` with `resolve_rebalance_day_live` so
    holiday weeks (Friday closed) and `biweekly` schedules match live 100%.
    """
    rebal_freq = str(frequency or "weekly").strip().lower()
    if rebal_freq == "daily" or last_rebal_idx is None:
        return True

    t_dt = parsed_date or _parse_iso(trade_date)
    if t_dt is not None:
        next_dt = _parse_iso(next_trade_date) if next_trade_date else None
        return _is_scheduled_rebalance_date(t_dt, next_dt, rebal_freq)

    days_since = cal_idx - last_rebal_idx
    eff_interval = max(1, int(interval_days))
    if rebal_freq == "biweekly":
        return days_since >= max(8, eff_interval * 2)
    return days_since >= eff_interval


def should_trigger_right_side_refill(
    *,
    enabled: bool,
    is_rebalance_day: bool,
    current_regime_score: float,
    prev_5d_regime_score: float | None,
    target_equity_exposure: float,
    held_equity_weight: float,
    is_crash: bool,
    drawdown_halted: bool,
    min_score_jump: float = 0.25,
    min_gap: float = 0.20,
) -> bool:
    """Pure causal rule for right-side early equity refill on non-rebalance days.

    Shared by live decision_service and backtest engine so both behave identically.
    Triggers when market regime recovers sharply (+min_score_jump in 5 trading days)
    while current equity weight lags target exposure by at least min_gap.
    """
    if not enabled or is_rebalance_day or is_crash or drawdown_halted:
        return False
    if prev_5d_regime_score is None:
        return False
    score_jump = float(current_regime_score) - float(prev_5d_regime_score)
    exposure_gap = float(target_equity_exposure) - float(held_equity_weight)
    return (score_jump >= float(min_score_jump)) and (exposure_gap >= float(min_gap))
