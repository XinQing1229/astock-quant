"""双账本管理（持仓导入、现金调整、资金流水、成交流水与止损冷却）服务。"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CashFlowRecord,
    OrderSide,
    Position,
    StopLossCooldown,
    TradeRecord,
)

logger = logging.getLogger(__name__)


class LedgerServiceMixin:
    """Account ledger writes, pre-write auto-backup, cash flows, and trade recording."""

    def _resolve_effective_backup_dir(self) -> Path:
        if self.db.db_path.resolve() == self.config.resolve_db_path().resolve():
            return self.config.resolve_backup_dir()
        return self.db.db_path.parent / "backups"

    def _maybe_auto_backup_before_write(self, *, force: bool = False) -> None:
        if not force and not getattr(self.config.database, "auto_backup_enabled", True):
            return
        today = today_cn_str()
        if not force and self.db.get_meta("last_auto_backup_date") == today:
            return
        try:
            self.db.create_ledger_backup(
                self._resolve_effective_backup_dir(),
                keep_count=self.config.database.backup_keep_count,
            )
            self.db.set_meta("last_auto_backup_date", today)
        except Exception as exc:
            logger.warning("Auto-backup before write failed: %s", exc)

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
        """Import/override a position through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        return self.ledger.import_position(
            account=account,
            code=code,
            name=name,
            asset_type=asset_type,
            shares=shares,
            avg_cost=avg_cost,
            entry_date=entry_date,
            set_cash=set_cash,
            entry_atr=entry_atr,
            peak_price=peak_price,
            available_shares=available_shares,
        )

    def adjust_cash(
        self,
        account: str,
        new_cash: float,
        new_initial_capital: float | None = None,
    ) -> None:
        """Adjust account cash through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.adjust_cash(
            account=account,
            new_cash=new_cash,
            new_initial_capital=new_initial_capital,
        )

    def reset_account(
        self,
        account: str,
        initial_capital: float | None = None,
    ) -> None:
        """Reset an account with forced immediate pre-write backup ignoring same-day cooldown (R3-5)."""
        self._maybe_auto_backup_before_write(force=True)
        self.ledger.reset_account(account=account, initial_capital=initial_capital)

    def update_account_fees(self, account: str, fees: FeeConfig) -> None:
        """Update account fee configuration through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.update_account_fees(account, fees)

    def get_account_summary(self, account: str = "paper") -> AccountSummary:
        positions = self.db.list_positions(account)
        prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.get_account_summary(account, prices)

    def record_cash_flow(
        self,
        account: str,
        flow_date: str,
        amount: float,
        note: str = "",
    ) -> CashFlowRecord:
        self._maybe_auto_backup_before_write()
        positions = self.db.list_positions(account)
        latest_prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.record_cash_flow(
            account=account,
            flow_date=flow_date,
            amount=amount,
            latest_prices=latest_prices,
            note=note,
        )

    def _compute_cooldown_until(self, trade_date: str, cooldown_days: int) -> str:
        days = max(1, int(cooldown_days))
        future_dates = self.db.list_trading_dates(start_date=trade_date)
        later = [d for d in future_dates if d > trade_date]
        if len(later) >= days:
            return later[days - 1]

        base_str = later[-1] if later else trade_date
        remaining = days - len(later)
        try:
            dt = date.fromisoformat(str(base_str)[:10])
        except ValueError:
            return str(trade_date)
        steps = 0
        while steps < remaining:
            dt += timedelta(days=1)
            if dt.weekday() < 5:
                steps += 1
        return dt.isoformat()

    def _is_hard_stop_sell(
        self,
        norm_code: str,
        trade_date: str,
        sell_price: float,
        pos: Position | None,
        note: str,
    ) -> bool:
        upper_note = str(note or "").upper()
        if "硬止损" in str(note or "") or "HARD_STOP" in upper_note:
            return True
        if pos is None or pos.avg_cost <= 0.0:
            return False

        eff_config = self.config.resolve_effective_config()
        profile = eff_config.active_risk_profile
        eff_entry_atr = float(pos.entry_atr) if pos.entry_atr > 0.0 else 0.0
        if eff_entry_atr <= 0.0:
            df = self.get_symbol_bars(norm_code, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                eff_entry_atr = max(0.0, float(df.iloc[-1]["atr_raw"]))
        entry_atr_pct = (eff_entry_atr / pos.avg_cost) if eff_entry_atr > 0.0 else 0.0
        if entry_atr_pct > 0.0:
            hard_min = float(getattr(profile, "hard_stop_min_pct", 0.04))
            hard_dist = min(
                float(profile.hard_stop_pct),
                max(hard_min, float(profile.hard_stop_atr_mult) * entry_atr_pct),
            )
        else:
            hard_dist = float(profile.hard_stop_pct)
        hard_stop_price = round(max(0.001, pos.avg_cost * (1.0 - hard_dist)), 4)
        return float(sell_price) <= hard_stop_price + 1e-9

    def record_trade(
        self,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        shares: int,
        price: float,
        name: str = "",
        entry_atr: float = 0.0,
        custom_fee: float | None = None,
        note: str = "",
        override_t1: bool = False,
        *,
        idempotency_key: str | None = None,
        release_id: int | None = None,
        _skip_auto_backup: bool = False,
    ) -> TradeRecord:
        if not _skip_auto_backup:
            self._maybe_auto_backup_before_write()
        eff_config = self.config.resolve_effective_config()
        norm = normalize_code(code)
        wl = self.db.get_watchlist_item(norm)
        pos = self.db.get_position(account, norm)
        resolved_name = name or (wl.name if wl else (pos.name if pos else norm))
        atype = wl.asset_type if wl else (pos.asset_type if pos else detect_asset_type(norm))
        if entry_atr <= 0 and side == OrderSide.BUY:
            df = self.get_symbol_bars(norm, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                entry_atr = float(df.iloc[-1]["atr_raw"])
        cooldown_days = int(getattr(eff_config.strategy, "stop_loss_cooldown_days", 0))
        is_hard_stop = (
            side == OrderSide.SELL
            and cooldown_days > 0
            and self._is_hard_stop_sell(norm, trade_date, price, pos, note)
        )
        cooldown_until = self._compute_cooldown_until(trade_date, cooldown_days) if is_hard_stop else ""
        eff_release_id = release_id if release_id is not None else self.release_id
        with self.db.transaction():
            trade_rec = self.ledger.record_trade(
                account=account,
                trade_date=trade_date,
                code=norm,
                name=resolved_name,
                asset_type=atype,
                side=side,
                shares=shares,
                price=price,
                entry_atr=entry_atr,
                custom_fee=custom_fee,
                note=note,
                override_t1=override_t1,
                idempotency_key=idempotency_key,
                release_id=eff_release_id,
            )
            if is_hard_stop:
                self.db.upsert_stop_loss_cooldown(
                    StopLossCooldown(
                        account=account,
                        code=norm,
                        trigger_date=trade_date,
                        cooldown_until=cooldown_until,
                        reason=note or f"硬止损卖出触发 {cooldown_days} 交易日冷却",
                    )
                )
        return trade_rec
