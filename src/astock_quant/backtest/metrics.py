from __future__ import annotations

from bisect import bisect_right
import math
from collections import defaultdict, deque
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.data.symbol import normalize_code
from astock_quant.models import (
    BacktestMetrics,
    CorporateAction,
    OrderSide,
    RegimePerformance,
    RiskAttributionSummary,
    RiskEventRecord,
    RiskRuleAttribution,
    StressScenarioPerformance,
    TradeRecord,
)

_ANNUAL_TRADING_DAYS = 252.0
_RISK_FREE_ANNUAL_RATE = 0.02


def _parse_trade_date(value: str) -> date | None:
    text = (value or "").strip()
    if len(text) < 10:
        return None
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _normalize_corporate_actions(
    corporate_actions_by_code: dict[str, dict[str, CorporateAction] | list[CorporateAction]] | None,
) -> dict[str, list[CorporateAction]]:
    """Index corporate actions per symbol sorted ascending by ex_date."""
    if not corporate_actions_by_code:
        return {}

    indexed: dict[str, list[CorporateAction]] = {}
    for raw_code, raw_actions in corporate_actions_by_code.items():
        if not raw_actions:
            continue
        action_list = (
            list(raw_actions.values())
            if isinstance(raw_actions, dict)
            else list(raw_actions)
        )
        sorted_actions = sorted(action_list, key=lambda a: str(a.ex_date))
        indexed[raw_code] = sorted_actions
        try:
            norm_code = normalize_code(raw_code)
            indexed.setdefault(norm_code, sorted_actions)
        except ValueError:
            pass
    return indexed


def _apply_corporate_action_to_lots(
    queue: deque[list[Any]],
    action: CorporateAction,
) -> None:
    """Adjust open FIFO lots in-place for cash dividend and bonus/split shares."""
    if not queue:
        return

    cash_div = max(0.0, float(action.cash_dividend_per_share))
    bonus_ratio = max(0.0, float(action.bonus_shares_ratio))
    factor = 1.0 + bonus_ratio
    if cash_div <= 0.0 and abs(factor - 1.0) <= 1e-12:
        return

    total_before = sum(int(lot[0]) for lot in queue)
    if total_before <= 0:
        return

    if abs(factor - 1.0) > 1e-12:
        # Conserve aggregate post-split shares to match engine.py's int(round(total * factor))
        total_after = int(round(total_before * factor))
        raw_targets = [int(lot[0]) * factor for lot in queue]
        new_shares_list = [int(math.floor(x)) for x in raw_targets]
        remainder = total_after - sum(new_shares_list)
        if remainder > 0:
            order = sorted(
                range(len(new_shares_list)),
                key=lambda i: (raw_targets[i] - new_shares_list[i], -i),
                reverse=True,
            )
            for idx in order[:remainder]:
                new_shares_list[idx] += 1
        elif remainder < 0:
            order = sorted(
                range(len(new_shares_list)),
                key=lambda i: (raw_targets[i] - new_shares_list[i], i),
            )
            to_remove = -remainder
            for idx in order:
                if to_remove <= 0:
                    break
                if new_shares_list[idx] > 0:
                    new_shares_list[idx] -= 1
                    to_remove -= 1
    else:
        new_shares_list = [int(lot[0]) for lot in queue]

    updated: deque[list[Any]] = deque()
    for lot, new_shares in zip(queue, new_shares_list):
        old_shares = int(lot[0])
        old_unit_cost = float(lot[1])
        buy_dt = lot[2]
        if new_shares <= 0:
            continue
        # Preserve exact net cash basis: buy cost incl. fees minus received cash dividends
        adjusted_total_cost = old_shares * old_unit_cost - old_shares * cash_div
        updated.append([new_shares, adjusted_total_cost / float(new_shares), buy_dt])

    queue.clear()
    queue.extend(updated)


