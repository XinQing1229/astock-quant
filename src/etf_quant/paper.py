"""独立 ETF 模拟盘账本系统（JSON 原子持久化，不修改 data/quant.db）。

聚焦单一 `aggressive` 策略主线（Core 60% + Satellite 40%，去掉短融 ETF、避险留纯现金）。
支持：
- 除权除息分红/拆股幂等自动入账
- 一键生成下一交易日 100 份整手净额调仓清单（含实时溢价覆盖与 1 亿流动性网关）
- 按实盘/模拟真实成交价或数据库 next_open 记账，自动追踪真实执行滑点 (bps) 与净值/回撤曲线
"""

from __future__ import annotations

from datetime import datetime
import json
import math
import os
from pathlib import Path

from pydantic import BaseModel, Field

from etf_quant.backtest import compute_etf_commission
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle
from etf_quant.signal import LiveSignalPlan, generate_rebalance_plan


class PaperTrade(BaseModel):
    trade_date: str
    signal_date: str
    code: str
    name: str
    side: str  # BUY / SELL
    shares: int
    ref_price: float
    fill_price: float
    gross_amount: float
    commission: float
    slippage_bps: float
    note: str = ""


class PaperNavPoint(BaseModel):
    trade_date: str
    cash: float
    market_value: float
    total_equity: float
    cum_return: float
    drawdown: float


