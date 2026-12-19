"""Corporate actions, trading calendar, intraday snapshots, and ETF auxiliary market tables repo mixin."""

from __future__ import annotations

import json

from astock_quant.core.time_utils import now_cn_iso as _now_iso
from astock_quant.models import (
    CorporateAction,
    IntradaySnapshot,
)


class MarketAuxRepoMixin:
    """SQLite persistence for corporate actions, trading calendar, intraday snapshots, and ETF aux series."""

    def upsert_corporate_actions(
        self,
        actions: list[CorporateAction],
        overwrite_manual: bool = False,
    ) -> int:
        if not actions:
            return 0
        from astock_quant.data.quality import validate_corporate_actions_contract

        valid_actions, _ = validate_corporate_actions_contract(actions)
        if not valid_actions:
            return 0
        now = _now_iso()
        saved = 0
        with self.transaction() as conn:
            for act in valid_actions:
                if not overwrite_manual:
                    existing = conn.execute(
                        "SELECT source FROM corporate_actions WHERE code = ? AND ex_date = ?",
                        (act.code, act.ex_date),
                    ).fetchone()
                    if existing:
                        ex_src = str(existing["source"])
                        if act.source == "inferred" and ex_src in ("manual", "provider"):
                            continue
                        if act.source == "provider" and ex_src == "manual":
                            continue
                conn.execute(
                    """
                    INSERT INTO corporate_actions (
                        code, ex_date, cash_dividend_per_share, bonus_shares_ratio, source, note, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code, ex_date) DO UPDATE SET
                        cash_dividend_per_share = excluded.cash_dividend_per_share,
                        bonus_shares_ratio = excluded.bonus_shares_ratio,
                        source = excluded.source,
                        note = excluded.note,
                        updated_at = excluded.updated_at
                    """,
                    (
                        act.code,
                        act.ex_date,
                        float(act.cash_dividend_per_share),
                        float(act.bonus_shares_ratio),
                        act.source,
                        act.note,
                        now,
                    ),
                )
                saved += 1
        return saved

    def list_corporate_actions(
        self,
        code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[CorporateAction]:
        sql = "SELECT * FROM corporate_actions WHERE 1=1"
        params: list[object] = []
        if code:
            sql += " AND code = ?"
            params.append(code)
        if start_date:
            sql += " AND ex_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND ex_date <= ?"
            params.append(end_date)
        sql += " ORDER BY code ASC, ex_date ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            CorporateAction(
                code=r["code"],
                ex_date=r["ex_date"],
                cash_dividend_per_share=float(r["cash_dividend_per_share"]),
                bonus_shares_ratio=float(r["bonus_shares_ratio"]),
                source=str(r["source"]),
                note=str(r["note"]),
            )
            for r in rows
        ]

    def list_corporate_actions_batch(
        self,
        codes: list[str],
    ) -> dict[str, list[CorporateAction]]:
        """Batch-load corporate_actions keyed by code."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, list[CorporateAction]] = {c: [] for c in unique_codes}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM corporate_actions WHERE code IN ({placeholders}) ORDER BY code ASC, ex_date ASC",
                    chunk,
                ).fetchall()
                for r in rows:
                    out[str(r["code"])].append(
                        CorporateAction(
                            code=r["code"],
                            ex_date=r["ex_date"],
                            cash_dividend_per_share=float(r["cash_dividend_per_share"]),
                            bonus_shares_ratio=float(r["bonus_shares_ratio"]),
                            source=str(r["source"]),
                            note=str(r["note"]),
                        )
                    )
        return out

    def count_corporate_actions(self, code: str | None = None) -> int:
        with self._read_conn() as conn:
            if code:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM corporate_actions WHERE code = ?",
                    (code,),
                ).fetchone()
            else:
                row = conn.execute("SELECT COUNT(*) AS cnt FROM corporate_actions").fetchone()
        return int(row["cnt"]) if row else 0

    def get_corporate_actions_version(self) -> tuple[int, str]:
        """Return (row_count, max_updated_at) of corporate_actions for cache fingerprinting."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS max_upd FROM corporate_actions"
            ).fetchone()
        return (int(row["cnt"]), str(row["max_upd"])) if row else (0, "")

    def has_corporate_actions(self, code: str | None = None) -> bool:
        return self.count_corporate_actions(code=code) > 0

    def mark_corporate_action_applied(self, account: str, code: str, ex_date: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO applied_corporate_actions (account, code, ex_date, applied_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(account, code, ex_date) DO UPDATE SET applied_at = excluded.applied_at
                """,
                (account, code, ex_date, _now_iso()),
            )

    def list_applied_corporate_actions(self, account: str) -> set[tuple[str, str]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT code, ex_date FROM applied_corporate_actions WHERE account = ?",
                (account,),
            ).fetchall()
        return {(str(r["code"]), str(r["ex_date"])) for r in rows}

    def upsert_trading_calendar(self, dates: list[str], exchange: str = "SSE") -> int:
        unique_dates = sorted({d.strip() for d in dates if d and d.strip()})
        if not unique_dates:
            return 0
        rows = [(dt, exchange, 1) for dt in unique_dates]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO trading_calendar (trade_date, exchange, is_open)
                VALUES (?, ?, ?)
                ON CONFLICT(trade_date) DO UPDATE SET
                    exchange = excluded.exchange,
                    is_open = excluded.is_open
                """,
                rows,
            )
        return len(rows)

    def list_trading_dates(
        self,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[str]:
        sql = "SELECT trade_date FROM trading_calendar WHERE is_open = 1"
        params: list[object] = []
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [str(r["trade_date"]) for r in rows]

    def is_trading_day(self, trade_date: str) -> bool | None:
        with self._read_conn() as conn:
            cnt_row = conn.execute("SELECT COUNT(*) AS cnt FROM trading_calendar").fetchone()
            if not cnt_row or int(cnt_row["cnt"]) == 0:
                return None
            row = conn.execute(
                "SELECT is_open FROM trading_calendar WHERE trade_date = ?",
                (trade_date,),
            ).fetchone()
        return bool(row["is_open"]) if row else False

    def get_trading_calendar_fingerprint(self) -> tuple[int, str, int]:
        """Return `(open_count, max_trade_date, data_version)` for multi-process cache invalidation."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(trade_date), '') AS max_dt "
                "FROM trading_calendar WHERE is_open = 1"
            ).fetchone()
            dv_row = conn.execute("PRAGMA data_version").fetchone()
        cnt = int(row["cnt"]) if row else 0
        max_dt = str(row["max_dt"]) if row and row["max_dt"] else ""
        dv = int(dv_row[0]) if dv_row else 0
        return (cnt, max_dt, dv)

    def get_latest_trading_date(self, on_or_before: str | None = None) -> str | None:
        sql = "SELECT MAX(trade_date) AS max_dt FROM trading_calendar WHERE is_open = 1"
        params: list[object] = []
        if on_or_before:
            sql += " AND trade_date <= ?"
            params.append(on_or_before)
        with self._read_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return str(row["max_dt"]) if row and row["max_dt"] else None

    def get_prev_trading_date(self, before_date: str) -> str | None:
        """Return the latest open trading date strictly before `before_date`."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) AS prev_dt FROM trading_calendar WHERE is_open = 1 AND trade_date < ?",
                (before_date,),
            ).fetchone()
        return str(row["prev_dt"]) if row and row["prev_dt"] else None

    def get_next_trading_date(self, after_date: str) -> str | None:
        """Return the earliest open trading date strictly after `after_date`."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT MIN(trade_date) AS next_dt FROM trading_calendar WHERE is_open = 1 AND trade_date > ?",
                (after_date,),
            ).fetchone()
        return str(row["next_dt"]) if row and row["next_dt"] else None

    def upsert_intraday_snapshots(self, snapshots: list[IntradaySnapshot]) -> int:
        if not snapshots:
            return 0
        now = _now_iso()
        rows = [
            (
                s.code,
                s.trade_date,
                s.quote_time,
                float(s.price),
                float(s.open),
                float(s.high),
                float(s.low),
                float(s.prev_close),
                float(s.volume),
                float(s.amount),
                float(s.volume_scale),
                s.iopv,
                s.premium_rate,
                s.source,
                s.created_at or now,
            )
            for s in snapshots
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO intraday_snapshots (
                    code, trade_date, quote_time, price, open, high, low, prev_close,
                    volume, amount, volume_scale, iopv, premium_rate, source, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date, quote_time) DO UPDATE SET
                    price = excluded.price,
                    open = excluded.open,
                    high = excluded.high,
                    low = excluded.low,
                    prev_close = excluded.prev_close,
                    volume = excluded.volume,
                    amount = excluded.amount,
                    volume_scale = excluded.volume_scale,
                    iopv = excluded.iopv,
                    premium_rate = excluded.premium_rate,
                    source = excluded.source
                """,
                rows,
            )
        return len(rows)

    def list_intraday_snapshots(
        self,
        code: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        limit: int = 500,
    ) -> list[IntradaySnapshot]:
        sql = "SELECT * FROM intraday_snapshots WHERE 1=1"
        params: list[object] = []
        if code:
            sql += " AND code = ?"
            params.append(code)
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date DESC, quote_time DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            IntradaySnapshot(
                code=r["code"],
                trade_date=r["trade_date"],
                quote_time=r["quote_time"],
                price=float(r["price"]),
                open=float(r["open"]),
                high=float(r["high"]),
                low=float(r["low"]),
                prev_close=float(r["prev_close"]),
                volume=float(r["volume"]),
                amount=float(r["amount"]),
                volume_scale=float(r["volume_scale"]),
                iopv=float(r["iopv"]) if r["iopv"] is not None else None,
                premium_rate=float(r["premium_rate"]) if r["premium_rate"] is not None else None,
                source=r["source"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def upsert_daily_etf_premium(
        self,
        rows: list[dict[str, object]],
    ) -> int:
        """Upsert daily ETF IOPV premium records, keeping the latest quote_time per (code, trade_date)."""
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r["code"]),
                str(r["trade_date"]),
                float(r["close_price"]) if r.get("close_price") is not None else None,
                float(r["iopv"]) if r.get("iopv") is not None else None,
                float(r["premium_rate"]),
                str(r.get("quote_time") or ""),
                str(r.get("source") or "intraday_rollup"),
                str(r.get("updated_at") or now),
            )
            for r in rows
            if r.get("premium_rate") is not None
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO daily_etf_premium
                    (code, trade_date, close_price, iopv, premium_rate, quote_time, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    close_price = CASE
                        WHEN COALESCE(excluded.quote_time, '') >= COALESCE(daily_etf_premium.quote_time, '')
                        THEN excluded.close_price ELSE daily_etf_premium.close_price END,
                    iopv = CASE
                        WHEN COALESCE(excluded.quote_time, '') >= COALESCE(daily_etf_premium.quote_time, '')
                        THEN excluded.iopv ELSE daily_etf_premium.iopv END,
                    premium_rate = CASE
                        WHEN COALESCE(excluded.quote_time, '') >= COALESCE(daily_etf_premium.quote_time, '')
                        THEN excluded.premium_rate ELSE daily_etf_premium.premium_rate END,
                    quote_time = CASE
                        WHEN COALESCE(excluded.quote_time, '') >= COALESCE(daily_etf_premium.quote_time, '')
                        THEN excluded.quote_time ELSE daily_etf_premium.quote_time END,
                    source = CASE
                        WHEN COALESCE(excluded.quote_time, '') >= COALESCE(daily_etf_premium.quote_time, '')
                        THEN excluded.source ELSE daily_etf_premium.source END,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_daily_etf_premium(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM daily_etf_premium WHERE 1=1"
        params: list[object] = []
        if codes:
            placeholders = ",".join("?" for _ in codes)
            sql += f" AND code IN ({placeholders})"
            params.extend(codes)
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def record_etf_catchup_run(
        self,
        *,
        account: str,
        release_id: int | None,
        trigger_mode: str,
        from_date: str | None,
        to_date: str,
        days_replayed: int,
        trades_executed: int,
        ca_applied: int,
        skipped_orders: list[dict[str, object]],
        incomplete_codes: list[str],
        ran_at: str,
    ) -> int:
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO etf_catchup_runs
                    (account, release_id, trigger_mode, from_date, to_date, days_replayed,
                     trades_executed, ca_applied, skipped_orders_count, skipped_orders_json,
                     incomplete_codes_json, ran_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    release_id,
                    trigger_mode,
                    from_date,
                    to_date,
                    int(days_replayed),
                    int(trades_executed),
                    int(ca_applied),
                    len(skipped_orders),
                    json.dumps(skipped_orders, ensure_ascii=False),
                    json.dumps(incomplete_codes, ensure_ascii=False),
                    ran_at,
                ),
            )
            return int(cur.lastrowid or 0)

    def list_etf_catchup_runs(self, account: str, limit: int = 50) -> list[dict[str, object]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM etf_catchup_runs WHERE account = ? ORDER BY id DESC LIMIT ?",
                (account, max(1, int(limit))),
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_daily_etf_shares(
        self,
        rows: list[dict[str, object]],
    ) -> int:
        """Upsert primary-market daily ETF share count and net creation/redemption metrics."""
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r["code"]),
                str(r["trade_date"]),
                float(r["shares"]),
                float(r["share_change"]) if r.get("share_change") is not None else None,
                float(r["share_change_pct"]) if r.get("share_change_pct") is not None else None,
                float(r["net_inflow_est"]) if r.get("net_inflow_est") is not None else None,
                str(r.get("source") or "akshare_exchange_scale"),
                str(r.get("updated_at") or now),
            )
            for r in rows
            if r.get("shares") is not None
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO daily_etf_shares
                    (code, trade_date, shares, share_change, share_change_pct, net_inflow_est, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    shares = excluded.shares,
                    share_change = COALESCE(excluded.share_change, daily_etf_shares.share_change),
                    share_change_pct = COALESCE(excluded.share_change_pct, daily_etf_shares.share_change_pct),
                    net_inflow_est = COALESCE(excluded.net_inflow_est, daily_etf_shares.net_inflow_est),
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_daily_etf_shares(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM daily_etf_shares WHERE 1=1"
        params: list[object] = []
        if codes:
            placeholders = ",".join("?" for _ in codes)
            sql += f" AND code IN ({placeholders})"
            params.extend(codes)
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def upsert_daily_etf_iv(
        self,
        rows: list[dict[str, object]],
    ) -> int:
        """Upsert daily ETF/index option implied volatility (QVIX) bars."""
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r["code"]),
                str(r["trade_date"]),
                float(r["iv_open"]) if r.get("iv_open") is not None else None,
                float(r["iv_high"]) if r.get("iv_high") is not None else None,
                float(r["iv_low"]) if r.get("iv_low") is not None else None,
                float(r["iv_close"]),
                str(r.get("source") or "akshare_qvix"),
                str(r.get("updated_at") or now),
            )
            for r in rows
            if r.get("iv_close") is not None
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO daily_etf_iv
                    (code, trade_date, iv_open, iv_high, iv_low, iv_close, source, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    iv_open = COALESCE(excluded.iv_open, daily_etf_iv.iv_open),
                    iv_high = COALESCE(excluded.iv_high, daily_etf_iv.iv_high),
                    iv_low = COALESCE(excluded.iv_low, daily_etf_iv.iv_low),
                    iv_close = excluded.iv_close,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_daily_etf_iv(
        self,
        codes: list[str] | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, object]]:
        sql = "SELECT * FROM daily_etf_iv WHERE 1=1"
        params: list[object] = []
        if codes:
            placeholders = ",".join("?" for _ in codes)
            sql += f" AND code IN ({placeholders})"
            params.extend(codes)
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]