def _compute_closed_trade_stats(
    trades: list[TradeRecord],
    corporate_actions_by_code: dict[str, dict[str, CorporateAction] | list[CorporateAction]] | None = None,
) -> tuple[float, float | None, float, float | None, int]:
    """Compute (win_rate, profit_loss_ratio, avg_holding_days, profit_factor, max_consecutive_losses) via FIFO lot matching."""
    if not trades:
        return 0.0, 0.0, 0.0, 0.0, 0

    # Preserve chronological order while keeping original order for same-day fills.
    indexed_trades = sorted(
        enumerate(trades),
        key=lambda pair: (pair[1].trade_date, 0 if pair[1].side == OrderSide.SELL else 1, pair[0]),
    )

    ca_by_code = _normalize_corporate_actions(corporate_actions_by_code)
    ca_cursor: dict[str, int] = defaultdict(int)

    # Per-symbol FIFO queue of open lots: [remaining_shares, unit_cost_incl_fee, buy_date]
    open_lots: dict[str, deque[list[Any]]] = defaultdict(deque)
    closed_pnls: list[float] = []
    holding_days_list: list[float] = []

    for _, trade in indexed_trades:
        if trade.shares <= 0:
            continue

        # Apply any corporate actions with ex_date <= trade_date BEFORE processing day's fills
        # (matching engine.py: ex-date adjustments happen at start of day before sells/buys).
        actions = ca_by_code.get(trade.code)
        if actions is None and ca_by_code:
            try:
                actions = ca_by_code.get(normalize_code(trade.code))
            except ValueError:
                actions = None
        if actions:
            cur = ca_cursor[trade.code]
            while cur < len(actions) and str(actions[cur].ex_date) <= trade.trade_date:
                _apply_corporate_action_to_lots(open_lots[trade.code], actions[cur])
                cur += 1
            ca_cursor[trade.code] = cur

        if trade.side == OrderSide.BUY:
            gross = float(trade.gross_amount) if trade.gross_amount > 0 else float(trade.shares * trade.price)
            unit_cost = (gross + float(trade.total_fee)) / float(trade.shares)
            open_lots[trade.code].append(
                [int(trade.shares), unit_cost, _parse_trade_date(trade.trade_date)]
            )
            continue

        if trade.side == OrderSide.SELL:
            queue = open_lots.get(trade.code)
            if not queue:
                continue

            gross = float(trade.gross_amount) if trade.gross_amount > 0 else float(trade.shares * trade.price)
            unit_proceeds = (gross - float(trade.total_fee)) / float(trade.shares)
            sell_dt = _parse_trade_date(trade.trade_date)

            remaining_to_match = int(trade.shares)
            matched_shares = 0
            matched_cost = 0.0
            weighted_days_sum = 0.0

            while remaining_to_match > 0 and queue:
                lot = queue[0]
                lot_shares = int(lot[0])
                lot_unit_cost = float(lot[1])
                lot_buy_dt: date | None = lot[2]

                take = min(remaining_to_match, lot_shares)
                matched_shares += take
                matched_cost += take * lot_unit_cost

                if sell_dt is not None and lot_buy_dt is not None:
                    hold_days = max(0, (sell_dt - lot_buy_dt).days)
                else:
                    hold_days = 0
                weighted_days_sum += take * hold_days

                lot[0] = lot_shares - take
                remaining_to_match -= take
                if lot[0] <= 0:
                    queue.popleft()

            if matched_shares > 0:
                realized_pnl = matched_shares * unit_proceeds - matched_cost
                closed_pnls.append(realized_pnl)
                holding_days_list.append(weighted_days_sum / float(matched_shares))

    if not closed_pnls:
        return 0.0, 0.0, 0.0, 0.0, 0

    wins = [p for p in closed_pnls if p > 0.0]
    losses = [p for p in closed_pnls if p < 0.0]

    win_rate = len(wins) / float(len(closed_pnls))
    avg_win = (sum(wins) / float(len(wins))) if wins else 0.0
    avg_loss = (abs(sum(losses)) / float(len(losses))) if losses else 0.0
    total_loss_abs = abs(sum(losses)) if losses else 0.0

    if not wins:
        profit_loss_ratio: float | None = 0.0
        profit_factor: float | None = 0.0
    elif avg_loss <= 1e-9 or total_loss_abs <= 1e-9:
        profit_loss_ratio = None
        profit_factor = None
    else:
        profit_loss_ratio = avg_win / avg_loss
        profit_factor = sum(wins) / total_loss_abs

    max_consecutive_losses = 0
    cur_loss_streak = 0
    for pnl in closed_pnls:
        if pnl < 0.0:
            cur_loss_streak += 1
            if cur_loss_streak > max_consecutive_losses:
                max_consecutive_losses = cur_loss_streak
        else:
            cur_loss_streak = 0

    avg_holding_days = sum(holding_days_list) / float(len(holding_days_list))
    return win_rate, profit_loss_ratio, avg_holding_days, profit_factor, max_consecutive_losses


