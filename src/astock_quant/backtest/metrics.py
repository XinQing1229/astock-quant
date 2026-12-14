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
    ExecutionGapComparison,
    L1L2GateCheck,
    L1L2GateResult,
    L3GateCheck,
    L3GateResult,
    LayeredBacktestLayer,
    OrderSide,
    RegimePerformance,
    RiskAttributionSummary,
    RiskEventRecord,
    RiskRuleAttribution,
    SlippageStressPoint,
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
    extra_rule_stats: dict[str, dict[str, Any]] | None = None,
) -> RiskAttributionSummary:
    """Attribute forward N-day avoided loss vs missed gain across triggered risk rules."""
    eff_horizon = max(1, int(horizon_days))
    if not events and not extra_rule_stats:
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

    if extra_rule_stats:
        for rule_name, eb in extra_rule_stats.items():
            bucket = stats.setdefault(
                str(rule_name),
                {
                    "trigger_count": 0,
                    "total_notional": 0.0,
                    "evaluated_count": 0,
                    "avoided_loss_amount": 0.0,
                    "missed_gain_amount": 0.0,
                    "win_count": 0,
                },
            )
            bucket["trigger_count"] += int(eb.get("trigger_count", 0))
            bucket["total_notional"] += float(eb.get("total_notional", 0.0))
            bucket["evaluated_count"] += int(eb.get("evaluated_count", 0))
            bucket["avoided_loss_amount"] += float(eb.get("avoided_loss_amount", 0.0))
            bucket["missed_gain_amount"] += float(eb.get("missed_gain_amount", 0.0))
            bucket["win_count"] += int(eb.get("win_count", 0))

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
        total_events=sum(r.trigger_count for r in rules),
        total_avoided_loss=total_avoided,
        total_missed_gain=total_missed,
        net_value_added=total_net,
        rules=rules,
    )


_L1_L2_NON_RISK_OVERLAY_RULES: frozenset[str] = frozenset(
    {
        "PRETRADE_GATE",
        "RANK_ENTER_FILTER",
        "MAX_POSITIONS_CAP",
        "ONE_LOT_EXCEEDS_CAP",
        "PROTECTED_HOLDING_NO_BUY",
        "SIGNAL_SELL",
        "RANK_EXIT",
        "DEFENSIVE_REBALANCE_TRIM",
    }
)


