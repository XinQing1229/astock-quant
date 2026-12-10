"""自选池、日线行情、交易日历、盘中快照与除权除息仓储。"""

from __future__ import annotations

import pandas as pd

from astock_quant.core.time_utils import now_cn_iso, today_cn_str
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    IntradaySnapshot,
    WatchlistItem,
)


def _now_iso() -> str:
    return now_cn_iso()


class MarketBarsRepoMixin:
    """Watchlist, daily bars, trading calendar, intraday snapshots, and corporate actions."""

    def _bump_bars_revision(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES ('bars_revision', '2')
            ON CONFLICT(key) DO UPDATE SET
                value = CAST(COALESCE(CAST(app_meta.value AS INTEGER), 1) + 1 AS TEXT)
            """
        )

    def get_bars_revision(self) -> int:
        val = self.get_meta("bars_revision", "1")
        try:
            return int(val or 1)
        except ValueError:
            return 1

    def upsert_watchlist(self, item: WatchlistItem) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO watchlist (code, name, asset_type, limit_pct, use_market_regime, enabled, notes, benchmark_code, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    asset_type = excluded.asset_type,
                    limit_pct = excluded.limit_pct,
                    use_market_regime = excluded.use_market_regime,
                    enabled = excluded.enabled,
                    notes = excluded.notes,
                    benchmark_code = excluded.benchmark_code,
                    updated_at = excluded.updated_at
                """,
                (
                    item.code,
                    item.name,
                    item.asset_type.value,
                    item.limit_pct,
                    int(item.use_market_regime),
                    int(item.enabled),
                    item.notes,
                    item.benchmark_code,
                    _now_iso(),
                ),
            )

    def list_watchlist(self, enabled_only: bool = True) -> list[WatchlistItem]:
        sql = "SELECT * FROM watchlist"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql).fetchall()
        return [
            WatchlistItem(
                code=r["code"],
                name=r["name"],
                asset_type=AssetType(r["asset_type"]),
                limit_pct=float(r["limit_pct"]),
                use_market_regime=bool(r["use_market_regime"]),
                enabled=bool(r["enabled"]),
                notes=r["notes"],
                benchmark_code=str(r["benchmark_code"]) if "benchmark_code" in r.keys() else "",
            )
            for r in rows
        ]

    def get_watchlist_item(self, code: str) -> WatchlistItem | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM watchlist WHERE code = ?", (code,)).fetchone()
        if not r:
            return None
        return WatchlistItem(
            code=r["code"],
            name=r["name"],
            asset_type=AssetType(r["asset_type"]),
            limit_pct=float(r["limit_pct"]),
            use_market_regime=bool(r["use_market_regime"]),
            enabled=bool(r["enabled"]),
            notes=r["notes"],
            benchmark_code=str(r["benchmark_code"]) if "benchmark_code" in r.keys() else "",
        )

    def upsert_watchlist_batch(self, items: list[WatchlistItem]) -> int:
        if not items:
            return 0
        now = _now_iso()
        rows = [
            (
                item.code,
                item.name,
                item.asset_type.value,
                float(item.limit_pct),
                int(item.use_market_regime),
                int(item.enabled),
                item.notes,
                item.benchmark_code,
                now,
            )
            for item in items
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO watchlist (code, name, asset_type, limit_pct, use_market_regime, enabled, notes, benchmark_code, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name = excluded.name,
                    asset_type = excluded.asset_type,
                    limit_pct = excluded.limit_pct,
                    use_market_regime = excluded.use_market_regime,
                    enabled = excluded.enabled,
                    notes = excluded.notes,
                    benchmark_code = excluded.benchmark_code,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
        return len(rows)

    def remove_watchlist(self, code: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM watchlist WHERE code = ?", (code,))
            return cur.rowcount > 0

    def upsert_bars(self, bars: list[DailyBar], source: str = "") -> int:
        if not bars:
            return 0
        now = _now_iso()
        rows = [
            (
                b.code,
                b.trade_date,
                b.raw_open,
                b.raw_high,
                b.raw_low,
                b.raw_close,
                b.adj_open,
                b.adj_high,
                b.adj_low,
                b.adj_close,
                b.adj_factor,
                b.volume,
                b.amount,
                b.turnover_rate,
                int(b.is_suspended),
                b.source or source,
                now,
            )
            for b in bars
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO daily_bars (
                    code, trade_date,
                    raw_open, raw_high, raw_low, raw_close,
                    adj_open, adj_high, adj_low, adj_close,
                    adj_factor, volume, amount, turnover_rate, is_suspended,
                    source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, trade_date) DO UPDATE SET
                    raw_open = excluded.raw_open,
                    raw_high = excluded.raw_high,
                    raw_low = excluded.raw_low,
                    raw_close = excluded.raw_close,
                    adj_open = excluded.adj_open,
                    adj_high = excluded.adj_high,
                    adj_low = excluded.adj_low,
                    adj_close = excluded.adj_close,
                    adj_factor = excluded.adj_factor,
                    volume = excluded.volume,
                    amount = excluded.amount,
                    turnover_rate = excluded.turnover_rate,
                    is_suspended = excluded.is_suspended,
                    source = CASE
                        WHEN excluded.source != '' THEN excluded.source
                        ELSE daily_bars.source
                    END,
                    updated_at = excluded.updated_at
                """,
                rows,
            )
            self._bump_bars_revision(conn)
        return len(rows)

    def delete_bars(self, code: str) -> None:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM daily_bars WHERE code = ?", (code,))
            if cur.rowcount > 0:
                self._bump_bars_revision(conn)

    def replace_bars(self, code: str, bars: list[DailyBar], source: str = "") -> int:
        """Atomically replace all bars for a symbol within a single write transaction."""
        with self.transaction():
            self.delete_bars(code)
            return self.upsert_bars(bars, source=source)

    def get_latest_bar_date(self, code: str) -> str | None:
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT MAX(trade_date) AS max_dt FROM daily_bars WHERE code = ?",
                (code,),
            ).fetchone()
        return row["max_dt"] if row and row["max_dt"] else None

    def get_latest_bar_dates(self, codes: list[str]) -> dict[str, str]:
        """Batch-query latest trade_date for a list of symbol codes."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, str] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT code, MAX(trade_date) AS max_dt FROM daily_bars WHERE code IN ({placeholders}) GROUP BY code",
                    chunk,
                ).fetchall()
                for r in rows:
                    if r["max_dt"]:
                        out[str(r["code"])] = str(r["max_dt"])
        return out

    def get_bar_date_bounds(self, code: str) -> tuple[str | None, str | None, int]:
        """Return (earliest_trade_date, latest_trade_date, count) for a symbol."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT MIN(trade_date) AS min_dt, MAX(trade_date) AS max_dt, COUNT(*) AS cnt FROM daily_bars WHERE code = ?",
                (code,),
            ).fetchone()
        if not row or int(row["cnt"]) == 0:
            return None, None, 0
        return str(row["min_dt"]), str(row["max_dt"]), int(row["cnt"])

    def get_bars_version(self) -> tuple[int, str]:
        """Return (row_count, max_trade_date) of daily_bars for backward-compatible callers."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(trade_date), '') AS max_dt FROM daily_bars"
            ).fetchone()
        return (int(row["cnt"]), str(row["max_dt"])) if row else (0, "")

    def get_global_bar_date_range(self) -> tuple[str | None, str | None]:
        """Return the earliest and latest dates available across all local daily bars."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT MIN(trade_date) AS min_dt, MAX(trade_date) AS max_dt FROM daily_bars"
            ).fetchone()
        if not row or not row["min_dt"] or not row["max_dt"]:
            return None, None
        return str(row["min_dt"]), str(row["max_dt"])

    def list_bar_codes(self) -> list[str]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT code FROM daily_bars ORDER BY code ASC"
            ).fetchall()
        return [str(r["code"]) for r in rows]

    def get_bars_df(
        self,
        code: str,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> pd.DataFrame:
        sql = "SELECT * FROM daily_bars WHERE code = ?"
        params: list[object] = [code]
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(end_date)
        sql += " ORDER BY trade_date ASC"
        with self._read_conn() as conn:
            df = pd.read_sql_query(sql, conn, params=params)
        if not df.empty:
            df["is_suspended"] = df["is_suspended"].astype(bool)
        return df

    def get_tail_bars_df(
        self,
        code: str,
        limit: int = 5,
        columns: list[str] | tuple[str, ...] | None = None,
    ) -> pd.DataFrame:
        """Fetch only the last `limit` bars ordered ascending by trade_date."""
        n = max(1, int(limit))
        if columns is None:
            col_sql = "*"
        else:
            allowed = set(self._ALL_BAR_COLUMNS)
            sel_cols = [c for c in columns if c in allowed]
            if "code" not in sel_cols:
                sel_cols.insert(0, "code")
            if "trade_date" not in sel_cols:
                sel_cols.insert(1, "trade_date")
            col_sql = ", ".join(sel_cols)
        sql = (
            f"SELECT {col_sql} FROM ("
            f"  SELECT {col_sql} FROM daily_bars WHERE code = ? ORDER BY trade_date DESC LIMIT ?"
            ") sub ORDER BY trade_date ASC"
        )
        with self._read_conn() as conn:
            df = pd.read_sql_query(sql, conn, params=[code, n])
        if not df.empty and "is_suspended" in df.columns:
            df["is_suspended"] = df["is_suspended"].astype(bool)
        return df

    _PRUNED_BAR_COLUMNS: tuple[str, ...] = (
        "code",
        "trade_date",
        "raw_open",
        "raw_high",
        "raw_low",
        "raw_close",
        "adj_open",
        "adj_high",
        "adj_low",
        "adj_close",
        "adj_factor",
        "volume",
        "amount",
        "is_suspended",
    )

    _ALL_BAR_COLUMNS: tuple[str, ...] = (
        "code",
        "trade_date",
        "raw_open",
        "raw_high",
        "raw_low",
        "raw_close",
        "adj_open",
        "adj_high",
        "adj_low",
        "adj_close",
        "adj_factor",
        "volume",
        "amount",
        "turnover_rate",
        "is_suspended",
        "source",
        "updated_at",
    )

    def get_bars_batch_df(
        self,
        codes: list[str],
        start_date: str | None = None,
        end_date: str | None = None,
        columns: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Load bars for multiple symbols in chunked SQL queries with column pruning (D1-5)."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}

        allowed = set(self._ALL_BAR_COLUMNS)
        if columns is None:
            sel_cols = list(self._PRUNED_BAR_COLUMNS)
        else:
            sel_cols = [c for c in columns if c in allowed]
            if "code" not in sel_cols:
                sel_cols.insert(0, "code")
            if "trade_date" not in sel_cols:
                sel_cols.insert(1, "trade_date")
        col_sql = ", ".join(sel_cols)

        frames: list[pd.DataFrame] = []
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                sql = f"SELECT {col_sql} FROM daily_bars WHERE code IN ({placeholders})"
                params: list[object] = list(chunk)
                if start_date:
                    sql += " AND trade_date >= ?"
                    params.append(start_date)
                if end_date:
                    sql += " AND trade_date <= ?"
                    params.append(end_date)
                sql += " ORDER BY code ASC, trade_date ASC"
                part = pd.read_sql_query(sql, conn, params=params)
                if not part.empty:
                    frames.append(part)

        if not frames:
            empty = pd.DataFrame(columns=sel_cols)
            return {c: empty.copy() for c in unique_codes}

        df = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
        empty_tpl = df.iloc[0:0].copy()
        out: dict[str, pd.DataFrame] = {c: empty_tpl.copy() for c in unique_codes}
        if "is_suspended" in df.columns:
            df["is_suspended"] = df["is_suspended"].astype(bool)
        for code_val, grp in df.groupby("code", sort=False):
            out[str(code_val)] = grp.reset_index(drop=True)
        return out

    def get_tail_bars_batch_df(
        self,
        codes: list[str],
        limit: int = 160,
        columns: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, pd.DataFrame]:
        """Batch-load the latest `limit` bars per symbol efficiently for 500-symbol pools."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        n = max(1, int(limit))
        cutoff_date: str | None = None
        probe_window = n + 30

        with self._read_conn() as conn:
            cal_rows = conn.execute(
                "SELECT trade_date FROM trading_calendar WHERE is_open = 1 AND trade_date <= ? ORDER BY trade_date DESC LIMIT ?",
                (today_cn_str(), probe_window),
            ).fetchall()
            if len(cal_rows) >= n:
                cutoff_date = str(cal_rows[-1]["trade_date"])
            else:
                bar_rows = conn.execute(
                    "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT ?",
                    (probe_window,),
                ).fetchall()
                if len(bar_rows) >= n:
                    cutoff_date = str(bar_rows[-1]["trade_date"])

        if cutoff_date is None:
            raw_map = self.get_bars_batch_df(unique_codes, columns=columns)
            return {
                c: (df.tail(n).reset_index(drop=True) if len(df) > n else df)
                for c, df in raw_map.items()
            }

        raw_map = self.get_bars_batch_df(unique_codes, start_date=cutoff_date, columns=columns)
        short_codes = [c for c in unique_codes if len(raw_map.get(c, pd.DataFrame())) < n]
        if short_codes:
            need_full: list[str] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(short_codes), chunk_size):
                    chunk = short_codes[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT code FROM daily_bars WHERE code IN ({placeholders}) AND trade_date < ? GROUP BY code",
                        [*chunk, cutoff_date],
                    ).fetchall()
                    need_full.extend(str(r["code"]) for r in rows if r["code"])
            for c in need_full:
                raw_map[c] = self.get_tail_bars_df(c, limit=n, columns=columns)

        return {
            c: (df.tail(n).reset_index(drop=True) if len(df) > n else df)
            for c, df in raw_map.items()
        }

    def get_latest_prices(self, codes: list[str] | None = None) -> dict[str, float]:
        """Fetch latest raw_close per symbol without loading full history into pandas."""
        if codes is not None:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return {}
            out: dict[str, float] = {}
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    placeholders = ",".join("?" for _ in chunk)
                    sql = f"""
                        SELECT d.code, d.raw_close
                        FROM daily_bars d
                        INNER JOIN (
                            SELECT code, MAX(trade_date) AS max_dt
                            FROM daily_bars
                            WHERE code IN ({placeholders})
                            GROUP BY code
                        ) latest ON d.code = latest.code AND d.trade_date = latest.max_dt
                    """
                    rows = conn.execute(sql, chunk).fetchall()
                    for r in rows:
                        px = float(r["raw_close"])
                        if px > 0:
                            out[str(r["code"])] = px
            return out

        sql = """
            SELECT d.code, d.raw_close
            FROM daily_bars d
            INNER JOIN (
                SELECT code, MAX(trade_date) AS max_dt
                FROM daily_bars
                GROUP BY code
            ) latest ON d.code = latest.code AND d.trade_date = latest.max_dt
        """
        with self._read_conn() as conn:
            rows = conn.execute(sql).fetchall()
        return {str(r["code"]): float(r["raw_close"]) for r in rows if float(r["raw_close"]) > 0}

    def upsert_corporate_actions(
        self,
        actions: list[CorporateAction],
        overwrite_manual: bool = False,
    ) -> int:
        if not actions:
            return 0
        now = _now_iso()
        saved = 0
        with self.transaction() as conn:
            for act in actions:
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