def compute_backtest_metrics(
    equity_curve: list[dict[str, Any]],
    trades: list[TradeRecord],
    initial_capital: float,
    benchmark_return: float = 0.0,
    buy_and_hold_return: float = 0.0,
    ma20_baseline_return: float = 0.0,
    corporate_actions_by_code: dict[str, dict[str, CorporateAction] | list[CorporateAction]] | None = None,
    benchmark_return_type: str = "price_return",
    estimated_annual_dividend_yield: float = 0.02,
) -> BacktestMetrics:
    """Compute standardized backtest performance, risk, and trade attribution metrics."""
    init_cap = float(initial_capital)
    equities = [float(pt["equity"]) for pt in equity_curve if "equity" in pt]
    n_days = len(equities)

    final_equity = equities[-1] if n_days > 0 else init_cap

    if init_cap > 0.0 and n_days > 0:
        ratio = final_equity / init_cap
        total_return = ratio - 1.0
        if ratio <= 0.0:
            annual_return = -1.0
        else:
            annual_return = (ratio ** (_ANNUAL_TRADING_DAYS / max(n_days, 1))) - 1.0
    else:
        total_return = 0.0
        annual_return = 0.0

    # Max drawdown as positive magnitude in [0.0, 1.0] and longest underwater recovery streak
    max_drawdown = 0.0
    max_drawdown_recovery_days = 0
    if n_days > 0:
        peak = max(init_cap, equities[0]) if init_cap > 0.0 else equities[0]
        cur_recovery_days = 0
        for eq in equities:
            if eq >= peak - 1e-9:
                peak = max(peak, eq)
                cur_recovery_days = 0
            else:
                cur_recovery_days += 1
                if cur_recovery_days > max_drawdown_recovery_days:
                    max_drawdown_recovery_days = cur_recovery_days
            if peak > 0.0:
                dd = (peak - eq) / peak
                if dd > max_drawdown:
                    max_drawdown = dd
        max_drawdown = min(1.0, max(0.0, max_drawdown))

    # Daily returns & annualized volatility, Sharpe, Sortino
    sharpe_ratio = 0.0
    sortino_ratio = 0.0
    annual_volatility = 0.0
    daily_returns: list[float] = []
    if n_days >= 2:
        for idx in range(1, n_days):
            prev_eq = equities[idx - 1]
            if prev_eq > 0.0:
                daily_returns.append((equities[idx] / prev_eq) - 1.0)
        if len(daily_returns) >= 2:
            ret_arr = np.asarray(daily_returns, dtype=float)
            vol_daily = float(np.std(ret_arr, ddof=1))
            if math.isfinite(vol_daily):
                annual_volatility = vol_daily * math.sqrt(_ANNUAL_TRADING_DAYS)

            rf_daily = _RISK_FREE_ANNUAL_RATE / _ANNUAL_TRADING_DAYS
            excess = ret_arr - rf_daily
            mean_excess = float(np.mean(excess))
            std = float(np.std(excess, ddof=1))
            if std > 1e-12 and math.isfinite(std):
                sharpe_ratio = (mean_excess / std) * math.sqrt(_ANNUAL_TRADING_DAYS)

            downside = np.minimum(excess, 0.0)
            downside_std = float(np.sqrt(np.mean(downside * downside)))
            if downside_std > 1e-12 and math.isfinite(downside_std):
                sortino_ratio = (mean_excess / downside_std) * math.sqrt(_ANNUAL_TRADING_DAYS)

    # Benchmark-relative metrics: Information Ratio, Alpha, Beta
    information_ratio = 0.0
    alpha = 0.0
    beta = 0.0
    if len(equity_curve) >= 2:
        paired_port: list[float] = []
        paired_bench: list[float] = []
        for idx in range(1, len(equity_curve)):
            prev_pt = equity_curve[idx - 1]
            curr_pt = equity_curve[idx]
            pe = float(prev_pt.get("equity", 0.0))
            ce = float(curr_pt.get("equity", 0.0))
            pb = float(prev_pt.get("benchmark_nav", 0.0))
            cb = float(curr_pt.get("benchmark_nav", 0.0))
            if pe > 0.0 and ce > 0.0 and pb > 0.0 and cb > 0.0:
                paired_port.append((ce / pe) - 1.0)
                paired_bench.append((cb / pb) - 1.0)
        if len(paired_port) >= 2:
            port_arr = np.asarray(paired_port, dtype=float)
            bench_arr = np.asarray(paired_bench, dtype=float)
            active = port_arr - bench_arr
            te_daily = float(np.std(active, ddof=1))
            if te_daily > 1e-12 and math.isfinite(te_daily):
                information_ratio = (float(np.mean(active)) / te_daily) * math.sqrt(_ANNUAL_TRADING_DAYS)

            bench_var = float(np.var(bench_arr, ddof=1))
            if bench_var > 1e-16 and math.isfinite(bench_var):
                cov = float(np.cov(port_arr, bench_arr, ddof=1)[0, 1])
                beta = cov / bench_var
                rf_daily = _RISK_FREE_ANNUAL_RATE / _ANNUAL_TRADING_DAYS
                alpha = (
                    float(np.mean(port_arr - rf_daily))
                    - beta * float(np.mean(bench_arr - rf_daily))
                ) * _ANNUAL_TRADING_DAYS

    calmar_ratio = (annual_return / max_drawdown) if max_drawdown > 1e-9 else 0.0

    # One-way annualized turnover (0.5 * two-sided traded notional / avg_equity * 252 / n_days);
    # distinct from StrategyConfig.max_daily_turnover which caps daily two-sided sell + buy weight.
    avg_equity = float(np.mean(equities)) if n_days > 0 else init_cap
    if avg_equity <= 0.0:
        avg_equity = init_cap
    total_traded_notional = sum(
        float(t.gross_amount) if t.gross_amount > 0 else float(t.shares * t.price)
        for t in trades
    )
    annual_turnover = (
        (0.5 * total_traded_notional / avg_equity) * (_ANNUAL_TRADING_DAYS / max(n_days, 1))
        if (avg_equity > 0.0 and n_days > 0)
        else 0.0
    )

    win_rate, profit_loss_ratio, avg_holding_days, profit_factor, max_consecutive_losses = (
        _compute_closed_trade_stats(
            trades,
            corporate_actions_by_code=corporate_actions_by_code,
        )
    )
    total_fees = round(sum(float(t.total_fee) for t in trades), 2)
    fee_drag_pct = (total_fees / init_cap) if init_cap > 0.0 else 0.0
    excess_return = total_return - float(benchmark_return)
    bm_type = str(benchmark_return_type or "price_return").strip().lower()
    if bm_type not in ("price_return", "total_return"):
        bm_type = "price_return"
    if bm_type == "price_return" and n_days > 0 and estimated_annual_dividend_yield > 0.0:
        years = float(n_days) / _ANNUAL_TRADING_DAYS
        est_div_gap = ((1.0 + float(estimated_annual_dividend_yield)) ** years) - 1.0
    else:
        est_div_gap = 0.0
    est_tr_excess = excess_return - est_div_gap

    return BacktestMetrics(
        total_return=round(total_return, 6),
        annual_return=round(annual_return, 6),
        max_drawdown=round(max_drawdown, 6),
        sharpe_ratio=round(sharpe_ratio, 4),
        calmar_ratio=round(calmar_ratio, 4),
        win_rate=round(win_rate, 6),
        profit_loss_ratio=(round(profit_loss_ratio, 4) if profit_loss_ratio is not None else None),
        avg_holding_days=round(avg_holding_days, 2),
        trade_count=len(trades),
        total_fees=total_fees,
        fee_drag_pct=round(fee_drag_pct, 6),
        benchmark_return=round(float(benchmark_return), 6),
        excess_return=round(excess_return, 6),
        buy_and_hold_return=round(float(buy_and_hold_return), 6),
        ma20_baseline_return=round(float(ma20_baseline_return), 6),
        final_equity=round(final_equity, 2),
        sortino_ratio=round(sortino_ratio, 4),
        annual_volatility=round(annual_volatility, 6),
        information_ratio=round(information_ratio, 4),
        alpha=round(alpha, 6),
        beta=round(beta, 4),
        annual_turnover=round(annual_turnover, 4),
        profit_factor=(round(profit_factor, 4) if profit_factor is not None else None),
        max_consecutive_losses=max_consecutive_losses,
        max_drawdown_recovery_days=max_drawdown_recovery_days,
        benchmark_return_type=bm_type,
        price_excess_return=round(excess_return, 6),
        estimated_dividend_gap=round(est_div_gap, 6),
        estimated_tr_excess_return=round(est_tr_excess, 6),
    )