def evaluate_l1_l2_gate(
    layers: list[LayeredBacktestLayer],
    risk_attribution: RiskAttributionSummary | None,
    *,
    fill_mode: str = "next_open",
    initial_capital: float = 100000.0,
    min_sharpe_lift: float = 0.05,
    min_calmar_lift: float = 0.05,
    max_annual_exec_drag: float = 0.04,
    min_rule_eval_count: int = 5,
    material_rule_drag_ratio: float = 0.02,
) -> L1L2GateResult:
    """Evaluate Fail-Closed L1-L2 gate (3-layer attribution + risk rule net value added)."""
    by_id = {layer.layer_id: layer for layer in layers}
    l1 = by_id.get("L1_SIGNAL")
    l2 = by_id.get("L2_RISK_OVERLAY")
    l3 = by_id.get("L3_EXECUTION_NET")

    if l1 is None or l2 is None or l3 is None or (l1.trade_count == 0 and l2.trade_count == 0 and l3.trade_count == 0):
        return L1L2GateResult(
            passed=False,
            tier="INSUFFICIENT_DATA",
            fill_mode=fill_mode,
            checks=[
                L1L2GateCheck(
                    name="layered_sample",
                    passed=False,
                    actual="三层归因缺少有效成交样本",
                    threshold="L1/L2/L3 完整且存在有效交易",
                    detail="无法评估风控层增益与执行摩擦",
                )
            ],
            block_reasons=["三层归因样本不足，无法判定 L1-L2 门禁"],
            summary="L1-L2 门禁阻断 (INSUFFICIENT_DATA)：三层归因样本不足",
        )

    checks: list[L1L2GateCheck] = []
    block_reasons: list[str] = []
    negative_rules: list[str] = []

    # 1. Risk overlay must NOT simultaneously reduce return AND increase drawdown (red line)
    ann_ret_delta = l2.annual_return - l1.annual_return
    mdd_delta = l2.max_drawdown - l1.max_drawdown  # negative means drawdown reduced
    not_dominated = not (ann_ret_delta < 0.0 and mdd_delta > 0.0)
    checks.append(
        L1L2GateCheck(
            name="risk_overlay_not_dominated",
            passed=not_dominated,
            actual=f"L2-L1 年化收益={ann_ret_delta:+.2%}, MaxDD变化={mdd_delta:+.2%}",
            threshold="禁止同时拉低收益且扩大回撤",
            detail="风控叠加层双输红线检验",
        )
    )
    if not not_dominated:
        block_reasons.append(
            f"风控层双输（L2 相对 L1 年化收益 {ann_ret_delta:+.2%} 且 MaxDD 扩大 {mdd_delta:+.2%}）"
        )

    # 2. Risk overlay efficiency: L2 Sharpe & Calmar must meaningfully improve over L1
    sharpe_lift = l2.sharpe_ratio - l1.sharpe_ratio
    calmar_lift = l2.calmar_ratio - l1.calmar_ratio
    eff_ok = (sharpe_lift >= min_sharpe_lift) and (calmar_lift >= min_calmar_lift)
    eff_excellent = (sharpe_lift >= 0.15) and (calmar_lift >= 0.15) and (mdd_delta <= -0.03)
    checks.append(
        L1L2GateCheck(
            name="risk_overlay_efficiency",
            passed=eff_ok,
            actual=(
                f"Sharpe {l1.sharpe_ratio:.2f}->{l2.sharpe_ratio:.2f} ({sharpe_lift:+.2f}), "
                f"Calmar {l1.calmar_ratio:.2f}->{l2.calmar_ratio:.2f} ({calmar_lift:+.2f})"
            ),
            threshold=f"ΔSharpe >= {min_sharpe_lift:+.2f} 且 ΔCalmar >= {min_calmar_lift:+.2f}",
            detail="L2 风控层风险调整效率相对 L1 纯信号层的提升",
        )
    )
    if not eff_ok:
        block_reasons.append(
            f"风控层风险调整效率提升不足 (ΔSharpe={sharpe_lift:+.2f}, ΔCalmar={calmar_lift:+.2f})"
        )

    # 3. Execution & cost friction (L3 vs L2) bounded and L3 keeps positive Sharpe
    ann_exec_drag = l2.annual_return - l3.annual_return  # positive = L3 worse than L2
    exec_ok = (ann_exec_drag <= max_annual_exec_drag) and (l3.sharpe_ratio > 0.0)
    exec_excellent = (ann_exec_drag <= 0.025) and (l3.sharpe_ratio >= 0.60)
    checks.append(
        L1L2GateCheck(
            name="execution_friction_bounded",
            passed=exec_ok,
            actual=(
                f"L2->L3({fill_mode}) 年化拖累={ann_exec_drag:+.2%}, "
                f"L3 Sharpe={l3.sharpe_ratio:.2f}, 换手={l3.annual_turnover:.2f}x"
            ),
            threshold=f"年化拖累 <= {max_annual_exec_drag:.1%} 且 L3 Sharpe > 0.00",
            detail="L3 执行与交易成本层相对 L2 零成本层的拖累边界",
        )
    )
    if not exec_ok:
        block_reasons.append(
            f"L3 执行摩擦过高或净值失真 (年化拖累={ann_exec_drag:+.2%}, L3 Sharpe={l3.sharpe_ratio:.2f})"
        )

    # 4. Risk rule attribution net value added audit (portfolio risk-overlay rules only;
    # exclude universe/capacity screening filters and pure signal exits whose notional sums
    # scale with rejected universe size rather than portfolio equity).
    cap_base = max(1.0, float(initial_capital))
    drag_amt_threshold = -abs(float(material_rule_drag_ratio)) * cap_base
    evaluated_rules = (
        [
            r
            for r in risk_attribution.rules
            if r.evaluated_count > 0 and r.rule_name not in _L1_L2_NON_RISK_OVERLAY_RULES
        ]
        if risk_attribution is not None
        else []
    )
    if not evaluated_rules:
        checks.append(
            L1L2GateCheck(
                name="risk_rule_net_value_added",
                passed=True,
                actual="无达到前瞻评估窗口的组合风控规则触发事件",
                threshold="组合风控规则总净增值 >= 0 且无显著负贡献规则",
                detail="组合风控规则前瞻 10D 净增值审计（剔除全池筛选/信号退出项）",
            )
        )
    else:
        overlay_avoided = round(sum(r.avoided_loss_amount for r in evaluated_rules), 2)
        overlay_missed = round(sum(r.missed_gain_amount for r in evaluated_rules), 2)
        overlay_net = round(overlay_avoided - overlay_missed, 2)
        for r in evaluated_rules:
            if r.evaluated_count >= min_rule_eval_count and r.net_value_added < drag_amt_threshold:
                negative_rules.append(
                    f"{r.rule_name}(评估{r.evaluated_count}次, 胜率{r.win_rate:.1%}, 净贡献¥{r.net_value_added:+,.0f})"
                )
        attr_ok = (overlay_net >= 0.0) and (len(negative_rules) == 0)
        neg_note = f", 显著负贡献={len(negative_rules)}条" if negative_rules else ""
        checks.append(
            L1L2GateCheck(
                name="risk_rule_net_value_added",
                passed=attr_ok,
                actual=(
                    f"组合风控净贡献=¥{overlay_net:+,.0f} "
                    f"(挽回¥{overlay_avoided:,.0f} / 踏空¥{overlay_missed:,.0f})"
                    f"{neg_note}"
                ),
                threshold=f"组合风控净贡献 >= ¥0 且单规则(>= {min_rule_eval_count}次)净贡献 >= ¥{drag_amt_threshold:,.0f}",
                detail="组合风控规则前瞻 10D 净增值审计（剔除全池筛选/信号退出项）",
            )
        )
        if not attr_ok:
            if negative_rules:
                block_reasons.append("存在显著负净增值风控规则：" + "；".join(negative_rules))
            else:
                block_reasons.append(
                    f"组合风控规则合计净贡献为负 (¥{overlay_net:+,.0f})"
                )

    passed = all(c.passed for c in checks)
    if passed and eff_excellent and exec_excellent:
        tier = "EXCELLENT"
    elif passed:
        tier = "PASS"
    else:
        tier = "FAIL"

    if passed:
        summary = (
            f"L1-L2 门禁通过 ({tier})：L2 相对 L1 ΔSharpe={sharpe_lift:+.2f}、"
            f"ΔCalmar={calmar_lift:+.2f}、MaxDD变化={mdd_delta:+.2%}；"
            f"L3({fill_mode}) 年化执行拖累={ann_exec_drag:+.2%}"
        )
    else:
        summary = "L1-L2 门禁阻断 (FAIL)：" + "；".join(block_reasons)

    return L1L2GateResult(
        passed=passed,
        tier=tier,
        fill_mode=fill_mode,
        checks=checks,
        negative_rules=negative_rules,
        block_reasons=block_reasons,
        summary=summary,
    )


