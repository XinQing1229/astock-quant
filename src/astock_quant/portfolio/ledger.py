from __future__ import annotations

import math

from astock_quant.config import AppConfig, FeeConfig
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CashFlowRecord,
    ConfirmOrderEntry,
    ConfirmTradesResponse,
    DailyPnlBreakdown,
    OrderSide,
    Position,
    PositionDailyPnl,
    TradeRecord,
)
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.portfolio.fill_kernel import apply_fill
from astock_quant.storage.db import QuantDB


def _normalize_price_map(latest_prices: dict[str, float] | None) -> dict[str, float]:
    """Normalize ticker keys in a price map while preserving already-normalized entries."""
    if not latest_prices:
        return {}
    normalized: dict[str, float] = {}
    for raw_code, price in latest_prices.items():
        if price is None:
            continue
        val = float(price)
        if val <= 0:
            continue
        try:
            key = normalize_code(raw_code)
        except ValueError:
            key = raw_code.strip().upper()
        normalized[key] = val
    return normalized


class LedgerManager:
    """Paper-account portfolio ledger with T+1 tracking, fees, and corporate actions."""

    def __init__(self, db: QuantDB, config: AppConfig) -> None:
        self.db = db
        self.config = config

    def init_default_accounts(self) -> None:
        """Ensure default paper (200k) and configured paper accounts exist with isolated fee configs."""
        account_names = list(dict.fromkeys(["paper", *(k for k in self.config.accounts.keys() if k.lower() != "live")]))
        for acct_name in account_names:
            acct_cfg = self.config.get_account_config(acct_name)
            self.db.ensure_account(
                account=acct_name,
                label=acct_cfg.label,
                initial_capital=acct_cfg.initial_capital,
                fees=acct_cfg.fees,
            )

    def _require_account(self, account: str) -> dict:
        clean = str(account or "").strip().lower()
        if clean == "live":
            raise ValueError("实盘账户已移除，仅支持模拟盘账户")
        acct = self.db.get_account(clean)
        if acct is None and (clean == "paper" or clean in self.config.accounts):
            acct_cfg = self.config.get_account_config(clean)
            self.db.ensure_account(
                account=clean,
                label=acct_cfg.label,
                initial_capital=acct_cfg.initial_capital,
                fees=acct_cfg.fees,
            )
            acct = self.db.get_account(clean)
        if acct is None:
            raise ValueError(f"Unknown account: {account!r}")
        return acct

    def get_account_fees(self, account: str) -> FeeConfig:
        acct = self._require_account(account)
        return acct["fees"]

    def update_account_fees(self, account: str, fees: FeeConfig) -> None:
        self._require_account(account)
        self.db.update_account_fees(account, fees)

    def refresh_t_plus_1(self, account: str, current_trade_date: str) -> None:
        """Unlock available_shares = total_shares for positions whose last_trade_date < current_trade_date."""
        self._require_account(account)
        if not current_trade_date:
            return
        with self.db.transaction():
            for pos in self.db.list_positions(account):
                if pos.available_shares >= pos.total_shares:
                    continue
                ref_date = pos.last_trade_date or pos.entry_date
                if ref_date < current_trade_date:
                    pos.available_shares = pos.total_shares
                    self.db.upsert_position(pos)

    def update_position_peaks(
        self,
        account: str,
        latest_prices: dict[str, float],
        trailing_activate_pct: float | None = None,
    ) -> None:
        """Update peak_price = max(peak_price, latest_price) and persist trailing_activated in DB."""
        self._require_account(account)
        price_map = _normalize_price_map(latest_prices)
        eff_activate = (
            float(trailing_activate_pct)
            if trailing_activate_pct is not None
            else float(self.config.active_risk_profile.trailing_activate_pct)
        )
        with self.db.transaction():
            for pos in self.db.list_positions(account):
                price = price_map.get(pos.code)
                new_peak = max(pos.peak_price, price) if price is not None else pos.peak_price
                peak_gain = (
                    (new_peak - pos.avg_cost) / pos.avg_cost
                    if pos.avg_cost > 0
                    else 0.0
                )
                new_activated = pos.trailing_activated or (peak_gain >= eff_activate)
                if new_peak > pos.peak_price or new_activated != pos.trailing_activated:
                    pos.peak_price = new_peak
                    pos.trailing_activated = new_activated
                    self.db.upsert_position(pos)

    def record_cash_flow(
        self,
        account: str,
        flow_date: str,
        amount: float,
        latest_prices: dict[str, float] | None = None,
        note: str = "",
    ) -> CashFlowRecord:
        """Record a cash deposit (>0) or withdrawal (<0) using share-based unit_nav accounting."""
        self._require_account(account)
        if not math.isfinite(amount) or abs(amount) <= 1e-6:
            raise ValueError(f"Cash flow amount must be finite and non-zero, got {amount}")
        amt = round(float(amount), 2)
        if abs(amt) <= 1e-6:
            raise ValueError(f"Cash flow amount too small after rounding: {amount}")

        with self.db.transaction():
            summary = self.get_account_summary(account, latest_prices)
            if amt < 0 and summary.cash + amt < -1e-9:
                raise ValueError(
                    f"可用现金不足以完成出金: need {abs(amt):.2f}, available {summary.cash:.2f}"
                )

            if summary.total_shares <= 0.0 or summary.unit_nav <= 0.0:
                nav = 1.0
            else:
                nav = summary.unit_nav

            shares_delta = amt / nav
            new_cash = max(0.0, round(summary.cash + amt, 2))
            new_total_shares = summary.total_shares + shares_delta
            if new_total_shares < 1e-6:
                new_total_shares = 0.0

            self.db.update_account_cash_and_shares(account, new_cash, new_total_shares)
            record = CashFlowRecord(
                account=account,
                flow_date=flow_date,
                amount=amt,
                shares_delta=shares_delta,
                unit_nav=nav,
                note=note,
            )
            record.id = self.db.insert_cash_flow(record)
            return record

    def get_account_summary(
        self,
        account: str,
        latest_prices: dict[str, float] | None = None,
    ) -> AccountSummary:
        """Mark open positions to latest_prices (falling back to avg_cost) and compute account equity."""
        acct = self._require_account(account)
        price_map = _normalize_price_map(latest_prices)
        positions = self.db.list_positions(account)

        total_mv = 0.0
        for pos in positions:
            mark_price = price_map.get(pos.code, pos.avg_cost)
            mv = round(pos.total_shares * mark_price, 2)
            cost_basis = pos.total_shares * pos.avg_cost
            unrealized_pnl = round(mv - cost_basis, 2)
            unrealized_pnl_pct = (
                (mark_price - pos.avg_cost) / pos.avg_cost if pos.avg_cost > 0 else 0.0
            )
            pos.last_price = mark_price
            pos.market_value = mv
            pos.unrealized_pnl = unrealized_pnl
            pos.unrealized_pnl_pct = unrealized_pnl_pct
            total_mv += mv

        market_value = round(total_mv, 2)
        cash = round(float(acct["cash"]), 2)
        total_equity = round(cash + market_value, 2)
        initial_capital = float(acct["initial_capital"])
        net_cash_flow = self.db.sum_cash_flows(account)
        raw_total_shares = float(acct.get("total_shares", 0.0))
        if raw_total_shares <= 0.0 and not self.db.list_cash_flows(account, limit=1):
            total_shares = initial_capital if initial_capital > 0 else 0.0
        else:
            total_shares = max(0.0, raw_total_shares)

        unit_nav = (total_equity / total_shares) if total_shares > 0 else 1.0
        invested = initial_capital + net_cash_flow
        total_pnl = round(total_equity - invested, 2)
        if total_shares > 0:
            total_pnl_pct = unit_nav - 1.0
        elif invested > 0:
            total_pnl_pct = total_pnl / invested
        else:
            total_pnl_pct = 0.0
        position_ratio = (market_value / total_equity) if total_equity > 0 else 0.0

        return AccountSummary(
            account=acct["account"],
            label=acct["label"],
            initial_capital=initial_capital,
            cash=cash,
            market_value=market_value,
            total_equity=total_equity,
            total_pnl=total_pnl,
            total_pnl_pct=total_pnl_pct,
            position_ratio=position_ratio,
            total_shares=total_shares,
            unit_nav=unit_nav,
            net_cash_flow=net_cash_flow,
            account_type=acct.get("account_type", "paper"),
            strategy_key=acct.get("strategy_key"),
            release_id=acct.get("release_id"),
            profile_name=acct.get("profile_name"),
            auto_fill_mode=acct.get("auto_fill_mode", "manual"),
            status=acct.get("status", "active"),
            positions=positions,
        )

    def record_trade(
        self,
        account: str,
        trade_date: str,
        code: str,
        name: str,
        asset_type: AssetType,
        side: OrderSide,
        shares: int,
        price: float,
        entry_atr: float = 0.0,
        custom_fee: float | None = None,
        note: str = "",
        override_t1: bool = False,
        idempotency_key: str | None = None,
        release_id: int | None = None,
    ) -> TradeRecord:
        """Record a BUY or SELL fill, enforce T+1 & cash constraints, and persist trade + position."""
        acct = self._require_account(account)
        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))
        eff_idemp = (idempotency_key or "").strip() or None

        if shares <= 0:
            raise ValueError(f"Trade shares must be positive, got {shares}")
        if price <= 0:
            raise ValueError(f"Trade price must be positive, got {price}")

        with self.db.transaction():
            if eff_idemp is not None:
                existing = self.db.get_trade_by_idempotency_key(account, eff_idemp)
                if existing is not None:
                    return existing

            # Unlock previous trading days' positions before checking availability.
            self.refresh_t_plus_1(account, trade_date)
            acct = self._require_account(account)

            gross_amount = round(shares * price, 2)
            if custom_fee is not None:
                if custom_fee < 0:
                    raise ValueError(f"custom_fee must be non-negative, got {custom_fee}")
                total_fee = round(float(custom_fee), 2)
                commission = total_fee
                stamp_duty = 0.0
                transfer_fee = 0.0
            else:
                fees = calculate_fees(asset_type, side, gross_amount, acct["fees"])
                commission = fees.commission
                stamp_duty = fees.stamp_duty
                transfer_fee = fees.transfer_fee
                total_fee = fees.total_fee

            pos = self.db.get_position(account, norm_code)
            current_cash = float(acct["cash"])

            outcome = apply_fill(
                current_cash,
                pos,
                account=account,
                trade_date=trade_date,
                code=norm_code,
                name=name,
                asset_type=asset_type,
                side=side,
                shares=shares,
                price=price,
                total_fee=total_fee,
                entry_atr=entry_atr,
                override_t1=override_t1,
                enforce_lot_100=True,
            )
            net_cash_flow = outcome.net_cash_flow
            display_name = outcome.new_position.name if outcome.new_position is not None else (name or (pos.name if pos else norm_code))
            if outcome.new_position is None:
                self.db.delete_position(account, norm_code)
            else:
                self.db.upsert_position(outcome.new_position)
            self.db.update_account_cash(account, outcome.new_cash)

            record = TradeRecord(
                account=account,
                trade_date=trade_date,
                code=norm_code,
                name=display_name,
                asset_type=asset_type,
                side=side,
                shares=shares,
                price=float(price),
                gross_amount=gross_amount,
                commission=commission,
                stamp_duty=stamp_duty,
                transfer_fee=transfer_fee,
                total_fee=total_fee,
                net_cash_flow=net_cash_flow,
                note=note,
                idempotency_key=eff_idemp,
                release_id=release_id,
            )
            record.id = self.db.insert_trade(record)
            return record

    def confirm_trades_batch(
        self,
        account: str,
        trade_date: str,
        entries: list[ConfirmOrderEntry],
        *,
        release_id: int | None = None,
        planned_shares_map: dict[tuple[str, OrderSide], int] | None = None,
        protected_codes: set[str] | None = None,
        override_t1: bool = False,
    ) -> ConfirmTradesResponse:
        """Atomically confirm a batch of SELL-then-BUY fills with lot/overfill/idempotency validation."""
        self._require_account(account)
        prot_set = {normalize_code(c) for c in (protected_codes or set()) if c}
        trades_out: list[TradeRecord] = []
        confirmed_count = 0
        replays = 0

        with self.db.transaction():
            self.refresh_t_plus_1(account, trade_date)
            ordered = sorted(
                entries,
                key=lambda e: (0 if e.side == OrderSide.SELL else 1, e.code),
            )
            for entry in ordered:
                is_idx = entry.asset_type == AssetType.INDEX
                norm_code = normalize_code(entry.code, is_index=is_idx)
                eff_idemp = (entry.idempotency_key or "").strip() or None
                if eff_idemp is not None and self.db.get_trade_by_idempotency_key(account, eff_idemp) is not None:
                    continue
                if entry.side == OrderSide.BUY and norm_code in prot_set:
                    raise ValueError(f"脱池保护态持仓禁止买入或加仓: {norm_code}")
                if entry.shares <= 0 or entry.price <= 0:
                    raise ValueError(f"无效成交参数 ({norm_code}): shares={entry.shares}, price={entry.price}")
                if entry.side == OrderSide.BUY and (entry.shares % 100 != 0):
                    raise ValueError(f"买入股数必须为100股整数倍 ({norm_code}): {entry.shares}")
                if entry.side == OrderSide.SELL and (entry.shares % 100 != 0):
                    pos = self.db.get_position(account, norm_code)
                    if pos is None or entry.shares != pos.total_shares or (not override_t1 and entry.shares > pos.available_shares):
                        raise ValueError(f"卖出股数必须为100股整数倍（零股仅允许一次性清仓）({norm_code}): {entry.shares}")
                if planned_shares_map is not None:
                    limit_sh = planned_shares_map.get((norm_code, entry.side))
                    if limit_sh is not None and entry.shares > int(limit_sh):
                        raise ValueError(
                            f"成交股数超出计划可确认上限 ({norm_code} {entry.side.value}): {entry.shares} > {limit_sh}"
                        )

            for entry in ordered:
                is_idx = entry.asset_type == AssetType.INDEX
                norm_code = normalize_code(entry.code, is_index=is_idx)
                eff_atype = entry.asset_type or detect_asset_type(norm_code)
                eff_idemp = (entry.idempotency_key or "").strip() or None
                if eff_idemp is not None:
                    existing = self.db.get_trade_by_idempotency_key(account, eff_idemp)
                    if existing is not None:
                        replays += 1
                        trades_out.append(existing)
                        continue
                tr = self.record_trade(
                    account=account,
                    trade_date=trade_date,
                    code=norm_code,
                    name=entry.name or norm_code,
                    asset_type=eff_atype,
                    side=entry.side,
                    shares=int(entry.shares),
                    price=float(entry.price),
                    entry_atr=float(entry.entry_atr),
                    custom_fee=entry.custom_fee,
                    note=entry.note,
                    override_t1=override_t1,
                    idempotency_key=eff_idemp,
                    release_id=release_id,
                )
                confirmed_count += 1
                trades_out.append(tr)

        return ConfirmTradesResponse(
            account=account,
            trade_date=trade_date,
            release_id=release_id,
            trades=trades_out,
            idempotent_reused_count=replays,
        )

    def import_position(
        self,
        account: str,
        code: str,
        name: str,
        asset_type: AssetType,
        shares: int,
        avg_cost: float,
        entry_date: str,
        set_cash: float | None = None,
        entry_atr: float = 0.0,
        peak_price: float | None = None,
        available_shares: int | None = None,
    ) -> Position:
        """Import an existing broker/THS holding into an account and optionally sync cash."""
        self._require_account(account)
        norm_code = normalize_code(code, is_index=(asset_type == AssetType.INDEX))

        if shares <= 0:
            raise ValueError(f"Imported shares must be positive, got {shares}")
        if avg_cost <= 0:
            raise ValueError(f"Imported avg_cost must be positive, got {avg_cost}")

        avail = shares if available_shares is None else int(available_shares)
        if avail < 0 or avail > shares:
            raise ValueError(
                f"available_shares must be in [0, {shares}], got {avail}"
            )
        peak = float(peak_price) if (peak_price is not None and peak_price > 0) else float(avg_cost)

        pos = Position(
            account=account,
            code=norm_code,
            name=name or norm_code,
            asset_type=asset_type,
            total_shares=int(shares),
            available_shares=avail,
            avg_cost=float(avg_cost),
            entry_date=entry_date,
            entry_atr=float(entry_atr),
            peak_price=peak,
            last_trade_date=entry_date,
        )
        with self.db.transaction():
            self.db.upsert_position(pos)

            if set_cash is not None:
                if set_cash < 0:
                    raise ValueError(f"set_cash must be non-negative, got {set_cash}")
                self.db.update_account_cash(account, float(set_cash))

        return pos

    def apply_corporate_action(
        self,
        account: str,
        code: str,
        cash_dividend_per_share: float = 0.0,
        bonus_shares_ratio: float = 0.0,
        trade_date: str = "",
    ) -> Position | None:
        """Adjust holding cost, share counts, peak price, and cash for ex-dividend / bonus shares."""
        acct = self._require_account(account)
        norm_code = normalize_code(code)

        if cash_dividend_per_share < 0:
            raise ValueError(
                f"cash_dividend_per_share must be non-negative, got {cash_dividend_per_share}"
            )
        if bonus_shares_ratio < 0:
            raise ValueError(
                f"bonus_shares_ratio must be non-negative, got {bonus_shares_ratio}"
            )

        with self.db.transaction():
            if trade_date:
                self.refresh_t_plus_1(account, trade_date)
                acct = self._require_account(account)

            pos = self.db.get_position(account, norm_code)
            if pos is None:
                return None

            dividend_cash = round(pos.total_shares * float(cash_dividend_per_share), 2)
            if dividend_cash > 0:
                new_cash = round(float(acct["cash"]) + dividend_cash, 2)
                self.db.update_account_cash(account, new_cash)

            factor = 1.0 + float(bonus_shares_ratio)
            new_total = int(round(pos.total_shares * factor))
            new_avail = min(new_total, int(round(pos.available_shares * factor)))
            new_avg_cost = max(0.001, (pos.avg_cost - float(cash_dividend_per_share)) / factor)
            base_peak = pos.peak_price if pos.peak_price > 0 else pos.avg_cost
            new_peak = max(0.001, (base_peak - float(cash_dividend_per_share)) / factor)
            new_atr = (pos.entry_atr / factor) if pos.entry_atr > 0 else 0.0

            updated = pos.model_copy(
                update={
                    "total_shares": new_total,
                    "available_shares": new_avail,
                    "avg_cost": new_avg_cost,
                    "peak_price": new_peak,
                    "entry_atr": new_atr,
                }
            )
            self.db.upsert_position(updated)
            return updated

    def adjust_cash(
        self,
        account: str,
        new_cash: float,
        new_initial_capital: float | None = None,
    ) -> None:
        self._require_account(account)
        if new_cash < 0:
            raise ValueError(f"new_cash must be non-negative, got {new_cash}")
        if new_initial_capital is not None and new_initial_capital <= 0:
            raise ValueError(
                f"new_initial_capital must be positive, got {new_initial_capital}"
            )
        self.db.update_account_cash(account, float(new_cash), new_initial_capital)

    def reset_account(
        self,
        account: str,
        initial_capital: float | None = None,
    ) -> None:
        self._require_account(account)
        cap = (
            float(initial_capital)
            if initial_capital is not None
            else self.config.get_account_config(account).initial_capital
        )
        if cap <= 0:
            raise ValueError(f"initial_capital must be positive, got {cap}")
        self.db.reset_account(account, initial_capital=cap)

    def record_nav_snapshot(
        self,
        account: str,
        trade_date: str,
        latest_prices: dict[str, float],
    ) -> None:
        """Compute current account equity and persist a daily NAV snapshot."""
        summary = self.get_account_summary(account, latest_prices)
        nav_df = self.db.list_nav(account)
        prev_df = nav_df[nav_df["trade_date"] < trade_date] if not nav_df.empty else nav_df

        if not prev_df.empty and "unit_nav" in prev_df.columns:
            raw_prev = prev_df.iloc[-1]["unit_nav"]
            prev_val = float(raw_prev) if raw_prev is not None else 1.0
            prev_unit_nav = prev_val if math.isfinite(prev_val) and prev_val > 0 else 1.0
        elif not prev_df.empty:
            prev_equity = float(prev_df.iloc[-1]["total_equity"])
            prev_unit_nav = (
                prev_equity / summary.total_shares
                if summary.total_shares > 0
                else 1.0
            )
        else:
            prev_unit_nav = 1.0

        daily_return = (
            (summary.unit_nav - prev_unit_nav) / prev_unit_nav
            if prev_unit_nav > 0
            else 0.0
        )

        self.db.upsert_nav(
            account=account,
            trade_date=trade_date,
            cash=summary.cash,
            market_value=summary.market_value,
            total_equity=summary.total_equity,
            daily_return=daily_return,
            shares=summary.total_shares,
            unit_nav=summary.unit_nav,
        )

    def compute_daily_pnl_breakdown(
        self,
        account: str,
        trade_date: str,
        latest_prices: dict[str, float],
        prev_prices: dict[str, float] | None = None,
        *,
        benchmark_return: float = 0.0,
        benchmark_code: str = "",
        style_excess_return: float | None = None,
        prev_report_positions: dict[str, tuple[int, float]] | None = None,
    ) -> DailyPnlBreakdown:
        """Decompose daily account equity change into per-position PnL & benchmark excess."""
        summary = self.get_account_summary(account, latest_prices)
        curr_price_map = _normalize_price_map(latest_prices)
        prev_price_map = _normalize_price_map(prev_prices)
        trades_today = self.db.list_trades_on_date(account, trade_date)
        cash_flows_today = self.db.list_cash_flows_on_date(account, trade_date)
        cash_flow_total = round(sum(cf.amount for cf in cash_flows_today), 2)

        nav_df = self.db.list_nav(account)
        prev_nav_df = nav_df[nav_df["trade_date"].astype(str) < str(trade_date)] if not nav_df.empty else nav_df
        prev_nav_date = str(prev_nav_df.iloc[-1]["trade_date"]) if not prev_nav_df.empty else ""

        pos_by_code: dict[str, Position] = {p.code: p for p in summary.positions}
        trades_by_code: dict[str, list[TradeRecord]] = {}
        for tr in trades_today:
            trades_by_code.setdefault(tr.code, []).append(tr)

        all_codes = sorted(set(pos_by_code.keys()) | set(trades_by_code.keys()))
        pos_pnls: list[PositionDailyPnl] = []
        est_prev_mv = 0.0
        total_fees_today = 0.0

        # Compute cash dividends received on ex-date today for held positions
        dividend_cash_today = 0.0
        if all_codes:
            ca_map = self.db.list_corporate_actions_batch(all_codes)
            applied_ca = self.db.list_applied_corporate_actions(account)
        else:
            ca_map = {}
            applied_ca = set()

        # Resolve preliminary previous equity first so contribution_bps has exact denominator
        for code in all_codes:
            pos = pos_by_code.get(code)
            sym_trades = trades_by_code.get(code, [])
            curr_shares = pos.total_shares if pos is not None else 0
            bought_shares = sum(t.shares for t in sym_trades if t.side == OrderSide.BUY)
            sold_shares = sum(t.shares for t in sym_trades if t.side == OrderSide.SELL)
            prev_shares = max(0, curr_shares - bought_shares + sold_shares)
            if prev_report_positions and code in prev_report_positions and prev_shares == 0:
                prev_shares = max(0, int(prev_report_positions[code][0]))

            for ca in ca_map.get(code, []):
                if str(ca.ex_date) == str(trade_date) and float(ca.cash_dividend_per_share) > 0.0:
                    div_shares = float(prev_shares)
                    if (code, str(trade_date)) in applied_ca and float(ca.bonus_shares_ratio) > 0.0:
                        div_shares = div_shares / (1.0 + float(ca.bonus_shares_ratio))
                    if div_shares > 0.0:
                        dividend_cash_today += round(div_shares * float(ca.cash_dividend_per_share), 2)

            curr_close = curr_price_map.get(
                code,
                pos.last_price if pos is not None and pos.last_price > 0 else (sym_trades[-1].price if sym_trades else 0.0),
            )
            prev_close = prev_price_map.get(code, 0.0)
            if prev_close <= 0.0 and prev_report_positions and code in prev_report_positions:
                prev_close = float(prev_report_positions[code][1])
            if prev_close <= 0.0:
                prev_close = (
                    pos.avg_cost
                    if (pos is not None and pos.avg_cost > 0 and prev_shares > 0)
                    else curr_close
                )
            est_prev_mv += prev_shares * prev_close

        dividend_cash_today = round(dividend_cash_today, 2)
        trade_cash_flow = round(sum(t.net_cash_flow for t in trades_today), 2)
        inferred_prev_cash = round(
            summary.cash - cash_flow_total - trade_cash_flow - dividend_cash_today, 2
        )
        inferred_prev_equity = round(inferred_prev_cash + est_prev_mv, 2)

        if not prev_nav_df.empty:
            prev_equity = float(prev_nav_df.iloc[-1]["total_equity"])
        else:
            prev_equity = inferred_prev_equity if inferred_prev_equity > 0 else float(summary.initial_capital)

        curr_equity = float(summary.total_equity)
        total_daily_pnl = round(curr_equity - prev_equity - cash_flow_total, 2)
        denom_equity = prev_equity + max(0.0, cash_flow_total)
        total_daily_return = (total_daily_pnl / prev_equity) if prev_equity > 0.0 else (
            (total_daily_pnl / denom_equity) if denom_equity > 0.0 else 0.0
        )

        # Build detailed per-position breakdown
        for code in all_codes:
            pos = pos_by_code.get(code)
            sym_trades = trades_by_code.get(code, [])
            curr_shares = pos.total_shares if pos is not None else 0
            bought_shares = sum(t.shares for t in sym_trades if t.side == OrderSide.BUY)
            sold_shares = sum(t.shares for t in sym_trades if t.side == OrderSide.SELL)
            prev_shares = max(0, curr_shares - bought_shares + sold_shares)

            curr_close = curr_price_map.get(
                code,
                pos.last_price if pos is not None and pos.last_price > 0 else (sym_trades[-1].price if sym_trades else 0.0),
            )
            prev_close = prev_price_map.get(code, 0.0)
            if prev_close <= 0.0 and prev_report_positions and code in prev_report_positions:
                prev_close = float(prev_report_positions[code][1])
            if prev_close <= 0.0:
                prev_close = (
                    pos.avg_cost
                    if (pos is not None and pos.avg_cost > 0 and prev_shares > 0)
                    else curr_close
                )

            holding_pnl = prev_shares * (curr_close - prev_close)
            intraday_trade_pnl = 0.0
            sym_fees = 0.0
            sym_net_cf = 0.0
            for t in sym_trades:
                sym_fees += float(t.total_fee)
                sym_net_cf += float(t.net_cash_flow)
                if t.side == OrderSide.BUY:
                    intraday_trade_pnl += t.shares * (curr_close - t.price)
                else:
                    intraday_trade_pnl += t.shares * (t.price - curr_close)

            mv_change = (curr_shares * curr_close) - (prev_shares * prev_close)
            net_pnl = round(mv_change + sym_net_cf, 2)
            total_fees_today += sym_fees
            contrib_bps = ((net_pnl / prev_equity) * 10000.0) if prev_equity > 0.0 else 0.0
            sym_ret = ((curr_close / prev_close) - 1.0) if prev_close > 0.0 else 0.0
            disp_name = pos.name if pos is not None else sym_trades[0].name
            atype = pos.asset_type if pos is not None else sym_trades[0].asset_type

            pos_pnls.append(
                PositionDailyPnl(
                    code=code,
                    name=disp_name,
                    asset_type=atype,
                    prev_shares=prev_shares,
                    curr_shares=curr_shares,
                    prev_close=round(prev_close, 4),
                    curr_close=round(curr_close, 4),
                    holding_pnl=round(holding_pnl, 2),
                    intraday_trade_pnl=round(intraday_trade_pnl, 2),
                    fees=round(sym_fees, 2),
                    net_pnl=net_pnl,
                    contribution_bps=round(contrib_bps, 2),
                    daily_return=round(sym_ret, 6),
                )
            )

        pos_pnls.sort(key=lambda r: abs(r.net_pnl), reverse=True)
        sum_net_pnl = round(sum(p.net_pnl for p in pos_pnls), 2)
        residual_pnl = round(total_daily_pnl - sum_net_pnl - dividend_cash_today, 2)

        return DailyPnlBreakdown(
            trade_date=trade_date,
            prev_date=prev_nav_date,
            prev_equity=round(prev_equity, 2),
            curr_equity=round(curr_equity, 2),
            cash_flow_today=cash_flow_total,
            dividend_cash_today=dividend_cash_today,
            total_daily_pnl=total_daily_pnl,
            total_daily_return=round(total_daily_return, 6),
            benchmark_code=benchmark_code,
            benchmark_return=round(float(benchmark_return), 6),
            excess_vs_benchmark=round(total_daily_return - float(benchmark_return), 6),
            style_excess_return=(round(style_excess_return, 6) if style_excess_return is not None else None),
            total_fees_today=round(total_fees_today, 2),
            residual_pnl=residual_pnl,
            positions=pos_pnls,
        )