def compute_regime_breakdown(
    equity_curve: list[dict[str, Any]],
) -> dict[str, RegimePerformance]:
    """Compute performance attribution grouped by daily market regime label."""
    if not equity_curve:
        return {}

    grouped_rets: dict[str, list[float]] = defaultdict(list)
    grouped_pos: dict[str, list[float]] = defaultdict(list)

    for idx, pt in enumerate(equity_curve):
        regime_val = str(pt.get("regime", "") or "").strip()
        if not regime_val:
            continue

        if idx == 0:
            nav0 = pt.get("nav")
            day_ret = (float(nav0) - 1.0) if (nav0 is not None and float(nav0) > 0.0) else 0.0
        else:
            prev_eq = float(equity_curve[idx - 1].get("equity", 0.0))
            curr_eq = float(pt.get("equity", 0.0))
            day_ret = ((curr_eq / prev_eq) - 1.0) if prev_eq > 0.0 else 0.0

        grouped_rets[regime_val].append(day_ret)
        grouped_pos[regime_val].append(float(pt.get("position_ratio", 0.0)))

    ordered_keys = [k for k in ("BULL", "NEUTRAL", "BEAR", "CRASH") if k in grouped_rets]
    for k in grouped_rets:
        if k not in ordered_keys:
            ordered_keys.append(k)

    result: dict[str, RegimePerformance] = {}
    for reg in ordered_keys:
        rets = grouped_rets[reg]
        pos_ratios = grouped_pos[reg]
        days = len(rets)
        if days <= 0:
            continue

        nav = 1.0
        peak = 1.0
        max_dd = 0.0
        for r in rets:
            nav *= max(0.0, 1.0 + r)
            if nav > peak:
                peak = nav
            if peak > 0.0:
                dd = (peak - nav) / peak
                if dd > max_dd:
                    max_dd = dd

        total_ret = nav - 1.0
        if nav <= 0.0:
            ann_ret = -1.0
        else:
            ann_ret = (nav ** (_ANNUAL_TRADING_DAYS / max(days, 1))) - 1.0

        result[reg] = RegimePerformance(
            regime=reg,
            days=days,
            total_return=round(total_ret, 6),
            annual_return=round(ann_ret, 6),
            max_drawdown=round(min(1.0, max(0.0, max_dd)), 6),
            avg_position_ratio=round(sum(pos_ratios) / float(days), 6),
        )
    return result


