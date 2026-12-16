"""实盘 / 模拟盘盘后调仓清单生成器（基于最新收盘行情与实时 IOPV 溢价）。"""

from __future__ import annotations

from dataclasses import dataclass, field
import math

from etf_quant.backtest import compute_etf_commission
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle
from etf_quant.engines import CombinedDecision, create_etf_combiner


@dataclass(frozen=True)
class OrderPlanItem:
    code: str
    name: str
    side: str  # BUY / SELL / HOLD
    current_shares: int
    target_shares: int
    delta_shares: int
    ref_price: float
    est_amount: float
    est_commission: float
    current_weight: float
    target_weight: float
    premium_rate: float | None
    note: str


def compute_idle_cash_repo_amount(
    projected_cash: float,
    total_equity: float,
    cash_buffer_ratio: float = 0.005,
    unit: float = 1000.0,
) -> float:
    """Compute 1-day treasury reverse-repo investable cash in 1,000 RMB multiples after buffer."""
    if not (math.isfinite(projected_cash) and math.isfinite(total_equity)):
        return 0.0
    reserve = max(0.0, float(total_equity) * max(0.0, float(cash_buffer_ratio)))
    excess = max(0.0, float(projected_cash) - reserve)
    if excess < unit or unit <= 0.0:
        return 0.0
    return float(math.floor(excess / unit) * unit)


@dataclass
class LiveSignalPlan:
    signal_date: str
    total_equity: float
    cash: float
    core_alloc: float
    satellite_alloc: float
    risk_scale: float
    drawdown_halted: bool
    core_weights: dict[str, float]
    satellite_weights: dict[str, float]
    target_weights: dict[str, float]
    orders: list[OrderPlanItem]
    premium_events: list[str] = field(default_factory=list)
    satellite_top_scores: list[tuple[str, str, float]] = field(default_factory=list)
    projected_idle_cash: float = 0.0
    repo_investable_cash: float = 0.0


