from __future__ import annotations

from dataclasses import dataclass

from astock_quant.data.symbol import LotRule, resolve_lot_rule
from astock_quant.models import AssetType, OrderSide, Position


@dataclass(frozen=True, slots=True)
class FillOutcome:
    """Immutable result of applying a single BUY or SELL fill to cash and position."""

    gross_amount: float
    total_fee: float
    net_cash_flow: float
    new_cash: float
    new_position: Position | None
    realized_pnl: float = 0.0


def apply_fill(
    current_cash: float,
    pos: Position | None,
    *,
    account: str,
    trade_date: str,
    code: str,
    name: str,
    asset_type: AssetType,
    side: OrderSide,
    shares: int,
    price: float,
    total_fee: float,
    entry_atr: float = 0.0,
    override_t1: bool = False,
    enforce_lot_100: bool = True,
    lot_rule: LotRule | None = None,
) -> FillOutcome:
    """Pure fill kernel shared by LedgerManager and BacktestEngine (R2-1, P0-2).

    Enforces A-share board-specific BUY lot rules (Main/ChiNext/ETF 100+100, STAR 200+1,
    BSE 100+1), cash sufficiency, buy-fee capitalization into avg_cost, and SELL T+1 availability.
    """
    if shares <= 0:
        raise ValueError(f"Trade shares must be positive, got {shares}")
    if price <= 0:
        raise ValueError(f"Trade price must be positive, got {price}")
    if total_fee < 0:
        raise ValueError(f"total_fee must be non-negative, got {total_fee}")

    gross_amount = round(float(shares) * float(price), 2)
    eff_fee = round(float(total_fee), 2)

    if side == OrderSide.BUY:
        if enforce_lot_100:
            rule = lot_rule or resolve_lot_rule(code, asset_type)
            if not rule.is_valid_buy_shares(shares):
                if rule.min_buy_shares == 100 and rule.buy_step == 100:
                    raise ValueError(
                        f"BUY shares for {code} ({rule.board}) must be a positive multiple of 100, got {shares}"
                    )
                raise ValueError(
                    f"BUY shares for {code} ({rule.board}) must be >= {rule.min_buy_shares} "
                    f"with step {rule.buy_step}, got {shares}"
                )
        total_cost = round(gross_amount + eff_fee, 2)
        if float(current_cash) + 1e-9 < total_cost:
            raise ValueError(
                f"Insufficient cash in account {account!r}: need {total_cost:.2f}, available {float(current_cash):.2f}"
            )
        new_cash = max(0.0, round(float(current_cash) - total_cost, 2))
        net_cash_flow = -total_cost
        display_name = name or (pos.name if pos else code)

        if pos is None:
            new_pos = Position(
                account=account,
                code=code,
                name=display_name,
                asset_type=asset_type,
                total_shares=int(shares),
                available_shares=0,  # T+1 locked on purchase date
                avg_cost=total_cost / float(shares),
                entry_date=trade_date,
                entry_atr=float(entry_atr),
                peak_price=float(price),
                last_trade_date=trade_date,
            )
        else:
            new_total = int(pos.total_shares) + int(shares)
            new_avg_cost = (float(pos.total_shares) * float(pos.avg_cost) + total_cost) / float(new_total)
            if entry_atr > 0 and pos.entry_atr > 0:
                new_entry_atr = (
                    float(pos.total_shares) * float(pos.entry_atr) + float(shares) * float(entry_atr)
                ) / float(new_total)
            elif entry_atr > 0:
                new_entry_atr = float(entry_atr)
            else:
                new_entry_atr = float(pos.entry_atr)

            new_pos = Position(
                account=account,
                code=code,
                name=display_name,
                asset_type=asset_type,
                total_shares=new_total,
                available_shares=int(pos.available_shares),  # Today's bought shares remain T+1 locked
                avg_cost=new_avg_cost,
                entry_date=pos.entry_date,
                entry_atr=new_entry_atr,
                peak_price=max(float(pos.peak_price), float(price)),
                trailing_activated=bool(pos.trailing_activated),
                last_trade_date=trade_date,
            )

        return FillOutcome(
            gross_amount=gross_amount,
            total_fee=eff_fee,
            net_cash_flow=net_cash_flow,
            new_cash=new_cash,
            new_position=new_pos,
            realized_pnl=0.0,
        )

    if side == OrderSide.SELL:
        if pos is None or shares > pos.total_shares:
            held = pos.total_shares if pos else 0
            raise ValueError(
                f"Insufficient shares for {code} in {account!r}: requested {shares}, held {held}"
            )
        if not override_t1 and shares > pos.available_shares:
            raise ValueError(
                f"T+1 lock prevents selling {shares} shares of {code} (available: {pos.available_shares})"
            )

        net_proceeds = round(gross_amount - eff_fee, 2)
        new_cash = round(float(current_cash) + net_proceeds, 2)
        net_cash_flow = net_proceeds
        display_name = name or pos.name
        realized_pnl = round(net_proceeds - float(shares) * float(pos.avg_cost), 2)

        remaining_total = int(pos.total_shares) - int(shares)
        if remaining_total <= 0:
            new_pos = None
        else:
            remaining_avail = max(0, min(remaining_total, int(pos.available_shares) - int(shares)))
            new_pos = pos.model_copy(
                update={
                    "name": display_name,
                    "total_shares": remaining_total,
                    "available_shares": remaining_avail,
                    "last_trade_date": max(pos.last_trade_date, trade_date),
                }
            )

        return FillOutcome(
            gross_amount=gross_amount,
            total_fee=eff_fee,
            net_cash_flow=net_cash_flow,
            new_cash=new_cash,
            new_position=new_pos,
            realized_pnl=realized_pnl,
        )

    raise ValueError(f"Unsupported order side: {side!r}")