class PaperLedger(BaseModel):
    account_name: str = "paper_etf_aggressive"
    strategy_name: str = "etf_aggressive"
    created_at: str = Field(default_factory=lambda: datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    initial_capital: float = 100000.0
    cash: float = 100000.0
    positions: dict[str, int] = Field(default_factory=dict)
    avg_cost: dict[str, float] = Field(default_factory=dict)
    applied_ca_keys: list[str] = Field(default_factory=list)
    trades: list[PaperTrade] = Field(default_factory=list)
    nav_history: list[PaperNavPoint] = Field(default_factory=list)
    peak_equity: float = 100000.0

    def total_commission(self) -> float:
        return sum(t.commission for t in self.trades)

    def avg_slippage_bps(self) -> float:
        if not self.trades:
            return 0.0
        return sum(t.slippage_bps for t in self.trades) / len(self.trades)


def default_ledger_path() -> Path:
    return Path("data") / "etf_paper_ledger.json"


def save_ledger(ledger: PaperLedger, path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".tmp")
    tmp.write_text(
        json.dumps(ledger.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(tmp, target)
    return target


def load_ledger(path: str | Path) -> PaperLedger:
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(
            f"Paper ledger not found: {target}. Run `etf-quant paper init` first."
        )
    raw = json.loads(target.read_text(encoding="utf-8"))
    return PaperLedger.model_validate(raw)


def init_ledger(
    path: str | Path,
    initial_capital: float = 100000.0,
    account_name: str = "paper_etf_aggressive",
    overwrite: bool = False,
) -> PaperLedger:
    target = Path(path)
    if target.exists() and not overwrite:
        raise FileExistsError(
            f"Ledger already exists at {target}. Pass overwrite=True (--force) to reset."
        )
    ledger = PaperLedger(
        account_name=account_name,
        strategy_name="etf_aggressive",
        initial_capital=float(initial_capital),
        cash=float(initial_capital),
        peak_equity=float(initial_capital),
    )
    save_ledger(ledger, target)
    return ledger


def sync_corporate_actions(
    ledger: PaperLedger,
    data: MarketDataBundle,
    up_to_date: str | None = None,
) -> list[str]:
    """将已持仓 ETF 截至 up_to_date 的除权分红/拆股幂等入账。"""
    end_d = up_to_date or (data.dates[-1] if data.dates else "")
    applied_set = set(ledger.applied_ca_keys)
    events: list[str] = []

    # Determine earliest trade date per symbol so we only apply CAs after purchase
    first_buy_date: dict[str, str] = {}
    for tr in ledger.trades:
        if tr.side == "BUY":
            prev = first_buy_date.get(tr.code)
            if prev is None or tr.trade_date < prev:
                first_buy_date[tr.code] = tr.trade_date

    for code, sh in list(ledger.positions.items()):
        if sh <= 0:
            continue
        buy_d = first_buy_date.get(code)
        ca_map = data.corporate_actions.get(code, {})
        for ex_date in sorted(ca_map.keys()):
            if ex_date > end_d:
                continue
            if buy_d is not None and ex_date <= buy_d:
                continue
            key = f"{code}:{ex_date}"
            if key in applied_set:
                continue
            ca = ca_map[ex_date]
            if ca.cash_dividend_per_share > 0.0:
                div_cash = round(sh * ca.cash_dividend_per_share, 2)
                ledger.cash = round(ledger.cash + div_cash, 2)
                events.append(f"{ex_date} {code} 现金分红 +{div_cash:.2f} 元 ({sh}份)")
            if abs(ca.bonus_shares_ratio) > 1e-12:
                new_sh = int(round(sh * (1.0 + ca.bonus_shares_ratio)))
                if new_sh > 0:
                    old_cost = ledger.avg_cost.get(code, 0.0)
                    ledger.avg_cost[code] = old_cost * sh / new_sh
                    ledger.positions[code] = new_sh
                    events.append(f"{ex_date} {code} 拆股/送股 {sh} -> {new_sh} 份")
            ledger.applied_ca_keys.append(key)
            applied_set.add(key)

    return events


def mark_to_market(
    ledger: PaperLedger,
    data: MarketDataBundle,
    as_of_date: str | None = None,
) -> PaperNavPoint:
    """按 as_of_date 最新收盘价更新模拟盘净值与回撤记录。"""
    tdate = as_of_date or data.dates[-1]
    if tdate not in data.dates:
        # Use latest trading date <= tdate
        prior = [d for d in data.dates if d <= tdate]
        if not prior:
            raise ValueError(f"No market data available on or before {tdate}")
        tdate = prior[-1]
    idx = data.dates.index(tdate)

    mv = 0.0
    for code, sh in ledger.positions.items():
        if sh <= 0 or code not in data.raw_close.columns:
            continue
        ser = data.raw_close[code].iloc[: idx + 1].dropna()
        if len(ser) > 0:
            mv += sh * float(ser.iloc[-1])

    equity = round(ledger.cash + mv, 2)
    ledger.peak_equity = max(ledger.peak_equity, equity)
    dd = (ledger.peak_equity - equity) / ledger.peak_equity if ledger.peak_equity > 0 else 0.0
    cum_ret = (equity / ledger.initial_capital - 1.0) if ledger.initial_capital > 0 else 0.0

    pt = PaperNavPoint(
        trade_date=tdate,
        cash=round(ledger.cash, 2),
        market_value=round(mv, 2),
        total_equity=equity,
        cum_return=cum_ret,
        drawdown=dd,
    )
    # Upsert by trade_date
    replaced = False
    for i, existing in enumerate(ledger.nav_history):
        if existing.trade_date == tdate:
            ledger.nav_history[i] = pt
            replaced = True
            break
    if not replaced:
        ledger.nav_history.append(pt)
        ledger.nav_history.sort(key=lambda x: x.trade_date)
    return pt


def plan_paper_rebalance(
    ledger: PaperLedger,
    cfg: EtfStrategyConfig,
    data: MarketDataBundle,
    signal_date: str | None = None,
    premium_overrides: dict[str, float] | None = None,
) -> LiveSignalPlan:
    """为模拟盘生成下一交易日 100 份整数手净额调仓清单（支持实时溢价率覆盖）。"""
    tdate = signal_date or data.dates[-1]

    # Optionally overlay user-provided live IOPV premium rates without mutating caller's bundle
    eff_data = data
    if premium_overrides:
        prem_copy = data.premium_rates.copy()
        for code, val in premium_overrides.items():
            if code in prem_copy.columns and tdate in prem_copy.index:
                prem_copy.at[tdate, code] = float(val)
        eff_data = MarketDataBundle(
            adj_close=data.adj_close,
            adj_high=data.adj_high,
            adj_low=data.adj_low,
            raw_open=data.raw_open,
            raw_close=data.raw_close,
            amount=data.amount,
            is_suspended=data.is_suspended,
            corporate_actions=data.corporate_actions,
            premium_rates=prem_copy,
        )

    pt = mark_to_market(ledger, eff_data, as_of_date=tdate)
    return generate_rebalance_plan(
        cfg,
        eff_data,
        current_positions=ledger.positions,
        cash=ledger.cash,
        current_drawdown=pt.drawdown,
        signal_date=tdate,
    )


def apply_plan_fills(
    ledger: PaperLedger,
    cfg: EtfStrategyConfig,
    plan: LiveSignalPlan,
    data: MarketDataBundle,
    fill_date: str | None = None,
    fill_prices: dict[str, float] | None = None,
) -> list[PaperTrade]:
    """将调仓清单按真实成交价（或数据库次日 raw_open ± 滑点）记账入模拟盘。"""
    exec_cfg = cfg.execution
    custom_px = fill_prices or {}

    if fill_date is None:
        # Default to next trading day after signal_date if present in DB, else signal_date
        if plan.signal_date in data.dates:
            s_idx = data.dates.index(plan.signal_date)
            fill_date = data.dates[s_idx + 1] if s_idx + 1 < len(data.dates) else plan.signal_date
        else:
            fill_date = plan.signal_date

    fill_idx = data.dates.index(fill_date) if fill_date in data.dates else None
    executed: list[PaperTrade] = []

    # Execute SELLs first, then BUYs (matching plan order)
    for item in plan.orders:
        if item.side not in ("SELL", "BUY") or item.delta_shares == 0:
            continue
        code = item.code
        shares = abs(item.delta_shares)

        if code in custom_px and float(custom_px[code]) > 0.0:
            fpx = float(custom_px[code])
        elif fill_idx is not None and code in data.raw_open.columns:
            raw_op = data.raw_open[code].iat[fill_idx]
            base_px = float(raw_op) if (raw_op is not None and math.isfinite(float(raw_op)) and float(raw_op) > 0) else item.ref_price
            fpx = base_px * (1.0 + exec_cfg.slippage_rate if item.side == "BUY" else 1.0 - exec_cfg.slippage_rate)
        else:
            fpx = item.ref_price * (1.0 + exec_cfg.slippage_rate if item.side == "BUY" else 1.0 - exec_cfg.slippage_rate)

        gross = round(shares * fpx, 2)
        comm = compute_etf_commission(gross, exec_cfg)

        # Signed slippage in bps relative to reference price (positive = unfavorable execution cost)
        if item.ref_price > 0:
            raw_diff = (fpx - item.ref_price) / item.ref_price
            slip_bps = (raw_diff if item.side == "BUY" else -raw_diff) * 10000.0
        else:
            slip_bps = 0.0

        if item.side == "SELL":
            held = ledger.positions.get(code, 0)
            sell_sh = min(held, shares)
            if sell_sh <= 0:
                continue
            gross = round(sell_sh * fpx, 2)
            comm = compute_etf_commission(gross, exec_cfg)
            ledger.cash = round(ledger.cash + gross - comm, 2)
            rem = held - sell_sh
            if rem > 0:
                ledger.positions[code] = rem
            else:
                ledger.positions.pop(code, None)
                ledger.avg_cost.pop(code, None)
            shares = sell_sh
        else:
            # Ensure sufficient cash; trim down by lot_size if fill price gapped higher
            lot = cfg.portfolio.lot_size
            buy_sh = shares
            while buy_sh >= lot:
                gross = round(buy_sh * fpx, 2)
                comm = compute_etf_commission(gross, exec_cfg)
                if gross + comm <= ledger.cash + 1e-6:
                    break
                buy_sh -= lot
            if buy_sh < lot:
                continue
            gross = round(buy_sh * fpx, 2)
            comm = compute_etf_commission(gross, exec_cfg)
            old_sh = ledger.positions.get(code, 0)
            old_cost = ledger.avg_cost.get(code, 0.0)
            new_sh = old_sh + buy_sh
            ledger.avg_cost[code] = (old_sh * old_cost + gross + comm) / new_sh
            ledger.positions[code] = new_sh
            ledger.cash = round(ledger.cash - gross - comm, 2)
            shares = buy_sh

        tr = PaperTrade(
            trade_date=fill_date,
            signal_date=plan.signal_date,
            code=code,
            name=item.name,
            side=item.side,
            shares=shares,
            ref_price=round(item.ref_price, 4),
            fill_price=round(fpx, 4),
            gross_amount=gross,
            commission=comm,
            slippage_bps=round(slip_bps, 2),
            note=item.note,
        )
        ledger.trades.append(tr)
        executed.append(tr)

    mark_to_market(ledger, data, as_of_date=fill_date)
    return executed