DEFAULT_STRESS_SCENARIOS: tuple[tuple[str, str, str, str], ...] = (
    ("bear_2022", "2022 全年熊市", "2022-01-01", "2022-12-31"),
    ("microcap_crisis_2024q1", "2024.01-02 小微盘流动性危机", "2024-01-01", "2024-02-29"),
    ("whipsaw_2024q3q4", "2024.09-10 急涨急跌风格切换", "2024-09-20", "2024-10-31"),
    ("tariff_shock_2025q2", "2025.04 关税外部冲击", "2025-03-20", "2025-05-15"),
)


def compute_stress_scenarios(
    equity_curve: list[dict[str, Any]],
    scenarios: tuple[tuple[str, str, str, str], ...] | list[tuple[str, str, str, str]] | None = None,
    min_trading_days: int = 10,
) -> list[StressScenarioPerformance]:
    """Slice backtest equity curve across canonical A-share extreme stress regimes."""
    if not equity_curve:
        return []
    specs = scenarios if scenarios is not None else DEFAULT_STRESS_SCENARIOS
    min_days = max(2, int(min_trading_days))
    out: list[StressScenarioPerformance] = []

    for sc_id, sc_name, sc_start, sc_end in specs:
        first_idx: int | None = None
        last_idx: int | None = None
        for idx, pt in enumerate(equity_curve):
            td = str(pt.get("trade_date", ""))[:10]
            if sc_start <= td <= sc_end:
                if first_idx is None:
                    first_idx = idx
                last_idx = idx
        if first_idx is None or last_idx is None:
            continue
        sub = equity_curve[first_idx : last_idx + 1]
        n_days = len(sub)
        if n_days < min_days:
            continue

        # Anchor base equity & benchmark to the day immediately preceding the window when available
        prev_pt = equity_curve[first_idx - 1] if first_idx > 0 else sub[0]
        base_eq = float(prev_pt.get("equity", 0.0))
        base_bm = float(prev_pt.get("benchmark_nav", 0.0))
        end_eq = float(sub[-1].get("equity", 0.0))
        end_bm = float(sub[-1].get("benchmark_nav", 0.0))

        total_ret = ((end_eq / base_eq) - 1.0) if base_eq > 0.0 else 0.0
        bench_ret = ((end_bm / base_bm) - 1.0) if base_bm > 0.0 else 0.0
        excess_ret = total_ret - bench_ret

        # Window max drawdown (starting from base_eq)
        peak = base_eq if base_eq > 0.0 else float(sub[0].get("equity", 0.0))
        max_dd = 0.0
        daily_rets: list[float] = []
        prev_e = base_eq
        pos_ratios: list[float] = []
        for pt in sub:
            eq = float(pt.get("equity", 0.0))
            if eq > peak:
                peak = eq
            if peak > 0.0:
                dd = (peak - eq) / peak
                if dd > max_dd:
                    max_dd = dd
            if prev_e > 0.0 and eq > 0.0:
                daily_rets.append((eq / prev_e) - 1.0)
            prev_e = eq
            pos_ratios.append(float(pt.get("position_ratio", 0.0)))

        sharpe = 0.0
        if len(daily_rets) >= 2:
            arr = np.asarray(daily_rets, dtype=float)
            rf_d = _RISK_FREE_ANNUAL_RATE / _ANNUAL_TRADING_DAYS
            ex = arr - rf_d
            std = float(np.std(ex, ddof=1))
            if std > 1e-12 and math.isfinite(std):
                sharpe = (float(np.mean(ex)) / std) * math.sqrt(_ANNUAL_TRADING_DAYS)

        out.append(
            StressScenarioPerformance(
                scenario_id=sc_id,
                name=sc_name,
                start_date=str(sub[0]["trade_date"])[:10],
                end_date=str(sub[-1]["trade_date"])[:10],
                trading_days=n_days,
                total_return=round(total_ret, 6),
                benchmark_return=round(bench_ret, 6),
                excess_return=round(excess_ret, 6),
                max_drawdown=round(min(1.0, max(0.0, max_dd)), 6),
                sharpe_ratio=round(sharpe, 4),
                avg_position_ratio=round(sum(pos_ratios) / float(n_days), 6),
            )
        )
    return out