def compute_breakeven_slippage_mult(
    slippage_curve: list[SlippageStressPoint],
) -> float | None:
    """Estimate slippage multiplier where benchmark excess_return crosses zero."""
    if not slippage_curve:
        return None
    pts = sorted(slippage_curve, key=lambda p: float(p.multiplier))
    if pts[0].excess_return <= 0.0:
        return 0.0
    for p1, p2 in zip(pts[:-1], pts[1:]):
        if p1.excess_return > 0.0 and p2.excess_return <= 0.0:
            denom = float(p1.excess_return) - float(p2.excess_return)
            frac = (float(p1.excess_return) / denom) if denom > 1e-12 else 0.0
            mult = float(p1.multiplier) + frac * (float(p2.multiplier) - float(p1.multiplier))
            return round(mult, 2)
    return round(float(pts[-1].multiplier), 2)


def evaluate_l3_gate(
    execution_gap: ExecutionGapComparison | None,
    slippage_curve: list[SlippageStressPoint],
    sensitivity_rows: list[dict[str, Any]],
    stress_scenarios: list[StressScenarioPerformance],
    *,
    fill_mode: str = "next_open",
    annual_turnover: float | None = None,
    min_next_open_sharpe: float = 0.55,
    max_fill_ann_diff: float = 0.04,
    slippage_pass_mult: float = 1.5,
    slippage_pass_min_sharpe: float = 0.55,
    min_plateau_positive_rate: float = 0.80,
    min_plateau_sharpe: float = 0.30,
    max_plateau_spike: float = 0.35,
    max_stress_mdd: float = 0.22,
    min_stress_excess: float = -0.10,
    max_annual_turnover: float = 5.0,
) -> L3GateResult:
    """Evaluate Fail-Closed L3 gate (execution consistency, slippage stress, parameter plateau, stress slices, turnover)."""
    breakeven_mult = compute_breakeven_slippage_mult(slippage_curve)

    open_row = None
    vwap_row = None
    if execution_gap is not None:
        for r in execution_gap.rows:
            if r.fill_mode == "next_open" and not r.intraday_stop:
                open_row = r
            elif r.fill_mode == "next_vwap" and not r.intraday_stop:
                vwap_row = r

    if (
        open_row is None
        or vwap_row is None
        or (open_row.trade_count == 0 and vwap_row.trade_count == 0)
    ):
        return L3GateResult(
            passed=False,
            tier="INSUFFICIENT_DATA",
            fill_mode=fill_mode,
            breakeven_slippage_mult=breakeven_mult,
            checks=[
                L3GateCheck(
                    name="execution_sample",
                    passed=False,
                    actual="缺少有效的 next_open / next_vwap 撮合样本",
                    threshold="next_open 与 next_vwap 均完整且存在有效交易",
                    detail="无法评估撮合一致性与执行鲁棒性",
                )
            ],
            block_reasons=["撮合对照样本不足，无法判定 L3 门禁"],
            summary="L3 门禁阻断 (INSUFFICIENT_DATA)：撮合对照样本不足",
        )

    checks: list[L3GateCheck] = []
    block_reasons: list[str] = []

    # 1. Fill consistency: next_open vs next_vwap (both without intraday_stop)
    fill_ann_diff = abs(float(open_row.annual_return) - float(vwap_row.annual_return))
    fill_ok = (
        float(open_row.excess_return) > 0.0
        and float(vwap_row.excess_return) > 0.0
        and float(open_row.sharpe_ratio) >= min_next_open_sharpe
        and fill_ann_diff <= max_fill_ann_diff
    )
    fill_excellent = (
        fill_ok
        and fill_ann_diff <= 0.025
        and float(open_row.sharpe_ratio) >= 0.80
    )
    checks.append(
        L3GateCheck(
            name="fill_consistency",
            passed=fill_ok,
            actual=(
                f"next_open 超额={open_row.excess_return:+.2%}/年化={open_row.annual_return:+.2%}/Sharpe={open_row.sharpe_ratio:.2f}, "
                f"next_vwap 超额={vwap_row.excess_return:+.2%}/年化={vwap_row.annual_return:+.2%}, "
                f"年化差={fill_ann_diff:.2%}"
            ),
            threshold=(
                f"双口径超额 > 0, next_open Sharpe >= {min_next_open_sharpe:.2f}, "
                f"|年化差| <= {max_fill_ann_diff:.1%}"
            ),
            detail="次日开盘与次日均价撮合一致性检验",
        )
    )
    if not fill_ok:
        block_reasons.append(
            f"撮合一致性未达标 (next_open超额={open_row.excess_return:+.2%}, "
            f"next_vwap超额={vwap_row.excess_return:+.2%}, Sharpe={open_row.sharpe_ratio:.2f}, "
            f"年化差={fill_ann_diff:.2%})"
        )

    # 2. Slippage stress curve (1.5x PASS / 2.0x EXCELLENT)
    pt_pass = next(
        (p for p in slippage_curve if abs(float(p.multiplier) - slippage_pass_mult) < 1e-6),
        None,
    )
    pt_2x = next(
        (p for p in slippage_curve if abs(float(p.multiplier) - 2.0) < 1e-6),
        None,
    )
    if pt_pass is None:
        slip_ok = False
        slip_excellent = False
        checks.append(
            L3GateCheck(
                name="slippage_stress_curve",
                passed=False,
                actual=f"缺少 {slippage_pass_mult:.1f}x 滑点压力测试点",
                threshold=f"{slippage_pass_mult:.1f}x 滑点下超额 > 0 且 Sharpe >= {slippage_pass_min_sharpe:.2f}",
                detail="滑点压力曲线与盈亏平衡倍数检验",
            )
        )
        block_reasons.append(f"滑点压力曲线缺少 {slippage_pass_mult:.1f}x 测试点")
    else:
        slip_ok = (
            float(pt_pass.excess_return) > 0.0
            and float(pt_pass.sharpe_ratio) >= slippage_pass_min_sharpe
        )
        slip_excellent = (
            slip_ok
            and pt_2x is not None
            and float(pt_2x.excess_return) > 0.0
            and float(pt_2x.sharpe_ratio) >= 0.60
        )
        be_str = (
            f">={breakeven_mult:.2f}x"
            if (breakeven_mult is not None and slippage_curve and all(p.excess_return > 0.0 for p in slippage_curve))
            else (f"{breakeven_mult:.2f}x" if breakeven_mult is not None else "-")
        )
        checks.append(
            L3GateCheck(
                name="slippage_stress_curve",
                passed=slip_ok,
                actual=(
                    f"{slippage_pass_mult:.1f}x 滑点: 超额={pt_pass.excess_return:+.2%}, "
                    f"Sharpe={pt_pass.sharpe_ratio:.2f}, 盈亏平衡倍数={be_str}"
                ),
                threshold=f"{slippage_pass_mult:.1f}x 滑点下超额 > 0 且 Sharpe >= {slippage_pass_min_sharpe:.2f}",
                detail="滑点压力曲线与盈亏平衡倍数检验",
            )
        )
        if not slip_ok:
            block_reasons.append(
                f"{slippage_pass_mult:.1f}x 滑点压力未通过 (超额={pt_pass.excess_return:+.2%}, "
                f"Sharpe={pt_pass.sharpe_ratio:.2f}, 盈亏平衡={be_str})"
            )

    # 3. Parameter plateau on 3x2 sensitivity grid
    if not sensitivity_rows:
        plateau_ok = False
        plateau_excellent = False
        checks.append(
            L3GateCheck(
                name="parameter_plateau",
                passed=False,
                actual="缺少参数敏感性网格数据",
                threshold=(
                    f"正收益/正Sharpe网格 >= {min_plateau_positive_rate:.0%}, "
                    f"min_Sharpe >= {min_plateau_sharpe:.2f}, max-median <= {max_plateau_spike:.2f}"
                ),
                detail="3x2 参数高原稳定性检验（严禁按最优格挑参）",
            )
        )
        block_reasons.append("缺少参数敏感性网格，无法验证参数高原")
    else:
        sharpes = [float(r.get("sharpe_ratio", 0.0)) for r in sensitivity_rows]
        pos_cells = sum(
            1
            for r in sensitivity_rows
            if float(r.get("sharpe_ratio", 0.0)) > 0.0 and float(r.get("annual_return", 0.0)) > 0.0
        )
        n_cells = len(sensitivity_rows)
        pos_rate = pos_cells / float(n_cells)
        min_sr = float(min(sharpes))
        med_sr = float(np.median(sharpes))
        max_sr = float(max(sharpes))
        spike = max_sr - med_sr
        std_sr = float(np.std(sharpes, ddof=1)) if n_cells >= 2 else 0.0

        plateau_ok = (
            pos_rate >= min_plateau_positive_rate
            and min_sr >= min_plateau_sharpe
            and spike <= max_plateau_spike
        )
        plateau_excellent = (
            plateau_ok
            and pos_rate >= 1.0 - 1e-9
            and min_sr >= 0.50
            and std_sr <= 0.12
        )
        checks.append(
            L3GateCheck(
                name="parameter_plateau",
                passed=plateau_ok,
                actual=(
                    f"正效格={pos_cells}/{n_cells} ({pos_rate:.0%}), "
                    f"Sharpe min/med/max={min_sr:.2f}/{med_sr:.2f}/{max_sr:.2f}, "
                    f"尖刺差={spike:.2f}, std={std_sr:.2f}"
                ),
                threshold=(
                    f"正效格 >= {min_plateau_positive_rate:.0%}, "
                    f"min_Sharpe >= {min_plateau_sharpe:.2f}, max-med <= {max_plateau_spike:.2f}"
                ),
                detail="3x2 参数高原稳定性检验（严禁按最优格挑参）",
            )
        )
        if not plateau_ok:
            block_reasons.append(
                f"参数高原未通过 (正效格={pos_cells}/{n_cells}, min_Sharpe={min_sr:.2f}, 尖刺差={spike:.2f})"
            )

    # 4. Extreme stress slices survival
    if not stress_scenarios:
        stress_ok = True
        stress_excellent = False
        checks.append(
            L3GateCheck(
                name="extreme_stress_survival",
                passed=True,
                actual="回测区间未覆盖典型极端压力切片（跳过阻断）",
                threshold=f"各极端切片 MaxDD <= {max_stress_mdd:.0%} 且超额 >= {min_stress_excess:+.0%}",
                detail="A股典型极端压力情景生存检验",
            )
        )
    else:
        worst_mdd_sc = max(stress_scenarios, key=lambda s: float(s.max_drawdown))
        worst_ex_sc = min(stress_scenarios, key=lambda s: float(s.excess_return))
        worst_mdd = float(worst_mdd_sc.max_drawdown)
        worst_ex = float(worst_ex_sc.excess_return)
        stress_ok = (worst_mdd <= max_stress_mdd) and (worst_ex >= min_stress_excess)
        stress_excellent = stress_ok and (worst_mdd <= 0.15) and (worst_ex >= -0.03)
        checks.append(
            L3GateCheck(
                name="extreme_stress_survival",
                passed=stress_ok,
                actual=(
                    f"覆盖 {len(stress_scenarios)} 个切片: 最差MaxDD={worst_mdd:.2%}({worst_mdd_sc.scenario_id}), "
                    f"最差超额={worst_ex:+.2%}({worst_ex_sc.scenario_id})"
                ),
                threshold=f"各切片 MaxDD <= {max_stress_mdd:.0%} 且超额 >= {min_stress_excess:+.0%}",
                detail="A股典型极端压力情景生存检验（不击穿 22% 熔断线）",
            )
        )
        if not stress_ok:
            block_reasons.append(
                f"极端压力切片未通过 (最差MaxDD={worst_mdd:.2%}[{worst_mdd_sc.scenario_id}], "
                f"最差超额={worst_ex:+.2%}[{worst_ex_sc.scenario_id}])"
            )

    # 5. Turnover bounded
    eff_turnover = annual_turnover
    if eff_turnover is None:
        pt_1x = next((p for p in slippage_curve if abs(float(p.multiplier) - 1.0) < 1e-6), None)
        if pt_1x is not None:
            eff_turnover = float(pt_1x.annual_turnover)
    if eff_turnover is None:
        turnover_ok = False
        turnover_excellent = False
        checks.append(
            L3GateCheck(
                name="turnover_bounded",
                passed=False,
                actual="缺少单边年化换手率数据",
                threshold=f"单边年化换手 <= {max_annual_turnover:.1f}x",
                detail="单边年化换手边界检验",
            )
        )
        block_reasons.append("缺少单边年化换手率数据")
    else:
        turnover_ok = float(eff_turnover) <= max_annual_turnover
        turnover_excellent = turnover_ok and (float(eff_turnover) <= 3.5)
        checks.append(
            L3GateCheck(
                name="turnover_bounded",
                passed=turnover_ok,
                actual=f"单边年化换手={eff_turnover:.2f}x ({fill_mode})",
                threshold=f"单边年化换手 <= {max_annual_turnover:.1f}x (优秀 <= 3.5x)",
                detail="压降 5 元最低佣金、滑点与人工下单负担",
            )
        )
        if not turnover_ok:
            block_reasons.append(
                f"单边年化换手超标 ({eff_turnover:.2f}x > {max_annual_turnover:.1f}x)"
            )

    passed = all(c.passed for c in checks)
    if passed and fill_excellent and slip_excellent and plateau_excellent and stress_excellent and turnover_excellent:
        tier = "EXCELLENT"
    elif passed:
        tier = "PASS"
    else:
        tier = "FAIL"

    if passed:
        summary = (
            f"L3 门禁通过 ({tier})：双口径年化差={fill_ann_diff:.2%}、"
            f"next_open Sharpe={open_row.sharpe_ratio:.2f}、"
            f"单边换手={eff_turnover:.2f}x"
        )
    else:
        summary = "L3 门禁阻断 (FAIL)：" + "；".join(block_reasons)

    return L3GateResult(
        passed=passed,
        tier=tier,
        fill_mode=fill_mode,
        breakeven_slippage_mult=breakeven_mult,
        checks=checks,
        block_reasons=block_reasons,
        summary=summary,
    )
