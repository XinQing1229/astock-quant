"""Read-only event-sourcing ledger replay verifier (inspired by NautilusTrader EventStore).

Replays `accounts.initial_capital` + `cash_flows` + `trades` + `applied_corporate_actions`
in chronological order and compares the projected cash & share positions against the
materialized `accounts` and `positions` tables to catch silent ledger drift.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

if TYPE_CHECKING:
    from astock_quant.storage.db import QuantDB


class PositionDiff(BaseModel):
    code: str
    expected_shares: int
    actual_shares: int
    diff_shares: int


class LedgerIntegrityReport(BaseModel):
    account: str
    ok: bool = True
    expected_cash: float = 0.0
    actual_cash: float = 0.0
    cash_diff: float = 0.0
    position_diffs: list[PositionDiff] = Field(default_factory=list)
    events_replayed: int = 0
    issues: list[str] = Field(default_factory=list)


def verify_account_ledger_integrity(
    db: QuantDB,
    account: str,
    *,
    cash_tol: float = 0.01,
    share_tol: int = 0,
) -> LedgerIntegrityReport:
    """Replay all historical ledger events for `account` and compare with current balances."""
    with db._read_conn() as conn:
        acct_row = conn.execute(
            "SELECT account, initial_capital, cash FROM accounts WHERE account = ?",
            (account,),
        ).fetchone()
        if acct_row is None:
            return LedgerIntegrityReport(
                account=account,
                ok=False,
                issues=[f"账户 {account!r} 不存在"],
            )

        initial_capital = float(acct_row["initial_capital"])
        actual_cash = float(acct_row["cash"])

        pos_rows = conn.execute(
            "SELECT code, total_shares FROM positions WHERE account = ?",
            (account,),
        ).fetchall()
        actual_positions = {
            str(r["code"]): int(r["total_shares"])
            for r in pos_rows
            if int(r["total_shares"]) != 0
        }

        cf_rows = conn.execute(
            "SELECT id, flow_date, amount FROM cash_flows WHERE account = ? ORDER BY flow_date ASC, id ASC",
            (account,),
        ).fetchall()

        trade_rows = conn.execute(
            "SELECT id, trade_date, code, side, shares, net_cash_flow "
            "FROM trades WHERE account = ? ORDER BY trade_date ASC, id ASC",
            (account,),
        ).fetchall()

        ca_rows = conn.execute(
            """
            SELECT a.ex_date, a.code,
                   COALESCE(c.cash_dividend_per_share, 0.0) AS cash_div,
                   COALESCE(c.bonus_shares_ratio, 0.0) AS bonus_ratio
            FROM applied_corporate_actions a
            LEFT JOIN corporate_actions c
              ON a.code = c.code AND a.ex_date = c.ex_date
            WHERE a.account = ?
            ORDER BY a.ex_date ASC, a.code ASC
            """,
            (account,),
        ).fetchall()

    # Chronological event timeline: (date, priority, seq_id, kind, payload)
    # Priority order on same day: 0=corporate_action (pre-open), 1=cash_flow, 2=trade
    events: list[tuple[str, int, int, str, dict[str, object]]] = []
    for idx, r in enumerate(ca_rows):
        events.append(
            (
                str(r["ex_date"]),
                0,
                idx,
                "ca",
                {
                    "code": str(r["code"]),
                    "cash_div": float(r["cash_div"]),
                    "bonus_ratio": float(r["bonus_ratio"]),
                },
            )
        )
    for r in cf_rows:
        events.append(
            (
                str(r["flow_date"]),
                1,
                int(r["id"]),
                "cash_flow",
                {"amount": float(r["amount"])},
            )
        )
    for r in trade_rows:
        events.append(
            (
                str(r["trade_date"]),
                2,
                int(r["id"]),
                "trade",
                {
                    "code": str(r["code"]),
                    "side": str(r["side"]).upper(),
                    "shares": int(r["shares"]),
                    "net_cash_flow": float(r["net_cash_flow"]),
                },
            )
        )
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    replayed_cash = initial_capital
    replayed_positions: dict[str, int] = {}

    for _dt, _prio, _seq, kind, payload in events:
        if kind == "cash_flow":
            replayed_cash += float(payload["amount"])
        elif kind == "trade":
            code = str(payload["code"])
            side = str(payload["side"])
            shares = int(payload["shares"])
            replayed_cash += float(payload["net_cash_flow"])
            prev = replayed_positions.get(code, 0)
            if side == "BUY":
                replayed_positions[code] = prev + shares
            elif side == "SELL":
                new_shares = prev - shares
                if new_shares == 0:
                    replayed_positions.pop(code, None)
                else:
                    replayed_positions[code] = new_shares
        elif kind == "ca":
            code = str(payload["code"])
            held = replayed_positions.get(code, 0)
            if held > 0:
                cash_div = float(payload["cash_div"])
                bonus_ratio = float(payload["bonus_ratio"])
                if cash_div > 0.0:
                    replayed_cash += held * cash_div
                if bonus_ratio > 0.0:
                    replayed_positions[code] = held + int(round(held * bonus_ratio))

    replayed_positions = {k: v for k, v in replayed_positions.items() if v != 0}
    cash_diff = round(actual_cash - replayed_cash, 6)

    issues: list[str] = []
    if abs(cash_diff) > cash_tol:
        issues.append(
            f"账户 {account} 现金不平: 理论重放={replayed_cash:.2f}, 当前表={actual_cash:.2f}, 差额={cash_diff:+.2f}"
        )

    pos_diffs: list[PositionDiff] = []
    for code in sorted(set(replayed_positions.keys()) | set(actual_positions.keys())):
        exp_s = replayed_positions.get(code, 0)
        act_s = actual_positions.get(code, 0)
        diff_s = act_s - exp_s
        if abs(diff_s) > share_tol:
            pos_diffs.append(
                PositionDiff(
                    code=code,
                    expected_shares=exp_s,
                    actual_shares=act_s,
                    diff_shares=diff_s,
                )
            )
            issues.append(
                f"账户 {account} 标的 {code} 持仓不平: 理论重放={exp_s}, 当前表={act_s}, 差额={diff_s:+d}"
            )

    return LedgerIntegrityReport(
        account=account,
        ok=(len(issues) == 0),
        expected_cash=round(replayed_cash, 4),
        actual_cash=round(actual_cash, 4),
        cash_diff=cash_diff,
        position_diffs=pos_diffs,
        events_replayed=len(events),
        issues=issues,
    )


def verify_all_accounts_ledger_integrity(
    db: QuantDB,
    *,
    cash_tol: float = 0.01,
    share_tol: int = 0,
) -> list[LedgerIntegrityReport]:
    """Verify ledger integrity for all active accounts in `db`."""
    rows = db.list_accounts(active_only=True)
    return [
        verify_account_ledger_integrity(db, str(r["account"]), cash_tol=cash_tol, share_tol=share_tol)
        for r in rows
    ]
