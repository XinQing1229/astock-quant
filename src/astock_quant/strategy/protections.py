"""Pluggable dual-scope risk protection manager (`global` & `symbol` locks).

Inspired by Freqtrade's `ProtectionManager` + `PairLocks`, unifies symbol-level cooldowns
(`StopLossCooldownProtection`) with account-level circuit breakers (`AccountDrawdownGuard`,
`ConsecutiveLossGuard`) so backtests and live paper accounts share identical lock semantics.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, Protocol

from astock_quant.models import StopLossCooldown


@dataclass(frozen=True)
class ProtectionDecision:
    locked: bool
    lock_until: str  # YYYY-MM-DD
    scope: Literal["global", "symbol"]
    code: str | None
    rule_name: str
    reason: str


class BaseProtection(Protocol):
    name: str

    def check_global(
        self,
        *,
        trade_date: str,
        nav_history: list[float] | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None: ...

    def check_symbol(
        self,
        *,
        code: str,
        trade_date: str,
        active_cooldown: StopLossCooldown | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None: ...


def _add_calendar_days(iso_date: str, days: int) -> str:
    dt = date.fromisoformat(str(iso_date)[:10])
    return (dt + timedelta(days=max(1, int(days)))).isoformat()


class StopLossCooldownProtection:
    """Seamless adapter for existing per-symbol `StopLossCooldown` records."""

    name = "stop_loss_cooldown"

    def check_global(
        self,
        *,
        trade_date: str,
        nav_history: list[float] | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        return None

    def check_symbol(
        self,
        *,
        code: str,
        trade_date: str,
        active_cooldown: StopLossCooldown | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        if active_cooldown is not None and trade_date <= str(active_cooldown.cooldown_until):
            return ProtectionDecision(
                locked=True,
                lock_until=str(active_cooldown.cooldown_until),
                scope="symbol",
                code=code,
                rule_name=self.name,
                reason=f"处于硬止损冷却期至 {active_cooldown.cooldown_until}",
            )
        return None


class AccountDrawdownGuard:
    """Triggers a global account lock when rolling drawdown exceeds `max_drawdown_pct`."""

    name = "account_drawdown_guard"

    def __init__(
        self,
        *,
        max_drawdown_pct: float = 0.08,
        lookback_points: int = 20,
        lock_days: int = 5,
    ) -> None:
        self.max_drawdown_pct = max(0.01, float(max_drawdown_pct))
        self.lookback_points = max(2, int(lookback_points))
        self.lock_days = max(1, int(lock_days))

    def check_global(
        self,
        *,
        trade_date: str,
        nav_history: list[float] | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        if not nav_history or len(nav_history) < 2:
            return None
        window = [float(x) for x in nav_history[-self.lookback_points :] if float(x) > 0]
        if len(window) < 2:
            return None
        peak = max(window)
        curr = window[-1]
        dd = (peak - curr) / peak if peak > 0 else 0.0
        if dd >= self.max_drawdown_pct:
            until = _add_calendar_days(trade_date, self.lock_days)
            return ProtectionDecision(
                locked=True,
                lock_until=until,
                scope="global",
                code=None,
                rule_name=self.name,
                reason=f"近 {len(window)} 期账户回撤 {dd:.2%} >= 阈值 {self.max_drawdown_pct:.2%}，全局暂停新开仓至 {until}",
            )
        return None

    def check_symbol(
        self,
        *,
        code: str,
        trade_date: str,
        active_cooldown: StopLossCooldown | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        return None


class ConsecutiveLossGuard:
    """Triggers a global cooldown lock after `min_consecutive_losses` consecutive losing sells."""

    name = "consecutive_loss_guard"

    def __init__(self, *, min_consecutive_losses: int = 3, lock_days: int = 3) -> None:
        self.min_consecutive_losses = max(2, int(min_consecutive_losses))
        self.lock_days = max(1, int(lock_days))

    def check_global(
        self,
        *,
        trade_date: str,
        nav_history: list[float] | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        if not recent_trades:
            return None
        consec = 0
        for tr in reversed(recent_trades):
            pnl = float(tr.get("realized_pnl", 0.0) or 0.0)
            if pnl < 0.0:
                consec += 1
            elif pnl > 0.0:
                break
        if consec >= self.min_consecutive_losses:
            until = _add_calendar_days(trade_date, self.lock_days)
            return ProtectionDecision(
                locked=True,
                lock_until=until,
                scope="global",
                code=None,
                rule_name=self.name,
                reason=f"连续 {consec} 笔亏损平仓，触发账户冷静期至 {until}",
            )
        return None

    def check_symbol(
        self,
        *,
        code: str,
        trade_date: str,
        active_cooldown: StopLossCooldown | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        return None


class ProtectionManager:
    """Coordinates global and symbol protections with automatic expiry tracking."""

    def __init__(self, protections: list[BaseProtection] | None = None) -> None:
        self.protections: list[BaseProtection] = list(protections or [StopLossCooldownProtection()])
        self._global_lock: ProtectionDecision | None = None
        self._symbol_locks: dict[str, ProtectionDecision] = {}

    def check_global(
        self,
        *,
        trade_date: str,
        nav_history: list[float] | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        if self._global_lock is not None:
            if trade_date <= self._global_lock.lock_until:
                return self._global_lock
            self._global_lock = None

        for p in self.protections:
            dec = p.check_global(
                trade_date=trade_date,
                nav_history=nav_history,
                recent_trades=recent_trades,
            )
            if dec is not None and dec.locked:
                self._global_lock = dec
                return dec
        return None

    def check_symbol(
        self,
        *,
        code: str,
        trade_date: str,
        active_cooldown: StopLossCooldown | None = None,
        recent_trades: list[dict[str, Any]] | None = None,
    ) -> ProtectionDecision | None:
        existing = self._symbol_locks.get(code)
        if existing is not None:
            if trade_date <= existing.lock_until:
                return existing
            self._symbol_locks.pop(code, None)

        for p in self.protections:
            dec = p.check_symbol(
                code=code,
                trade_date=trade_date,
                active_cooldown=active_cooldown,
                recent_trades=recent_trades,
            )
            if dec is not None and dec.locked:
                self._symbol_locks[code] = dec
                return dec
        return None