def generate_rebalance_plan(
    cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    current_positions: dict[str, int] | None = None,
    cash: float | None = None,
    current_drawdown: float = 0.0,
    signal_date: str | None = None,
) -> LiveSignalPlan:
    """基于最新收盘数据生成下一交易日（next_open）精确到 100 份的净额调仓清单。"""
    if signal_date is not None:
        if signal_date not in data.dates:
            raise ValueError(f"signal_date {signal_date} not found in market data")
        date_idx = data.dates.index(signal_date)
    else:
        date_idx = len(data.dates) - 1
        signal_date = data.dates[date_idx]

    pos = {k: int(v) for k, v in (current_positions or {}).items() if int(v) > 0}
    cur_cash = float(cfg.execution.initial_capital if cash is None else cash)

    # Estimate current equity at latest raw_close
    ref_prices: dict[str, float] = {}
    equity = cur_cash
    for code in data.codes:
        s = data.raw_close[code].iloc[: date_idx + 1].dropna()
        if len(s) > 0:
            ref_prices[code] = float(s.iloc[-1])

    cur_weights: dict[str, float] = {}
    for code, sh in pos.items():
        px = ref_prices.get(code, 0.0)
        mv = sh * px
        equity += mv
        cur_weights[code] = mv

    if equity > 0:
        cur_weights = {k: v / equity for k, v in cur_weights.items()}
    else:
        cur_weights = {}

    combiner = create_etf_combiner(cfg)
    combiner.reset()
    # Warm up shadow engine returns & state so inv_vol allocation matches backtest exactly
    warmup_bars = max(cfg.portfolio.dynamic_vol_window + 10, 65)
    warm_start = max(0, date_idx - warmup_bars)
    for w_idx in range(warm_start, date_idx):
        combiner.step(data, date_idx=w_idx, current_weights={}, current_drawdown=0.0, force=False)

    decision: CombinedDecision = combiner.step(
        data,
        date_idx=date_idx,
        current_weights=cur_weights,
        current_drawdown=current_drawdown,
        force=True,
        live_mode=True,
        current_equity=equity,
    )

    lot = cfg.portfolio.lot_size
    min_amt = cfg.portfolio.min_trade_amount
    buf = cfg.portfolio.cash_buffer_ratio
    all_codes = sorted(set(pos.keys()) | set(decision.target_weights.keys()))

    orders: list[OrderPlanItem] = []
    for code in all_codes:
        cur_sh = pos.get(code, 0)
        cur_w = cur_weights.get(code, 0.0)
        tgt_w = decision.target_weights.get(code, 0.0)
        px = ref_prices.get(code, 0.0)
        prem = data.latest_premium_rate(signal_date, code)
        if px <= 0.0 or not math.isfinite(px):
            continue

        cur_val = cur_sh * px
        # Account for cash buffer when sizing buys
        tgt_val = equity * tgt_w * (1.0 - buf)
        delta_val = tgt_val - cur_val

        side = "HOLD"
        delta_sh = 0
        note = "在死区或碎单门槛内，维持不动"

        if tgt_w <= 1e-8 and cur_sh > 0:
            side = "SELL"
            delta_sh = -cur_sh
            note = "清仓退出"
        elif delta_val < -min_amt and cur_sh > 0:
            sell_sh = min(cur_sh, int((-delta_val) // (px * lot)) * lot)
            if sell_sh > 0 and sell_sh * px >= min_amt:
                side = "SELL"
                delta_sh = -sell_sh
                note = "减仓再平衡"
        elif delta_val > min_amt:
            buy_sh = int(delta_val // (px * lot)) * lot
            if buy_sh >= lot and buy_sh * px >= min_amt:
                side = "BUY"
                delta_sh = buy_sh
                note = "新开仓" if cur_sh == 0 else "加仓再平衡"

        est_amt = abs(delta_sh) * px
        est_comm = compute_etf_commission(est_amt, cfg.execution) if delta_sh != 0 else 0.0
        orders.append(
            OrderPlanItem(
                code=code,
                name=cfg.instrument_name(code),
                side=side,
                current_shares=cur_sh,
                target_shares=cur_sh + delta_sh,
                delta_shares=delta_sh,
                ref_price=px,
                est_amount=est_amt,
                est_commission=est_comm,
                current_weight=cur_w,
                target_weight=tgt_w,
                premium_rate=prem,
                note=note,
            )
        )

    # Sort: SELL first, then BUY, then HOLD
    side_order = {"SELL": 0, "BUY": 1, "HOLD": 2}
    orders.sort(key=lambda o: (side_order[o.side], -o.est_amount, o.code))

    sat_scores_raw = decision.satellite_decision.diagnostics.get("scores", {})
    top_scores: list[tuple[str, str, float]] = []
    if isinstance(sat_scores_raw, dict):
        for code, sc in sorted(sat_scores_raw.items(), key=lambda kv: float(kv[1]), reverse=True):
            top_scores.append((code, cfg.instrument_name(code), float(sc)))

    projected_cash = cur_cash
    for o in orders:
        if o.side == "SELL":
            projected_cash += max(0.0, o.est_amount - o.est_commission)
        elif o.side == "BUY":
            projected_cash -= o.est_amount + o.est_commission
    projected_cash = max(0.0, round(projected_cash, 2))
    repo_cash = compute_idle_cash_repo_amount(
        projected_cash=projected_cash,
        total_equity=equity,
        cash_buffer_ratio=buf,
    )

    return LiveSignalPlan(
        signal_date=signal_date,
        total_equity=equity,
        cash=cur_cash,
        core_alloc=decision.core_alloc,
        satellite_alloc=decision.satellite_alloc,
        risk_scale=decision.risk_scale,
        drawdown_halted=decision.drawdown_halted,
        core_weights=dict(decision.core_decision.weights),
        satellite_weights=dict(decision.satellite_decision.weights),
        target_weights=dict(decision.target_weights),
        orders=orders,
        premium_events=list(decision.premium_events),
        satellite_top_scores=top_scores,
        projected_idle_cash=projected_cash,
        repo_investable_cash=repo_cash,
    )
