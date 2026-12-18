"""模拟盘账本（账户、持仓、成交、净值、资金流水、止损冷却）仓储。"""

from __future__ import annotations

import sqlite3

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.core.time_utils import now_cn_iso
from astock_quant.models import (
    AssetType,
    CashFlowRecord,
    OrderSide,
    Position,
    StopLossCooldown,
    TradeRecord,
)


def _now_iso() -> str:
    return now_cn_iso()


VALID_ACCOUNT_TYPES = {"paper"}
VALID_AUTO_FILL_MODES = {"manual", "preclose_ref", "review_close", "next_open_catchup"}
VALID_ACCOUNT_STATUSES = {"active", "archived"}


def _row_to_account_dict(r: sqlite3.Row) -> dict:
    keys = set(r.keys())
    acct_name = str(r["account"])
    acct_type = "paper"
    raw_sk = r["strategy_key"] if "strategy_key" in keys else None
    raw_rid = r["release_id"] if "release_id" in keys else None
    raw_prof = r["profile_name"] if "profile_name" in keys else None
    raw_af = str(r["auto_fill_mode"]) if "auto_fill_mode" in keys and r["auto_fill_mode"] else "manual"
    raw_status = str(r["status"]) if "status" in keys and r["status"] else "active"
    return {
        "account": acct_name,
        "label": r["label"],
        "account_type": acct_type,
        "strategy_key": (str(raw_sk).strip() or None) if raw_sk is not None else None,
        "release_id": int(raw_rid) if raw_rid is not None else None,
        "profile_name": (str(raw_prof).strip() or None) if raw_prof is not None else None,
        "auto_fill_mode": raw_af,
        "status": raw_status,
        "initial_capital": float(r["initial_capital"]),
        "cash": float(r["cash"]),
        "total_shares": float(r["total_shares"]),
        "fees": FeeConfig.model_validate_json(r["fees_json"]),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }


class LedgerRepoMixin:
    """Multi-account ledger persistence: accounts, positions, trades, NAV, cash flows, and cooldowns."""

    def ensure_account(
        self,
        account: str,
        label: str,
        initial_capital: float,
        fees: FeeConfig,
        *,
        account_type: str | None = None,
        strategy_key: str | None = None,
        release_id: int | None = None,
        profile_name: str | None = None,
        auto_fill_mode: str = "manual",
        status: str = "active",
    ) -> None:
        if self.get_account(account) is not None:
            return
        eff_type = (account_type or "paper").strip().lower()
        if eff_type not in VALID_ACCOUNT_TYPES:
            raise ValueError(f"Unsupported account_type: {account_type!r}")
        eff_af = str(auto_fill_mode or "manual").strip().lower()
        if eff_af not in VALID_AUTO_FILL_MODES:
            raise ValueError(f"Unsupported auto_fill_mode: {auto_fill_mode!r}")
        eff_status = str(status or "active").strip().lower()
        if eff_status not in VALID_ACCOUNT_STATUSES:
            raise ValueError(f"Unsupported account status: {status!r}")
        now = _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO accounts (
                    account, label, account_type, strategy_key, release_id, profile_name,
                    auto_fill_mode, status, initial_capital, cash, total_shares, fees_json,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    label,
                    eff_type,
                    (strategy_key.strip() or None) if strategy_key else None,
                    int(release_id) if release_id is not None else None,
                    (profile_name.strip() or None) if profile_name else None,
                    eff_af,
                    eff_status,
                    float(initial_capital),
                    float(initial_capital),
                    float(initial_capital),
                    fees.model_dump_json(),
                    now,
                    now,
                ),
            )

    def create_paper_account(
        self,
        account: str,
        label: str,
        initial_capital: float,
        fees: FeeConfig,
        *,
        strategy_key: str | None = None,
        release_id: int | None = None,
        profile_name: str | None = None,
        auto_fill_mode: str = "manual",
    ) -> dict:
        clean = str(account or "").strip().lower()
        if not clean or clean == "live":
            raise ValueError(f"非法模拟盘账户标识: {account!r}")
        if self.get_account(clean) is not None:
            raise ValueError(f"账户已存在: {clean!r}")
        if initial_capital <= 0:
            raise ValueError(f"初始资金必须大于 0: {initial_capital}")
        eff_af = str(auto_fill_mode or "manual").strip().lower()
        if eff_af not in VALID_AUTO_FILL_MODES:
            raise ValueError(f"不支持的自动入账模式: {auto_fill_mode!r}")
        self.ensure_account(
            account=clean,
            label=label.strip() or clean,
            initial_capital=float(initial_capital),
            fees=fees,
            account_type="paper",
            strategy_key=strategy_key,
            release_id=release_id,
            profile_name=profile_name,
            auto_fill_mode=eff_af,
            status="active",
        )
        created = self.get_account(clean)
        assert created is not None
        return created

    def update_account_config(
        self,
        account: str,
        *,
        label: str | None = None,
        strategy_key: str | None = None,
        clear_strategy_key: bool = False,
        release_id: int | None = None,
        clear_release_id: bool = False,
        profile_name: str | None = None,
        clear_profile_name: bool = False,
        auto_fill_mode: str | None = None,
        status: str | None = None,
    ) -> dict:
        existing = self.get_account(account)
        if existing is None:
            raise ValueError(f"账户不存在: {account!r}")

        new_label = label.strip() if (label is not None and label.strip()) else existing["label"]
        if clear_strategy_key:
            new_sk = None
        elif strategy_key is not None:
            new_sk = strategy_key.strip() or None
        else:
            new_sk = existing["strategy_key"]

        if clear_release_id:
            new_rid = None
        elif release_id is not None:
            new_rid = int(release_id)
        else:
            new_rid = existing["release_id"]

        if clear_profile_name:
            new_prof = None
        elif profile_name is not None:
            new_prof = profile_name.strip() or None
        else:
            new_prof = existing["profile_name"]

        if auto_fill_mode is not None:
            cand_af = str(auto_fill_mode).strip().lower()
            if cand_af not in VALID_AUTO_FILL_MODES:
                raise ValueError(f"不支持的自动入账模式: {auto_fill_mode!r}")
            new_af = cand_af
        else:
            new_af = existing["auto_fill_mode"]

        if status is not None:
            cand_st = str(status).strip().lower()
            if cand_st not in VALID_ACCOUNT_STATUSES:
                raise ValueError(f"不支持的账户状态: {status!r}")
            new_status = cand_st
        else:
            new_status = existing["status"]

        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE accounts
                SET label = ?, strategy_key = ?, release_id = ?, profile_name = ?,
                    auto_fill_mode = ?, status = ?, updated_at = ?
                WHERE account = ?
                """,
                (new_label, new_sk, new_rid, new_prof, new_af, new_status, _now_iso(), account),
            )
        updated = self.get_account(account)
        assert updated is not None
        return updated

    def delete_paper_account(self, account: str) -> bool:
        clean = str(account or "").strip().lower()
        if clean == "paper":
            raise ValueError(f"内置默认账户 {clean!r} 不可删除，请使用重置或归档操作")
        existing = self.get_account(clean)
        if existing is None:
            return False
        with self.transaction() as conn:
            conn.execute("DELETE FROM daily_signals WHERE account = ?", (clean,))
            conn.execute("DELETE FROM order_confirmations WHERE account = ?", (clean,))
            conn.execute(
                "DELETE FROM app_meta WHERE key LIKE ? OR key LIKE ? OR key LIKE ?",
                (f"dd_guard_%:{clean}", f"drawdown_guard_level:{clean}", f"skipped_orders:{clean}:%"),
            )
            cur = conn.execute("DELETE FROM accounts WHERE account = ?", (clean,))
            return int(cur.rowcount or 0) > 0

    def get_account(self, account: str) -> dict | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM accounts WHERE account = ?", (account,)).fetchone()
        if not r:
            return None
        return _row_to_account_dict(r)

    def list_accounts(
        self,
        *,
        active_only: bool = False,
        account_type: str | None = None,
    ) -> list[dict]:
        clauses: list[str] = ["LOWER(account) != 'live'"]
        params: list[object] = []
        if active_only:
            clauses.append("status = 'active'")
        if account_type is not None:
            clauses.append("account_type = ?")
            params.append(str(account_type).strip().lower())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM accounts {where_sql} "
            "ORDER BY CASE WHEN account = 'paper' THEN 0 ELSE 1 END, account ASC"
        )
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_account_dict(r) for r in rows]

    def update_account_cash_and_shares(
        self,
        account: str,
        cash: float,
        total_shares: float,
        initial_capital: float | None = None,
    ) -> None:
        with self.transaction() as conn:
            if initial_capital is not None:
                conn.execute(
                    "UPDATE accounts SET cash = ?, total_shares = ?, initial_capital = ?, updated_at = ? WHERE account = ?",
                    (float(cash), float(total_shares), float(initial_capital), _now_iso(), account),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET cash = ?, total_shares = ?, updated_at = ? WHERE account = ?",
                    (float(cash), float(total_shares), _now_iso(), account),
                )

    def update_account_cash(self, account: str, cash: float, initial_capital: float | None = None) -> None:
        with self.transaction() as conn:
            if initial_capital is not None:
                has_flows = conn.execute(
                    "SELECT 1 FROM cash_flows WHERE account = ? LIMIT 1",
                    (account,),
                ).fetchone()
                if has_flows is None:
                    conn.execute(
                        "UPDATE accounts SET cash = ?, initial_capital = ?, total_shares = ?, updated_at = ? WHERE account = ?",
                        (float(cash), float(initial_capital), float(initial_capital), _now_iso(), account),
                    )
                else:
                    conn.execute(
                        "UPDATE accounts SET cash = ?, initial_capital = ?, updated_at = ? WHERE account = ?",
                        (float(cash), float(initial_capital), _now_iso(), account),
                    )
            else:
                conn.execute(
                    "UPDATE accounts SET cash = ?, updated_at = ? WHERE account = ?",
                    (float(cash), _now_iso(), account),
                )

    def update_account_fees(self, account: str, fees: FeeConfig) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE accounts SET fees_json = ?, updated_at = ? WHERE account = ?",
                (fees.model_dump_json(), _now_iso(), account),
            )

    def reset_account(self, account: str, initial_capital: float, label: str | None = None) -> None:
        now = _now_iso()
        with self.transaction() as conn:
            conn.execute("DELETE FROM positions WHERE account = ?", (account,))
            conn.execute("DELETE FROM trades WHERE account = ?", (account,))
            conn.execute("DELETE FROM nav_history WHERE account = ?", (account,))
            conn.execute("DELETE FROM daily_signals WHERE account = ?", (account,))
            conn.execute("DELETE FROM applied_corporate_actions WHERE account = ?", (account,))
            conn.execute("DELETE FROM cash_flows WHERE account = ?", (account,))
            conn.execute("DELETE FROM stop_loss_cooldowns WHERE account = ?", (account,))
            conn.execute(
                "DELETE FROM app_meta WHERE key IN (?, ?, ?, ?, ?)",
                (
                    f"drawdown_guard_level:{account}",
                    f"dd_guard_level:{account}",
                    f"dd_guard_halted_days:{account}",
                    f"dd_guard_last_date:{account}",
                    f"dd_guard_probation_anchor:{account}",
                ),
            )
            if label:
                conn.execute(
                    "UPDATE accounts SET label = ?, initial_capital = ?, cash = ?, total_shares = ?, updated_at = ? WHERE account = ?",
                    (label, float(initial_capital), float(initial_capital), float(initial_capital), now, account),
                )
            else:
                conn.execute(
                    "UPDATE accounts SET initial_capital = ?, cash = ?, total_shares = ?, updated_at = ? WHERE account = ?",
                    (float(initial_capital), float(initial_capital), float(initial_capital), now, account),
                )

    def list_positions(self, account: str) -> list[Position]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM positions WHERE account = ? AND total_shares > 0 ORDER BY code ASC",
                (account,),
            ).fetchall()
        return [
            Position(
                account=r["account"],
                code=r["code"],
                name=r["name"],
                asset_type=AssetType(r["asset_type"]),
                total_shares=int(r["total_shares"]),
                available_shares=int(r["available_shares"]),
                avg_cost=float(r["avg_cost"]),
                entry_date=r["entry_date"],
                entry_atr=float(r["entry_atr"]),
                peak_price=float(r["peak_price"]),
                trailing_activated=bool(r["trailing_activated"]),
                last_trade_date=r["last_trade_date"],
            )
            for r in rows
        ]

    def list_all_held_codes(self) -> set[str]:
        """Return distinct symbol codes currently held across all accounts."""
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT code FROM positions WHERE total_shares > 0"
            ).fetchall()
        return {str(r["code"]) for r in rows if r["code"]}

    def get_position(self, account: str, code: str) -> Position | None:
        with self._read_conn() as conn:
            r = conn.execute(
                "SELECT * FROM positions WHERE account = ? AND code = ?",
                (account, code),
            ).fetchone()
        if not r or int(r["total_shares"]) <= 0:
            return None
        return Position(
            account=r["account"],
            code=r["code"],
            name=r["name"],
            asset_type=AssetType(r["asset_type"]),
            total_shares=int(r["total_shares"]),
            available_shares=int(r["available_shares"]),
            avg_cost=float(r["avg_cost"]),
            entry_date=r["entry_date"],
            entry_atr=float(r["entry_atr"]),
            peak_price=float(r["peak_price"]),
            trailing_activated=bool(r["trailing_activated"]),
            last_trade_date=r["last_trade_date"],
        )

    def upsert_position(self, pos: Position) -> None:
        if pos.total_shares <= 0:
            self.delete_position(pos.account, pos.code)
            return
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO positions (
                    account, code, name, asset_type, total_shares, available_shares,
                    avg_cost, entry_date, entry_atr, peak_price, trailing_activated, last_trade_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, code) DO UPDATE SET
                    name = excluded.name,
                    asset_type = excluded.asset_type,
                    total_shares = excluded.total_shares,
                    available_shares = excluded.available_shares,
                    avg_cost = excluded.avg_cost,
                    entry_date = excluded.entry_date,
                    entry_atr = excluded.entry_atr,
                    peak_price = excluded.peak_price,
                    trailing_activated = excluded.trailing_activated,
                    last_trade_date = excluded.last_trade_date
                """,
                (
                    pos.account,
                    pos.code,
                    pos.name,
                    pos.asset_type.value,
                    int(pos.total_shares),
                    int(pos.available_shares),
                    float(pos.avg_cost),
                    pos.entry_date,
                    float(pos.entry_atr),
                    float(pos.peak_price),
                    int(pos.trailing_activated),
                    pos.last_trade_date,
                ),
            )

    def delete_position(self, account: str, code: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM positions WHERE account = ? AND code = ?",
                (account, code),
            )

    @staticmethod
    def _row_to_trade(r: sqlite3.Row) -> TradeRecord:
        keys = r.keys()
        return TradeRecord(
            id=int(r["id"]),
            account=r["account"],
            trade_date=r["trade_date"],
            code=r["code"],
            name=r["name"],
            asset_type=AssetType(r["asset_type"]),
            side=OrderSide(r["side"]),
            shares=int(r["shares"]),
            price=float(r["price"]),
            gross_amount=float(r["gross_amount"]),
            commission=float(r["commission"]),
            stamp_duty=float(r["stamp_duty"]),
            transfer_fee=float(r["transfer_fee"]),
            total_fee=float(r["total_fee"]),
            net_cash_flow=float(r["net_cash_flow"]),
            note=r["note"],
            created_at=r["created_at"],
            idempotency_key=(str(r["idempotency_key"]) if "idempotency_key" in keys and r["idempotency_key"] is not None else None),
            release_id=(int(r["release_id"]) if "release_id" in keys and r["release_id"] is not None else None),
        )

    def insert_trade(self, trade: TradeRecord) -> int:
        created_at = trade.created_at or _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO trades (
                    account, trade_date, code, name, asset_type, side, shares, price,
                    gross_amount, commission, stamp_duty, transfer_fee, total_fee,
                    net_cash_flow, note, created_at, idempotency_key, release_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trade.account,
                    trade.trade_date,
                    trade.code,
                    trade.name,
                    trade.asset_type.value,
                    trade.side.value,
                    int(trade.shares),
                    float(trade.price),
                    float(trade.gross_amount),
                    float(trade.commission),
                    float(trade.stamp_duty),
                    float(trade.transfer_fee),
                    float(trade.total_fee),
                    float(trade.net_cash_flow),
                    trade.note,
                    created_at,
                    trade.idempotency_key,
                    int(trade.release_id) if trade.release_id is not None else None,
                ),
            )
            return int(cur.lastrowid)

    def get_trade_by_idempotency_key(self, account: str, idempotency_key: str) -> TradeRecord | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM trades WHERE account = ? AND idempotency_key = ? LIMIT 1",
                (account, idempotency_key),
            ).fetchone()
        return self._row_to_trade(row) if row else None

    def list_trades(self, account: str, limit: int = 200) -> list[TradeRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE account = ? ORDER BY trade_date DESC, id DESC LIMIT ?",
                (account, limit),
            ).fetchall()
        return [self._row_to_trade(r) for r in rows]

    def list_trades_on_date(self, account: str, trade_date: str) -> list[TradeRecord]:
        """Return all trades for an account on a specific trade_date in insertion order."""
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM trades WHERE account = ? AND trade_date = ? ORDER BY id ASC",
                (account, trade_date),
            ).fetchall()
        return [self._row_to_trade(r) for r in rows]

    def upsert_nav(
        self,
        account: str,
        trade_date: str,
        cash: float,
        market_value: float,
        total_equity: float,
        daily_return: float = 0.0,
        shares: float | None = None,
        unit_nav: float | None = None,
    ) -> None:
        with self.transaction() as conn:
            resolved_shares = shares
            if resolved_shares is None:
                acct_row = conn.execute(
                    "SELECT total_shares, initial_capital FROM accounts WHERE account = ?",
                    (account,),
                ).fetchone()
                if acct_row is not None:
                    acct_shares = float(acct_row["total_shares"])
                    resolved_shares = acct_shares if acct_shares > 0.0 else float(acct_row["initial_capital"])
                else:
                    resolved_shares = 0.0
            resolved_shares_f = float(resolved_shares)
            if unit_nav is None:
                resolved_unit_nav = (
                    float(total_equity) / resolved_shares_f
                    if resolved_shares_f > 0.0
                    else 1.0
                )
            else:
                resolved_unit_nav = float(unit_nav)

            conn.execute(
                """
                INSERT INTO nav_history (account, trade_date, cash, market_value, total_equity, daily_return, shares, unit_nav)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, trade_date) DO UPDATE SET
                    cash = excluded.cash,
                    market_value = excluded.market_value,
                    total_equity = excluded.total_equity,
                    daily_return = excluded.daily_return,
                    shares = excluded.shares,
                    unit_nav = excluded.unit_nav
                """,
                (
                    account,
                    trade_date,
                    float(cash),
                    float(market_value),
                    float(total_equity),
                    float(daily_return),
                    resolved_shares_f,
                    resolved_unit_nav,
                ),
            )

    def list_nav(self, account: str) -> pd.DataFrame:
        with self._read_conn() as conn:
            return pd.read_sql_query(
                "SELECT * FROM nav_history WHERE account = ? ORDER BY trade_date ASC",
                conn,
                params=[account],
            )

    def get_account_start_date(self, account: str) -> str:
        """Return earliest trade_date across nav_history and trades for an account."""
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT MIN(d) AS start_d FROM (
                    SELECT MIN(trade_date) AS d FROM nav_history WHERE account = ?
                    UNION ALL
                    SELECT MIN(trade_date) AS d FROM trades WHERE account = ?
                )
                WHERE d IS NOT NULL AND d != ''
                """,
                (account, account),
            ).fetchone()
        return str(row["start_d"])[:10] if (row and row["start_d"]) else ""

    def get_nav_peak_equity(self, account: str) -> float:
        with self._read_conn() as conn:
            acct_row = conn.execute(
                "SELECT initial_capital FROM accounts WHERE account = ?",
                (account,),
            ).fetchone()
            nav_row = conn.execute(
                "SELECT MAX(total_equity) AS max_eq FROM nav_history WHERE account = ?",
                (account,),
            ).fetchone()
        init_cap = float(acct_row["initial_capital"]) if acct_row else 0.0
        nav_peak = float(nav_row["max_eq"]) if nav_row and nav_row["max_eq"] is not None else 0.0
        return max(init_cap, nav_peak)

    def get_nav_peak_unit_nav(self, account: str) -> float:
        with self._read_conn() as conn:
            nav_row = conn.execute(
                "SELECT MAX(unit_nav) AS max_nav FROM nav_history WHERE account = ?",
                (account,),
            ).fetchone()
        max_nav = float(nav_row["max_nav"]) if nav_row and nav_row["max_nav"] is not None else 1.0
        return max(1.0, max_nav)

    def insert_cash_flow(self, flow: CashFlowRecord) -> int:
        created_at = flow.created_at or _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO cash_flows (account, flow_date, amount, shares_delta, unit_nav, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    flow.account,
                    flow.flow_date,
                    float(flow.amount),
                    float(flow.shares_delta),
                    float(flow.unit_nav),
                    flow.note,
                    created_at,
                ),
            )
            return int(cur.lastrowid)

    def list_cash_flows(self, account: str, limit: int = 200) -> list[CashFlowRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM cash_flows WHERE account = ? ORDER BY flow_date DESC, id DESC LIMIT ?",
                (account, max(1, int(limit))),
            ).fetchall()
        return [
            CashFlowRecord(
                id=int(r["id"]),
                account=r["account"],
                flow_date=r["flow_date"],
                amount=float(r["amount"]),
                shares_delta=float(r["shares_delta"]),
                unit_nav=float(r["unit_nav"]),
                note=r["note"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def sum_cash_flows(self, account: str) -> float:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(amount), 0.0) AS total_amt FROM cash_flows WHERE account = ?",
                (account,),
            ).fetchone()
        return float(row["total_amt"]) if row and row["total_amt"] is not None else 0.0

    def list_cash_flows_on_date(self, account: str, flow_date: str) -> list[CashFlowRecord]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM cash_flows WHERE account = ? AND flow_date = ? ORDER BY id ASC",
                (account, flow_date),
            ).fetchall()
        return [
            CashFlowRecord(
                id=int(r["id"]),
                account=r["account"],
                flow_date=r["flow_date"],
                amount=float(r["amount"]),
                shares_delta=float(r["shares_delta"]),
                unit_nav=float(r["unit_nav"]),
                note=r["note"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def upsert_stop_loss_cooldown(self, cooldown: StopLossCooldown) -> None:
        created_at = cooldown.created_at or _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO stop_loss_cooldowns (account, code, trigger_date, cooldown_until, reason, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, code) DO UPDATE SET
                    trigger_date = excluded.trigger_date,
                    cooldown_until = excluded.cooldown_until,
                    reason = excluded.reason,
                    created_at = excluded.created_at
                """,
                (
                    cooldown.account,
                    cooldown.code,
                    cooldown.trigger_date,
                    cooldown.cooldown_until,
                    cooldown.reason,
                    created_at,
                ),
            )

    def list_stop_loss_cooldowns(
        self,
        account: str,
        active_on: str | None = None,
    ) -> list[StopLossCooldown]:
        sql = "SELECT * FROM stop_loss_cooldowns WHERE account = ?"
        params: list[object] = [account]
        if active_on is not None:
            sql += " AND cooldown_until >= ?"
            params.append(active_on)
        sql += " ORDER BY cooldown_until ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            StopLossCooldown(
                account=r["account"],
                code=r["code"],
                trigger_date=r["trigger_date"],
                cooldown_until=r["cooldown_until"],
                reason=r["reason"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def delete_stop_loss_cooldown(self, account: str, code: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "DELETE FROM stop_loss_cooldowns WHERE account = ? AND code = ?",
                (account, code),
            )
