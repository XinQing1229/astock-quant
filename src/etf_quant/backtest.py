"""严格无前视 next_open 事件驱动回测引擎、分周期绩效统计与门禁验收。"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import math

import numpy as np
import pandas as pd

from astock_quant.core.stats import compute_return_performance_metrics
from etf_quant.config import EtfStrategyConfig, ExecutionConfig
from etf_quant.data import MarketDataBundle
from etf_quant.engines import CombinedDecision, create_etf_combiner
from etf_quant.indicators import TRADING_DAYS_PER_YEAR


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"


def compute_etf_commission(gross_amount: float, exec_cfg: ExecutionConfig) -> float:
    """ETF 交易手续费：免印花税与过户费，按免5或最低5元佣金精确计算。"""
    if gross_amount <= 0.0:
        return 0.0
    raw = gross_amount * exec_cfg.commission_rate
    if exec_cfg.exempt_min5:
        return round(raw, 2)
    return round(max(raw, exec_cfg.min_commission), 2)


def trim_buy_shares_to_cash(
    buy_shares: int,
    lot_size: int,
    fill_price: float,
    available_cash: float,
    exec_cfg: ExecutionConfig,
    *,
    round_gross: bool = False,
    cash_tolerance: float = 1e-9,
) -> tuple[int, float, float]:
    """Trim buy shares down by `lot_size` until gross + commission fits `available_cash`."""
    sh = int(buy_shares)
    while sh >= lot_size:
        raw_gross = sh * fill_price
        gross = round(raw_gross, 2) if round_gross else raw_gross
        comm = compute_etf_commission(gross, exec_cfg)
        if gross + comm <= available_cash + cash_tolerance:
            return sh, gross, comm
        sh -= lot_size
    return 0, 0.0, 0.0


@dataclass(frozen=True)
class TradeFill:
    trade_date: str
    signal_date: str
    code: str
    side: str  # BUY / SELL
    shares: int
    raw_open: float
    fill_price: float
    gross_amount: float
    commission: float
    slippage_cost: float
    reason: str


@dataclass(frozen=True)
class PeriodMetrics:
    label: str
    start_date: str
    end_date: str
    trading_days: int
    total_return: float
    cagr: float
    annual_vol: float
    sharpe: float
    sortino: float
    max_drawdown: float
    calmar: float
    annual_turnover: float
    trade_count: int
    total_commission: float
    total_slippage: float
    positive_year_ratio: float
    worst_year_return: float
    yearly_returns: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    actual: str
    threshold: str


@dataclass(frozen=True)
class GateReport:
    passed: bool
    checks: list[GateCheck]


@dataclass
class BacktestResult:
    config: EtfStrategyConfig
    nav_series: pd.Series
    drawdown_series: pd.Series
    weights_history: pd.DataFrame
    trades: list[TradeFill]
    full_metrics: PeriodMetrics
    is_metrics: PeriodMetrics | None
    oos_metrics: PeriodMetrics | None
    benchmark_metrics: PeriodMetrics | None
    premium_events: list[tuple[str, str]] = field(default_factory=list)


def compute_period_metrics(
    nav: pd.Series,
    trades: list[TradeFill],
    label: str = "Full",
    risk_free_rate: float = 0.02,
) -> PeriodMetrics:
    clean = nav.dropna()
    if len(clean) < 2:
        return PeriodMetrics(
            label=label,
            start_date=str(clean.index[0]) if len(clean) else "",
            end_date=str(clean.index[-1]) if len(clean) else "",
            trading_days=len(clean),
            total_return=0.0,
            cagr=0.0,
            annual_vol=0.0,
            sharpe=0.0,
            sortino=0.0,
            max_drawdown=0.0,
            calmar=0.0,
            annual_turnover=0.0,
            trade_count=0,
            total_commission=0.0,
            total_slippage=0.0,
            positive_year_ratio=0.0,
            worst_year_return=0.0,
            yearly_returns={},
        )

    start_d = str(clean.index[0])
    end_d = str(clean.index[-1])
    n_days = len(clean)
    rets = clean.pct_change().dropna()

    total_ret = float(clean.iloc[-1] / clean.iloc[0] - 1.0)
    years = max((n_days - 1) / TRADING_DAYS_PER_YEAR, 1.0 / TRADING_DAYS_PER_YEAR)
    peak = clean.cummax()
    dd = (peak - clean) / peak
    raw_max_dd = float(dd.max()) if len(dd) else 0.0

    cagr, ann_vol, sharpe, max_dd = compute_return_performance_metrics(
        rets.to_numpy(dtype=float),
        trading_days_per_year=TRADING_DAYS_PER_YEAR,
        risk_free_annual=risk_free_rate,
        total_return=total_ret,
        years=years,
        max_drawdown=raw_max_dd,
    )

    rf_daily = risk_free_rate / TRADING_DAYS_PER_YEAR
    excess = rets - rf_daily
    down = np.minimum(excess.to_numpy(dtype=float), 0.0)
    down_std = math.sqrt(float(np.mean(down * down))) * math.sqrt(TRADING_DAYS_PER_YEAR)
    sortino = (
        (float(excess.mean()) * TRADING_DAYS_PER_YEAR) / down_std
        if down_std > 1e-12
        else 0.0
    )

    calmar = cagr / max_dd if max_dd > 1e-12 else 0.0

    # Filter trades belonging to this period
    p_trades = [t for t in trades if start_d <= t.trade_date <= end_d]
    avg_nav = float(clean.mean())
    gross_vol = sum(t.gross_amount for t in p_trades)
    # One-way annualized turnover = 0.5 * two-way volume / avg_nav / years
    ann_turnover = (0.5 * gross_vol / avg_nav / years) if avg_nav > 1e-8 else 0.0
    tot_comm = sum(t.commission for t in p_trades)
    tot_slip = sum(t.slippage_cost for t in p_trades)

    # Calendar year returns (linked across year boundaries using prior year-end NAV)
    yearly: dict[str, float] = {}
    years_idx = pd.Index([str(d)[:4] for d in clean.index])
    unique_years = list(dict.fromkeys(years_idx))
    prev_end_val: float | None = None
    for yr in unique_years:
        mask = years_idx == yr
        sub = clean[mask]
        if len(sub) == 0:
            continue
        base_val = prev_end_val if prev_end_val is not None else float(sub.iloc[0])
        end_val = float(sub.iloc[-1])
        if base_val > 0:
            yearly[yr] = end_val / base_val - 1.0
        prev_end_val = end_val

    pos_ratio = (
        sum(1 for v in yearly.values() if v > 0.0) / len(yearly) if yearly else 0.0
    )
    worst_yr = min(yearly.values()) if yearly else 0.0

    return PeriodMetrics(
        label=label,
        start_date=start_d,
        end_date=end_d,
        trading_days=n_days,
        total_return=total_ret,
        cagr=cagr,
        annual_vol=ann_vol,
        sharpe=sharpe,
        sortino=sortino,
        max_drawdown=max_dd,
        calmar=calmar,
        annual_turnover=ann_turnover,
        trade_count=len(p_trades),
        total_commission=tot_comm,
        total_slippage=tot_slip,
        positive_year_ratio=pos_ratio,
        worst_year_return=worst_yr,
        yearly_returns=yearly,
    )


def evaluate_gates(
    result: BacktestResult,
    stress_result: BacktestResult | None = None,
) -> GateReport:
    """对照方案文档第八节 8.1 门禁清单自动验收。"""
    full = result.full_metrics
    is_m = result.is_metrics
    oos_m = result.oos_metrics

    checks: list[GateCheck] = [
        GateCheck(
            name="全周期年化 Sharpe",
            passed=full.sharpe >= 0.85,
            actual=f"{full.sharpe:.2f}",
            threshold=">= 0.85",
        ),
        GateCheck(
            name="全周期最大回撤",
            passed=full.max_drawdown <= 0.15,
            actual=f"{full.max_drawdown:.2%}",
            threshold="<= 15.00%",
        ),
        GateCheck(
            name="全周期 Calmar",
            passed=full.calmar >= 0.65,
            actual=f"{full.calmar:.2f}",
            threshold=">= 0.65",
        ),
        GateCheck(
            name="分年度胜率",
            passed=full.positive_year_ratio >= 0.70,
            actual=f"{full.positive_year_ratio:.1%}",
            threshold=">= 70.0%",
        ),
        GateCheck(
            name="单自然年最大亏损",
            passed=full.worst_year_return >= -0.10,
            actual=f"{full.worst_year_return:.2%}",
            threshold=">= -10.00%",
        ),
        GateCheck(
            name="单边年化换手率",
            passed=full.annual_turnover <= 15.0,
            actual=f"{full.annual_turnover:.2f}x",
            threshold="<= 15.00x",
        ),
    ]

    if oos_m is not None and is_m is not None:
        oos_sharpe_floor = max(0.0, 0.60 * is_m.sharpe)
        oos_ok = (
            oos_m.cagr > 0.0
            and oos_m.sharpe >= oos_sharpe_floor
            and oos_m.max_drawdown <= 0.15
        )
        checks.append(
            GateCheck(
                name="样本外稳定性 (OOS)",
                passed=oos_ok,
                actual=f"CAGR={oos_m.cagr:.2%}, Sharpe={oos_m.sharpe:.2f}, MaxDD={oos_m.max_drawdown:.2%}",
                threshold=f"CAGR>0, Sharpe>={oos_sharpe_floor:.2f}, MaxDD<=15%",
            )
        )

    if stress_result is not None:
        sm = stress_result.full_metrics
        checks.append(
            GateCheck(
                name="悲观滑点加压 (10bps) Sharpe",
                passed=sm.sharpe >= 0.70,
                actual=f"{sm.sharpe:.2f}",
                threshold=">= 0.70",
            )
        )

    return GateReport(passed=all(c.passed for c in checks), checks=checks)


def run_backtest(
    cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    start_date: str | None = None,
    end_date: str | None = None,
) -> BacktestResult:
    """运行严格 next_open 事件驱动回测。"""
    s_date = start_date or cfg.meta.start_date
    e_date = end_date or cfg.meta.end_date

    dates = data.dates
    eval_indices = [
        i
        for i, d in enumerate(dates)
        if (not s_date or d >= s_date) and (not e_date or d <= e_date)
    ]
    if len(eval_indices) < 2:
        raise ValueError(f"Insufficient trading days in range [{s_date}, {e_date}]")

    combiner = create_etf_combiner(cfg)
    combiner.reset()

    exec_cfg = cfg.execution
    port_cfg = cfg.portfolio
    lot_size = port_cfg.lot_size

    cash: float = float(exec_cfg.initial_capital)
    positions: dict[str, int] = {}
    last_known_raw: dict[str, float] = {}

    pending_target: dict[str, float] | None = None
    pending_signal_date: str = ""
    pending_reason: str = ""
    prev_drawdown_halted: bool = False
    prev_risk_scale: float = 1.0

    nav_records: list[tuple[str, float]] = []
    weights_records: list[dict[str, float]] = []
    trades: list[TradeFill] = []
    premium_events: list[tuple[str, str]] = []

    peak_nav: float = float(exec_cfg.initial_capital)
    raw_open_np = data._raw_open_np
    raw_close_np = data._raw_close_np
    is_susp_np = data._is_suspended_np
    code_to_idx = data._code_to_idx
    codes_with_idx = list(enumerate(data.codes))

    def _get_raw_price(idx: int, code: str, field_name: str) -> float | None:
        col_i = code_to_idx.get(code)
        if col_i is None:
            return None
        val = raw_open_np[idx, col_i] if field_name == "open" else raw_close_np[idx, col_i]
        if math.isnan(val) or val <= 0.0:
            return None
        return float(val)

    def _is_tradable(idx: int, code: str, price_field: str = "open") -> bool:
        col_i = code_to_idx.get(code)
        if col_i is None or is_susp_np[idx, col_i] != 0:
            return False
        val = raw_open_np[idx, col_i] if price_field == "open" else raw_close_np[idx, col_i]
        return not math.isnan(val) and val > 0.0

    def _execute_rebalance(
        idx: int,
        trade_date: str,
        target: dict[str, float],
        signal_date: str,
        reason: str,
        price_field: str,
    ) -> None:
        nonlocal cash
        ref_equity = cash
        for code, sh in positions.items():
            if sh <= 0:
                continue
            px = _get_raw_price(idx, code, price_field) or last_known_raw.get(code, 0.0)
            ref_equity += sh * px

        all_codes = sorted(set(positions.keys()) | set(target.keys()))
        sells: list[tuple[str, int, float, bool]] = []
        buys: list[tuple[str, float, float]] = []

        for code in all_codes:
            cur_sh = positions.get(code, 0)
            tgt_w = target.get(code, 0.0)
            if not _is_tradable(idx, code, price_field):
                continue
            px = _get_raw_price(idx, code, price_field)
            assert px is not None
            cur_val = cur_sh * px
            tgt_val = ref_equity * tgt_w
            delta_val = tgt_val - cur_val

            if tgt_w <= 1e-8 and cur_sh > 0:
                sells.append((code, cur_sh, px, True))
            elif delta_val < -port_cfg.min_trade_amount and cur_sh > 0:
                sell_sh = int((-delta_val) // (px * lot_size)) * lot_size
                sell_sh = min(cur_sh, sell_sh)
                if sell_sh > 0 and sell_sh * px >= port_cfg.min_trade_amount:
                    sells.append((code, sell_sh, px, False))
            elif delta_val > port_cfg.min_trade_amount:
                buys.append((code, delta_val, px))

        # Sells first
        for code, sell_sh, px, is_full in sells:
            fill_px = px * (1.0 - exec_cfg.slippage_rate)
            gross = sell_sh * fill_px
            comm = compute_etf_commission(gross, exec_cfg)
            slip_cost = sell_sh * px * exec_cfg.slippage_rate
            cash += gross - comm
            rem = positions.get(code, 0) - sell_sh
            if rem > 0 and not is_full:
                positions[code] = rem
            else:
                positions.pop(code, None)
            trades.append(
                TradeFill(
                    trade_date=trade_date,
                    signal_date=signal_date,
                    code=code,
                    side=OrderSide.SELL.value,
                    shares=sell_sh,
                    raw_open=px,
                    fill_price=fill_px,
                    gross_amount=gross,
                    commission=comm,
                    slippage_cost=slip_cost,
                    reason=reason,
                )
            )

        # Buys next (largest shortfall first)
        buys.sort(key=lambda x: x[1], reverse=True)
        total_buy_need = sum(b[1] for b in buys)
        usable_cash = max(0.0, cash - ref_equity * port_cfg.cash_buffer_ratio)
        cash_scale = min(1.0, usable_cash / total_buy_need) if total_buy_need > 1e-8 else 0.0

        for code, delta_val, px in buys:
            avail_now = max(0.0, cash - ref_equity * port_cfg.cash_buffer_ratio)
            alloc_budget = min(delta_val * cash_scale, avail_now)
            if alloc_budget < port_cfg.min_trade_amount:
                continue
            fill_px = px * (1.0 + exec_cfg.slippage_rate)
            lot_cost = fill_px * lot_size
            buy_sh = int(alloc_budget // lot_cost) * lot_size

            # Optional nearest-lot rounding for high-price (>=80 RMB/share) bond/cash ETFs
            if port_cfg.allow_nearest_lot_for_high_price and px >= 80.0:
                up_sh = buy_sh + lot_size
                up_gross = up_sh * fill_px
                up_comm = compute_etf_commission(up_gross, exec_cfg)
                if (
                    up_gross + up_comm <= avail_now + 1e-9
                    and abs(up_gross - alloc_budget) < abs(buy_sh * fill_px - alloc_budget)
                ):
                    buy_sh = up_sh

            buy_sh, gross, comm = trim_buy_shares_to_cash(
                buy_sh,
                lot_size,
                fill_px,
                cash,
                exec_cfg,
                round_gross=False,
                cash_tolerance=1e-9,
            )
            if buy_sh < lot_size or gross < port_cfg.min_trade_amount:
                continue
            slip_cost = buy_sh * px * exec_cfg.slippage_rate
            cash -= gross + comm
            positions[code] = positions.get(code, 0) + buy_sh
            trades.append(
                TradeFill(
                    trade_date=trade_date,
                    signal_date=signal_date,
                    code=code,
                    side=OrderSide.BUY.value,
                    shares=buy_sh,
                    raw_open=px,
                    fill_price=fill_px,
                    gross_amount=gross,
                    commission=comm,
                    slippage_cost=slip_cost,
                    reason=reason,
                )
            )

    for idx in eval_indices:
        trade_date = dates[idx]

        # Optional idle-cash overnight repo yield (1000 RMB units)
        if exec_cfg.idle_cash_annual_yield > 0.0 and cash >= 1000.0:
            investable_idle = math.floor(cash / 1000.0) * 1000.0
            cash += investable_idle * (exec_cfg.idle_cash_annual_yield / TRADING_DAYS_PER_YEAR)

        # 1) Apply corporate actions (cash dividends & bonus/split shares) at start of ex-date
        for code in list(positions.keys()):
            shares = positions[code]
            if shares <= 0:
                continue
            ca = data.corporate_actions.get(code, {}).get(trade_date)
            if ca is None:
                continue
            if ca.cash_dividend_per_share > 0.0:
                cash += shares * ca.cash_dividend_per_share
            if abs(ca.bonus_shares_ratio) > 1e-12:
                new_shares = int(round(shares * (1.0 + ca.bonus_shares_ratio)))
                if new_shares > 0:
                    positions[code] = new_shares
                else:
                    positions.pop(code, None)

        # 2) Execute pending target weights from previous day's close at today's raw_open (next_open)
        if pending_target is not None:
            _execute_rebalance(
                idx=idx,
                trade_date=trade_date,
                target=pending_target,
                signal_date=pending_signal_date,
                reason=pending_reason,
                price_field="open",
            )
            pending_target = None

        # 3) Mark-to-market at today's raw_close
        close_row = raw_close_np[idx]
        for col_i, code in codes_with_idx:
            cpx = close_row[col_i]
            if not math.isnan(cpx) and cpx > 0.0:
                last_known_raw[code] = float(cpx)

        close_equity = cash
        cur_weights: dict[str, float] = {}
        for code, sh in positions.items():
            if sh <= 0:
                continue
            cpx = last_known_raw.get(code, 0.0)
            mv = sh * cpx
            close_equity += mv
            cur_weights[code] = mv

        if close_equity > 0:
            cur_weights = {k: v / close_equity for k, v in cur_weights.items()}
        else:
            cur_weights = {}

        peak_nav = max(peak_nav, close_equity)
        cur_dd = (peak_nav - close_equity) / peak_nav if peak_nav > 0 else 0.0

        # 4) Close-of-day signal calculation (strictly using <= idx data)
        decision: CombinedDecision = combiner.step(
            data,
            date_idx=idx,
            current_weights=cur_weights,
            current_drawdown=cur_dd,
            current_equity=close_equity,
        )
        for ev in decision.premium_events:
            premium_events.append((trade_date, ev))

        risk_state_changed = (
            decision.drawdown_halted != prev_drawdown_halted
            or abs(decision.risk_scale - prev_risk_scale) >= 0.05
            or bool(decision.premium_events)
        )
        should_queue = (
            decision.core_decision.rebalanced
            or decision.satellite_decision.rebalanced
            or risk_state_changed
        )
        if should_queue:
            reasons = []
            if decision.core_decision.rebalanced:
                reasons.append(f"core:{decision.core_decision.reason}")
            if decision.satellite_decision.rebalanced:
                reasons.append(f"sat:{decision.satellite_decision.reason}")
            if risk_state_changed:
                reasons.append(f"risk(dd={decision.drawdown_halted},scale={decision.risk_scale:.2f})")
            reason_str = ";".join(reasons)

            if exec_cfg.fill_price_mode == "same_close_approx":
                # E-12 comparison mode: approximate 14:50 pre-close execution at today's raw_close
                _execute_rebalance(
                    idx=idx,
                    trade_date=trade_date,
                    target=dict(decision.target_weights),
                    signal_date=trade_date,
                    reason=reason_str,
                    price_field="close",
                )
                # Refresh close equity & weights post-fill
                close_equity = cash + sum(
                    sh * last_known_raw.get(c, 0.0) for c, sh in positions.items() if sh > 0
                )
                cur_weights = (
                    {
                        c: sh * last_known_raw.get(c, 0.0) / close_equity
                        for c, sh in positions.items()
                        if sh > 0
                    }
                    if close_equity > 0
                    else {}
                )
            else:
                pending_target = dict(decision.target_weights)
                pending_signal_date = trade_date
                pending_reason = reason_str

        nav_records.append((trade_date, close_equity))
        row_w = dict(cur_weights)
        row_w["CASH"] = cash / close_equity if close_equity > 0 else 1.0
        weights_records.append(row_w)

        prev_drawdown_halted = decision.drawdown_halted
        prev_risk_scale = decision.risk_scale

    nav_index = [r[0] for r in nav_records]
    nav_series = pd.Series([r[1] for r in nav_records], index=nav_index, name="nav", dtype=float)
    dd_series = (nav_series.cummax() - nav_series) / nav_series.cummax()
    weights_df = pd.DataFrame(weights_records, index=nav_index).fillna(0.0)

    rf = exec_cfg.risk_free_rate
    full_m = compute_period_metrics(nav_series, trades, label="Full", risk_free_rate=rf)

    is_slice = nav_series.loc[nav_series.index <= cfg.meta.is_end_date]
    is_m = (
        compute_period_metrics(is_slice, trades, label="IS", risk_free_rate=rf)
        if len(is_slice) >= 20
        else None
    )

    oos_slice = nav_series.loc[nav_series.index >= cfg.meta.oos_start_date]
    oos_m = (
        compute_period_metrics(oos_slice, trades, label="OOS", risk_free_rate=rf)
        if len(oos_slice) >= 20
        else None
    )

    # Benchmark (adjusted close buy-and-hold over exact same dates)
    bench_m: PeriodMetrics | None = None
    b_code = cfg.meta.benchmark_code
    if b_code and b_code in data.adj_close.columns:
        b_series = data.adj_close[b_code].reindex(nav_index).dropna()
        if len(b_series) >= 2:
            b_nav = b_series / float(b_series.iloc[0]) * exec_cfg.initial_capital
            bench_m = compute_period_metrics(b_nav, [], label=f"Benchmark({b_code})", risk_free_rate=rf)

    return BacktestResult(
        config=cfg,
        nav_series=nav_series,
        drawdown_series=dd_series,
        weights_history=weights_df,
        trades=trades,
        full_metrics=full_m,
        is_metrics=is_m,
        oos_metrics=oos_m,
        benchmark_metrics=bench_m,
        premium_events=premium_events,
    )