def index_bars_for_risk_attribution(
    bars_by_code: dict[str, pd.DataFrame],
) -> dict[str, tuple[list[str], list[float], dict[str, int]]]:
    """Pre-index per-symbol sorted (trade_date -> adj_close fallback raw_close) for risk attribution."""
    indexed_bars: dict[str, tuple[list[str], list[float], dict[str, int]]] = {}
    for raw_code, df in (bars_by_code or {}).items():
        if df is None or df.empty or "trade_date" not in df.columns:
            continue
        has_adj = "adj_close" in df.columns
        has_raw = "raw_close" in df.columns
        if not (has_adj or has_raw):
            continue

        td_s = df["trade_date"]
        if td_s.is_monotonic_increasing and td_s.is_unique:
            work = df
            td_vals = td_s.to_numpy()
        else:
            cols = ["trade_date"]
            if has_adj:
                cols.append("adj_close")
            if has_raw:
                cols.append("raw_close")
            work = df[cols].copy()
            work["trade_date"] = work["trade_date"].astype(str)
            work = (
                work.sort_values("trade_date", kind="mergesort")
                .drop_duplicates(subset=["trade_date"], keep="last")
            )
            td_vals = work["trade_date"].to_numpy()

        n = len(work)
        if has_adj:
            adj_arr = pd.to_numeric(work["adj_close"], errors="coerce").to_numpy(dtype=np.float64, copy=False)
        else:
            adj_arr = np.full(n, np.nan, dtype=np.float64)
        if has_raw:
            raw_arr = pd.to_numeric(work["raw_close"], errors="coerce").to_numpy(dtype=np.float64, copy=False)
        else:
            raw_arr = np.full(n, np.nan, dtype=np.float64)

        price_arr = np.where(adj_arr > 0.0, adj_arr, raw_arr)
        valid_mask = np.isfinite(price_arr) & (price_arr > 0.0)
        if not np.any(valid_mask):
            continue

        if np.all(valid_mask):
            sym_dates = [str(d) for d in td_vals.tolist()]
            sym_prices = price_arr.tolist()
        else:
            sym_dates = [str(d) for d in td_vals[valid_mask].tolist()]
            sym_prices = price_arr[valid_mask].tolist()
        sym_idx_map = {d: idx for idx, d in enumerate(sym_dates)}
        entry = (sym_dates, sym_prices, sym_idx_map)
        indexed_bars[raw_code] = entry
        try:
            indexed_bars.setdefault(normalize_code(raw_code), entry)
        except ValueError:
            pass
    return indexed_bars


def compute_risk_attribution(
    events: list[RiskEventRecord],
    bars_by_code: dict[str, pd.DataFrame],
    calendar: list[str],
    horizon_days: int = 10,
    preindexed_bars: dict[str, tuple[list[str], list[float], dict[str, int]]] | None = None,
) -> RiskAttributionSummary:
    """Attribute forward N-day avoided loss vs missed gain across triggered risk rules."""
    eff_horizon = max(1, int(horizon_days))
    if not events:
        return RiskAttributionSummary(horizon_days=eff_horizon)

    cal_list = [str(d) for d in calendar] if calendar else []
    cal_idx_map: dict[str, int] = {d: idx for idx, d in enumerate(cal_list)}
    cal_last_idx = len(cal_list) - 1

    indexed_bars = (
        preindexed_bars
        if preindexed_bars is not None
        else index_bars_for_risk_attribution(bars_by_code)
    )

    stats: dict[str, dict[str, Any]] = {}
    for ev in events:
        rule_name = str(ev.rule_name or "UNKNOWN")
        notional = max(0.0, float(ev.notional_amount))
        bucket = stats.setdefault(
            rule_name,
            {
                "trigger_count": 0,
                "total_notional": 0.0,
                "evaluated_count": 0,
                "avoided_loss_amount": 0.0,
                "missed_gain_amount": 0.0,
                "win_count": 0,
            },
        )
        bucket["trigger_count"] += 1
        bucket["total_notional"] += notional

        code = str(ev.code or "").strip()
        if not code or code == "PORTFOLIO":
            continue

        sym_entry = indexed_bars.get(code)
        if sym_entry is None:
            try:
                sym_entry = indexed_bars.get(normalize_code(code))
            except ValueError:
                sym_entry = None
        if sym_entry is None:
            continue

        sym_dates, sym_prices, sym_idx_map = sym_entry
        td = str(ev.trade_date or "")
        sym_idx = sym_idx_map.get(td)
        if sym_idx is None:
            continue

        sym_last_idx = len(sym_dates) - 1
        if sym_idx >= sym_last_idx:
            # Final available bar for this symbol: 0 forward bars, exclude from evaluated_count
            continue

        fwd_sym_idx: int | None = None
        if cal_list and td in cal_idx_map:
            cal_idx = cal_idx_map[td]
            if cal_idx + eff_horizon > cal_last_idx:
                # Tail window shorter than horizon_days: exclude from evaluated_count
                continue
            target_cal_date = cal_list[cal_idx + eff_horizon]
            if target_cal_date in sym_idx_map:
                fwd_sym_idx = sym_idx_map[target_cal_date]
            else:
                fwd_sym_idx = bisect_right(sym_dates, target_cal_date) - 1
                if fwd_sym_idx <= sym_idx:
                    continue
        else:
            if sym_idx + eff_horizon > sym_last_idx:
                continue
            fwd_sym_idx = sym_idx + eff_horizon

        p0 = sym_prices[sym_idx]
        p_fwd = sym_prices[fwd_sym_idx]
        if p0 <= 0.0 or p_fwd <= 0.0 or not (math.isfinite(p0) and math.isfinite(p_fwd)):
            continue

        fwd_ret = (p_fwd / p0) - 1.0
        bucket["evaluated_count"] += 1
        if fwd_ret < 0.0:
            bucket["avoided_loss_amount"] += notional * (-fwd_ret)
            bucket["win_count"] += 1
        elif fwd_ret > 0.0:
            bucket["missed_gain_amount"] += notional * fwd_ret

    rules: list[RiskRuleAttribution] = []
    for rule_name, b in stats.items():
        eval_cnt = int(b["evaluated_count"])
        avoided = round(float(b["avoided_loss_amount"]), 2)
        missed = round(float(b["missed_gain_amount"]), 2)
        net_val = round(avoided - missed, 2)
        win_rate = round((b["win_count"] / float(eval_cnt)) if eval_cnt > 0 else 0.0, 6)
        rules.append(
            RiskRuleAttribution(
                rule_name=rule_name,
                trigger_count=int(b["trigger_count"]),
                total_notional=round(float(b["total_notional"]), 2),
                evaluated_count=eval_cnt,
                avoided_loss_amount=avoided,
                missed_gain_amount=missed,
                net_value_added=net_val,
                win_rate=win_rate,
            )
        )

    rules.sort(key=lambda r: (-abs(r.net_value_added), -r.trigger_count, r.rule_name))
    total_avoided = round(sum(r.avoided_loss_amount for r in rules), 2)
    total_missed = round(sum(r.missed_gain_amount for r in rules), 2)
    total_net = round(total_avoided - total_missed, 2)

    return RiskAttributionSummary(
        horizon_days=eff_horizon,
        total_events=len(events),
        total_avoided_loss=total_avoided,
        total_missed_gain=total_missed,
        net_value_added=total_net,
        rules=rules,
    )
