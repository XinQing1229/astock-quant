from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Iterator

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.time_utils import now_cn, now_cn_iso, today_cn, today_cn_str
from astock_quant.models import (
    AssetType,
    CashFlowRecord,
    CorporateAction,
    DailyBar,
    ExperimentRecord,
    InstrumentMeta,
    IntradaySnapshot,
    OrderConfirmationRecord,
    OrderSide,
    Position,
    SecurityStatusRecord,
    StopLossCooldown,
    SyncState,
    TradeRecord,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION, apply_migrations

_VALID_SYNCHRONOUS = {"OFF", "NORMAL", "FULL", "EXTRA"}
_SCHEMA_CACHE_LOCK = threading.Lock()
# Maps resolved db path -> inode (st_dev, st_ino) verified at LATEST_SCHEMA_VERSION.
_VERIFIED_SCHEMAS: dict[str, tuple[int, int]] = {}
_SIGNAL_ZLIB_PREFIX = "zlib:"
LEDGER_BACKUP_TABLES: tuple[str, ...] = (
    "accounts",
    "positions",
    "trades",
    "cash_flows",
    "nav_history",
    "watchlist",
    "applied_corporate_actions",
    "stop_loss_cooldowns",
    "app_meta",
    "config_releases",
    "release_audit_log",
    "config_drafts",
    "order_confirmations",
)


def clear_verified_schema_cache(db_path: Path | str | None = None) -> None:
    """Clear in-process schema verification cache (for maintenance restore or tests)."""
    with _SCHEMA_CACHE_LOCK:
        if db_path is None:
            _VERIFIED_SCHEMAS.clear()
        else:
            _VERIFIED_SCHEMAS.pop(str(Path(db_path).resolve()), None)


def _now_iso() -> str:
    return now_cn_iso()


def _encode_signal_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _SIGNAL_ZLIB_PREFIX + base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")


def _decode_signal_payload(raw_text: str) -> dict:
    if raw_text.startswith(_SIGNAL_ZLIB_PREFIX):
        compressed = base64.b64decode(raw_text[len(_SIGNAL_ZLIB_PREFIX) :].encode("ascii"))
        return json.loads(zlib.decompress(compressed).decode("utf-8"))
    return json.loads(raw_text)


class QuantDB:
    """SQLite persistence layer for market bars, metadata, dual ledgers, and analytics."""

    def __init__(
        self,
        db_path: Path | str,
        busy_timeout_ms: int = 15000,
        synchronous: str = "NORMAL",
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = max(100, int(busy_timeout_ms))
        sync_upper = str(synchronous or "NORMAL").strip().upper()
        self.synchronous = sync_upper if sync_upper in _VALID_SYNCHRONOUS else "NORMAL"
        self._tx_local = threading.local()
        self._init_schema()

    def _open_raw_connection(self, isolation_level: str | None = "") -> sqlite3.Connection:
        timeout_sec = max(5.0, self.busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(
            self.db_path,
            timeout=timeout_sec,
            isolation_level=isolation_level,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
        conn.execute(f"PRAGMA synchronous={self.synchronous};")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Reentrant write transaction (BEGIN IMMEDIATE on outer scope, SAVEPOINT on nested)."""
        depth = getattr(self._tx_local, "depth", 0)
        existing: sqlite3.Connection | None = getattr(self._tx_local, "conn", None)
        if depth > 0 and existing is not None:
            sp_name = f"sp_{depth}"
            existing.execute(f"SAVEPOINT {sp_name};")
            self._tx_local.depth = depth + 1
            try:
                yield existing
            except Exception:
                existing.execute(f"ROLLBACK TO SAVEPOINT {sp_name};")
                existing.execute(f"RELEASE SAVEPOINT {sp_name};")
                raise
            else:
                existing.execute(f"RELEASE SAVEPOINT {sp_name};")
            finally:
                self._tx_local.depth = depth
            return

        conn = self._open_raw_connection(isolation_level=None)
        max_retries = 4
        for attempt in range(max_retries + 1):
            try:
                conn.execute("BEGIN IMMEDIATE;")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < max_retries:
                    time.sleep(0.05 * (2**attempt))
                    continue
                conn.close()
                raise
        self._tx_local.conn = conn
        self._tx_local.depth = 1
        try:
            yield conn
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._tx_local.conn = None
            self._tx_local.depth = 0
            conn.close()

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        """Read-only connection; reuses active self._tx_local.conn inside transaction() to guarantee read-your-own-writes."""
        active: sqlite3.Connection | None = getattr(self._tx_local, "conn", None)
        if active is not None:
            yield active
            return

        conn = self._open_raw_connection(isolation_level=None)
        try:
            conn.execute("PRAGMA query_only=ON;")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """Legacy compatibility wrapper routed through BEGIN IMMEDIATE transaction() to prevent deferred write upgrades."""
        with self.transaction() as conn:
            yield conn

    def _init_schema(self) -> None:
        resolved = str(self.db_path.resolve())
        with _SCHEMA_CACHE_LOCK:
            if self.db_path.exists():
                st = self.db_path.stat()
                sig = (int(st.st_dev), int(st.st_ino))
                if _VERIFIED_SCHEMAS.get(resolved) == sig:
                    return

            conn = self._open_raw_connection(isolation_level=None)
            try:
                conn.execute("PRAGMA journal_mode=WAL;")
                version = apply_migrations(conn, db_path=self.db_path)
            finally:
                conn.close()

            if version >= LATEST_SCHEMA_VERSION and self.db_path.exists():
                st = self.db_path.stat()
                _VERIFIED_SCHEMAS[resolved] = (int(st.st_dev), int(st.st_ino))

    def get_schema_version(self) -> int:
        with self._read_conn() as conn:
            row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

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

    # ---------- Watchlist ----------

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

    # ---------- Daily Bars ----------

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

    # ---------- Accounts & Dual Ledgers ----------

    def ensure_account(
        self,
        account: str,
        label: str,
        initial_capital: float,
        fees: FeeConfig,
    ) -> None:
        now = _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO accounts (account, label, initial_capital, cash, total_shares, fees_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account,
                    label,
                    float(initial_capital),
                    float(initial_capital),
                    float(initial_capital),
                    fees.model_dump_json(),
                    now,
                    now,
                ),
            )

    def get_account(self, account: str) -> dict | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM accounts WHERE account = ?", (account,)).fetchone()
        if not r:
            return None
        return {
            "account": r["account"],
            "label": r["label"],
            "initial_capital": float(r["initial_capital"]),
            "cash": float(r["cash"]),
            "total_shares": float(r["total_shares"]),
            "fees": FeeConfig.model_validate_json(r["fees_json"]),
            "created_at": r["created_at"],
            "updated_at": r["updated_at"],
        }

    def list_accounts(self) -> list[dict]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM accounts ORDER BY account ASC").fetchall()
        return [
            {
                "account": r["account"],
                "label": r["label"],
                "initial_capital": float(r["initial_capital"]),
                "cash": float(r["cash"]),
                "total_shares": float(r["total_shares"]),
                "fees": FeeConfig.model_validate_json(r["fees_json"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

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

    # ---------- Positions ----------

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

    # ---------- Trades ----------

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

    # ---------- NAV & Daily Signals ----------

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

    def save_signal_report(
        self,
        account: str,
        trade_date: str,
        mode: str,
        payload: dict,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> None:
        prof = profile_name if profile_name is not None else str(payload.get("profile_name", ""))
        raw_rid = release_id if release_id is not None else payload.get("release_id")
        rid = int(raw_rid) if raw_rid is not None else 0
        encoded = _encode_signal_payload(payload)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO daily_signals (account, trade_date, mode, profile_name, release_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, trade_date, mode, profile_name, release_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (account, trade_date, mode, prof, rid, encoded, _now_iso()),
            )

    def get_latest_signal_report(
        self,
        account: str,
        mode: str | None = None,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        sql = "SELECT payload_json FROM daily_signals WHERE account = ?"
        params: list[object] = [account]
        if mode is not None:
            sql += " AND mode = ?"
            params.append(mode)
        if profile_name is not None:
            sql += " AND profile_name = ?"
            params.append(profile_name)
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY trade_date DESC, created_at DESC LIMIT 1"

        with self._read_conn() as conn:
            r = conn.execute(sql, params).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    def get_signal_report_for_date(
        self,
        account: str,
        trade_date: str,
        mode: str,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        """Fetch saved signal report for a specific account, trade_date, mode, and optional release_id."""
        sql = "SELECT payload_json FROM daily_signals WHERE account = ? AND trade_date = ? AND mode = ?"
        params: list[object] = [account, trade_date, mode]
        if profile_name is not None:
            sql += " AND profile_name = ?"
            params.append(profile_name)
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY created_at DESC LIMIT 1"

        with self._read_conn() as conn:
            r = conn.execute(sql, params).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    def get_previous_signal_report(
        self,
        account: str,
        before_date: str,
        mode: str = "review",
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        """Fetch the latest saved signal report strictly before `before_date`."""
        with self._read_conn() as conn:
            r = None
            if profile_name is not None and release_id is not None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? AND profile_name = ? AND release_id = ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date, profile_name, int(release_id)),
                ).fetchone()
            if r is None and profile_name is not None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? AND profile_name = ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date, profile_name),
                ).fetchone()
            if r is None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date),
                ).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    # ---------- Order Confirmations (P0 Partial Fill & Cross-Release Tracking) ----------

    @staticmethod
    def _row_to_order_confirmation(r: sqlite3.Row) -> OrderConfirmationRecord:
        return OrderConfirmationRecord(
            account=str(r["account"]),
            trade_date=str(r["trade_date"]),
            release_id=int(r["release_id"]),
            code=str(r["code"]),
            side=OrderSide(str(r["side"])),
            suggested_shares=int(r["suggested_shares"]),
            confirmed_shares=int(r["confirmed_shares"]),
            remaining_shares=int(r["remaining_shares"]),
            status=str(r["status"]),
            trade_ids=[int(x) for x in json.loads(r["trade_ids_json"] or "[]")],
            updated_at=str(r["updated_at"]),
        )

    def upsert_order_confirmation(self, rec: OrderConfirmationRecord) -> None:
        now = rec.updated_at or _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO order_confirmations (
                    account, trade_date, release_id, code, side,
                    suggested_shares, confirmed_shares, remaining_shares,
                    status, trade_ids_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, trade_date, release_id, code, side) DO UPDATE SET
                    suggested_shares = excluded.suggested_shares,
                    confirmed_shares = excluded.confirmed_shares,
                    remaining_shares = excluded.remaining_shares,
                    status = excluded.status,
                    trade_ids_json = excluded.trade_ids_json,
                    updated_at = excluded.updated_at
                """,
                (
                    rec.account,
                    rec.trade_date,
                    int(rec.release_id),
                    rec.code,
                    rec.side.value,
                    int(rec.suggested_shares),
                    int(rec.confirmed_shares),
                    int(rec.remaining_shares),
                    rec.status,
                    json.dumps([int(x) for x in rec.trade_ids]),
                    now,
                ),
            )

    def get_order_confirmation(
        self,
        account: str,
        trade_date: str,
        release_id: int,
        code: str,
        side: OrderSide | str,
    ) -> OrderConfirmationRecord | None:
        side_val = side.value if isinstance(side, OrderSide) else str(side).upper()
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM order_confirmations
                WHERE account = ? AND trade_date = ? AND release_id = ? AND code = ? AND side = ?
                """,
                (account, trade_date, int(release_id), code, side_val),
            ).fetchone()
        return self._row_to_order_confirmation(row) if row else None

    def list_order_confirmations(
        self,
        account: str,
        trade_date: str,
        release_id: int | None = None,
    ) -> list[OrderConfirmationRecord]:
        sql = "SELECT * FROM order_confirmations WHERE account = ? AND trade_date = ?"
        params: list[object] = [account, trade_date]
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY release_id DESC, code ASC, side ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_order_confirmation(r) for r in rows]

    def mark_order_confirmations_superseded(
        self,
        account: str,
        trade_date: str,
        active_release_id: int,
    ) -> int:
        """Mark unfinalized order_confirmations from other releases on the same trade_date as superseded."""
        now = _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE order_confirmations
                SET status = 'superseded', updated_at = ?
                WHERE account = ?
                  AND trade_date = ?
                  AND release_id != ?
                  AND status IN ('pending', 'partial')
                """,
                (now, account, trade_date, int(active_release_id)),
            )
            return int(cur.rowcount or 0)

    def prune_old_signal_reports(
        self,
        keep_days: int = 90,
        reference_date: str | None = None,
    ) -> int:
        """Delete daily_signals rows strictly older than `keep_days` from `reference_date` (R0-10)."""
        days = max(1, int(keep_days))
        try:
            ref_d = date.fromisoformat(str(reference_date)[:10]) if reference_date else today_cn()
        except ValueError:
            ref_d = today_cn()
        cutoff_date = (ref_d - timedelta(days=days)).isoformat()
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM daily_signals WHERE trade_date < ?",
                (cutoff_date,),
            )
            return int(cur.rowcount)

    # ---------- Corporate Actions & App Meta ----------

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

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._read_conn() as conn:
            row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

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

    # ---------- Cash Flows & Stop-Loss Cooldowns ----------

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

    # ---------- Trading Calendar ----------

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

    # ---------- Instruments ----------

    @staticmethod
    def _row_to_instrument(r: sqlite3.Row) -> InstrumentMeta:
        keys = r.keys()
        return InstrumentMeta(
            code=r["code"],
            name=r["name"],
            asset_type=AssetType(r["asset_type"]),
            exchange=r["exchange"],
            board=r["board"],
            limit_pct=float(r["limit_pct"]),
            price_tick=float(r["price_tick"]),
            is_st=bool(r["is_st"]),
            list_date=r["list_date"],
            delist_date=r["delist_date"],
            industry=r["industry"],
            benchmark_code=r["benchmark_code"],
            float_mv=float(r["float_mv"]) if "float_mv" in keys and r["float_mv"] is not None else 0.0,
            fundamental_risk=bool(r["fundamental_risk"]) if "fundamental_risk" in keys else False,
            fundamental_risk_reason=str(r["fundamental_risk_reason"]) if "fundamental_risk_reason" in keys and r["fundamental_risk_reason"] is not None else "",
            updated_at=r["updated_at"],
        )

    def upsert_instrument(
        self,
        meta: InstrumentMeta,
        overwrite_manual_fields: bool = False,
    ) -> None:
        now = _now_iso()
        with self.transaction() as conn:
            if overwrite_manual_fields:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        code, name, asset_type, exchange, board, limit_pct, price_tick,
                        is_st, list_date, delist_date, industry, benchmark_code,
                        float_mv, fundamental_risk, fundamental_risk_reason, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = excluded.name,
                        asset_type = excluded.asset_type,
                        exchange = excluded.exchange,
                        board = excluded.board,
                        limit_pct = excluded.limit_pct,
                        price_tick = excluded.price_tick,
                        is_st = excluded.is_st,
                        list_date = excluded.list_date,
                        delist_date = excluded.delist_date,
                        industry = excluded.industry,
                        benchmark_code = excluded.benchmark_code,
                        float_mv = excluded.float_mv,
                        fundamental_risk = excluded.fundamental_risk,
                        fundamental_risk_reason = excluded.fundamental_risk_reason,
                        updated_at = excluded.updated_at
                    """,
                    (
                        meta.code,
                        meta.name,
                        meta.asset_type.value,
                        meta.exchange,
                        meta.board,
                        float(meta.limit_pct),
                        float(meta.price_tick),
                        int(meta.is_st),
                        meta.list_date,
                        meta.delist_date,
                        meta.industry,
                        meta.benchmark_code,
                        float(meta.float_mv),
                        int(meta.fundamental_risk),
                        meta.fundamental_risk_reason,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        code, name, asset_type, exchange, board, limit_pct, price_tick,
                        is_st, list_date, delist_date, industry, benchmark_code,
                        float_mv, fundamental_risk, fundamental_risk_reason, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = CASE WHEN excluded.name != '' AND excluded.name != excluded.code THEN excluded.name ELSE instruments.name END,
                        asset_type = excluded.asset_type,
                        exchange = CASE WHEN excluded.exchange != '' THEN excluded.exchange ELSE instruments.exchange END,
                        board = CASE WHEN excluded.board != '' THEN excluded.board ELSE instruments.board END,
                        limit_pct = excluded.limit_pct,
                        price_tick = excluded.price_tick,
                        is_st = excluded.is_st,
                        list_date = CASE WHEN excluded.list_date != '' THEN excluded.list_date ELSE instruments.list_date END,
                        delist_date = CASE WHEN excluded.delist_date != '' THEN excluded.delist_date ELSE instruments.delist_date END,
                        industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE instruments.industry END,
                        benchmark_code = CASE WHEN excluded.benchmark_code != '' THEN excluded.benchmark_code ELSE instruments.benchmark_code END,
                        float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE instruments.float_mv END,
                        fundamental_risk = excluded.fundamental_risk,
                        fundamental_risk_reason = CASE WHEN excluded.fundamental_risk != 0 OR excluded.fundamental_risk_reason != '' THEN excluded.fundamental_risk_reason ELSE instruments.fundamental_risk_reason END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        meta.code,
                        meta.name,
                        meta.asset_type.value,
                        meta.exchange,
                        meta.board,
                        float(meta.limit_pct),
                        float(meta.price_tick),
                        int(meta.is_st),
                        meta.list_date,
                        meta.delist_date,
                        meta.industry,
                        meta.benchmark_code,
                        float(meta.float_mv),
                        int(meta.fundamental_risk),
                        meta.fundamental_risk_reason,
                        now,
                    ),
                )

    def upsert_instruments_batch(
        self,
        metas: list[InstrumentMeta],
        overwrite_manual_fields: bool = False,
    ) -> int:
        if not metas:
            return 0
        now = _now_iso()
        rows = [
            (
                meta.code,
                meta.name,
                meta.asset_type.value,
                meta.exchange,
                meta.board,
                float(meta.limit_pct),
                float(meta.price_tick),
                int(meta.is_st),
                meta.list_date,
                meta.delist_date,
                meta.industry,
                meta.benchmark_code,
                float(meta.float_mv),
                int(meta.fundamental_risk),
                meta.fundamental_risk_reason,
                now,
            )
            for meta in metas
        ]
        sql = (
            """
            INSERT INTO instruments (
                code, name, asset_type, exchange, board, limit_pct, price_tick,
                is_st, list_date, delist_date, industry, benchmark_code,
                float_mv, fundamental_risk, fundamental_risk_reason, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                asset_type = excluded.asset_type,
                exchange = excluded.exchange,
                board = excluded.board,
                limit_pct = excluded.limit_pct,
                price_tick = excluded.price_tick,
                is_st = excluded.is_st,
                list_date = excluded.list_date,
                delist_date = excluded.delist_date,
                industry = excluded.industry,
                benchmark_code = excluded.benchmark_code,
                float_mv = excluded.float_mv,
                fundamental_risk = excluded.fundamental_risk,
                fundamental_risk_reason = excluded.fundamental_risk_reason,
                updated_at = excluded.updated_at
            """
            if overwrite_manual_fields
            else """
            INSERT INTO instruments (
                code, name, asset_type, exchange, board, limit_pct, price_tick,
                is_st, list_date, delist_date, industry, benchmark_code,
                float_mv, fundamental_risk, fundamental_risk_reason, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name != '' AND excluded.name != excluded.code THEN excluded.name ELSE instruments.name END,
                asset_type = excluded.asset_type,
                exchange = CASE WHEN excluded.exchange != '' THEN excluded.exchange ELSE instruments.exchange END,
                board = CASE WHEN excluded.board != '' THEN excluded.board ELSE instruments.board END,
                limit_pct = excluded.limit_pct,
                price_tick = excluded.price_tick,
                is_st = CASE WHEN excluded.is_st != 0 THEN excluded.is_st ELSE instruments.is_st END,
                list_date = CASE WHEN excluded.list_date != '' THEN excluded.list_date ELSE instruments.list_date END,
                delist_date = CASE WHEN excluded.delist_date != '' THEN excluded.delist_date ELSE instruments.delist_date END,
                industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE instruments.industry END,
                benchmark_code = CASE WHEN excluded.benchmark_code != '' THEN excluded.benchmark_code ELSE instruments.benchmark_code END,
                float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE instruments.float_mv END,
                fundamental_risk = excluded.fundamental_risk,
                fundamental_risk_reason = CASE WHEN excluded.fundamental_risk != 0 OR excluded.fundamental_risk_reason != '' THEN excluded.fundamental_risk_reason ELSE instruments.fundamental_risk_reason END,
                updated_at = excluded.updated_at
            """
        )
        with self.transaction() as conn:
            conn.executemany(sql, rows)
        return len(rows)

    def get_instruments_batch(self, codes: list[str]) -> dict[str, InstrumentMeta]:
        """Batch-load InstrumentMeta rows keyed by code."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, InstrumentMeta] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM instruments WHERE code IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    meta = self._row_to_instrument(r)
                    out[meta.code] = meta
        return out

    def get_instrument(self, code: str) -> InstrumentMeta | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM instruments WHERE code = ?", (code,)).fetchone()
        if not r:
            return None
        return self._row_to_instrument(r)

    def list_instruments(self) -> list[InstrumentMeta]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM instruments ORDER BY code ASC").fetchall()
        return [self._row_to_instrument(r) for r in rows]

    # ---------- Universe Snapshots (Point-in-Time) ----------

    def upsert_universe_snapshots(self, rows: list[UniverseSnapshotRow]) -> int:
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                r.as_of_date,
                r.universe_name,
                r.code,
                float(r.float_mv),
                str(r.float_mv_status or ("ok" if float(r.float_mv) > 0 else "data_missing")),
                int(r.is_st),
                int(r.fundamental_risk),
                r.industry,
                r.updated_at or now,
            )
            for r in rows
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO universe_snapshots (
                    as_of_date, universe_name, code, float_mv, float_mv_status, is_st,
                    fundamental_risk, industry, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(as_of_date, universe_name, code) DO UPDATE SET
                    float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE universe_snapshots.float_mv END,
                    float_mv_status = CASE
                        WHEN excluded.float_mv > 0 THEN 'ok'
                        WHEN universe_snapshots.float_mv > 0 THEN universe_snapshots.float_mv_status
                        ELSE excluded.float_mv_status
                    END,
                    is_st = excluded.is_st,
                    fundamental_risk = excluded.fundamental_risk,
                    industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE universe_snapshots.industry END,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_universe_snapshot_dates(self, universe_name: str | None = None) -> list[str]:
        with self._read_conn() as conn:
            if universe_name:
                rows = conn.execute(
                    "SELECT DISTINCT as_of_date FROM universe_snapshots WHERE universe_name = ? ORDER BY as_of_date ASC",
                    (universe_name,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT as_of_date FROM universe_snapshots ORDER BY as_of_date ASC"
                ).fetchall()
        return [str(r["as_of_date"]) for r in rows]

    @staticmethod
    def _row_to_universe_snapshot(r: sqlite3.Row) -> UniverseSnapshotRow:
        keys = r.keys()
        mv = float(r["float_mv"])
        mv_status = (
            str(r["float_mv_status"])
            if "float_mv_status" in keys and r["float_mv_status"]
            else ("ok" if mv > 0 else "data_missing")
        )
        return UniverseSnapshotRow(
            as_of_date=str(r["as_of_date"]),
            universe_name=str(r["universe_name"]),
            code=str(r["code"]),
            float_mv=mv,
            float_mv_status=mv_status,
            is_st=bool(r["is_st"]),
            fundamental_risk=bool(r["fundamental_risk"]),
            industry=str(r["industry"]),
            updated_at=str(r["updated_at"]),
        )

    def get_universe_snapshot(
        self,
        universe_name: str,
        as_of_date: str | None = None,
    ) -> list[UniverseSnapshotRow]:
        """Return latest snapshot on or before `as_of_date` for `universe_name`."""
        with self._read_conn() as conn:
            if as_of_date:
                dt_row = conn.execute(
                    "SELECT MAX(as_of_date) AS dt FROM universe_snapshots WHERE universe_name = ? AND as_of_date <= ?",
                    (universe_name, as_of_date),
                ).fetchone()
            else:
                dt_row = conn.execute(
                    "SELECT MAX(as_of_date) AS dt FROM universe_snapshots WHERE universe_name = ?",
                    (universe_name,),
                ).fetchone()
            if not dt_row or not dt_row["dt"]:
                return []
            target_dt = str(dt_row["dt"])
            rows = conn.execute(
                "SELECT * FROM universe_snapshots WHERE universe_name = ? AND as_of_date = ? ORDER BY code ASC",
                (universe_name, target_dt),
            ).fetchall()
        return [self._row_to_universe_snapshot(r) for r in rows]

    def list_universe_snapshots_range(
        self,
        universe_name: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, dict[str, UniverseSnapshotRow]]:
        """Load all snapshots grouped as {as_of_date: {code: row}} ordered by date."""
        sql = "SELECT * FROM universe_snapshots WHERE 1=1"
        params: list[object] = []
        if universe_name:
            sql += " AND universe_name = ?"
            params.append(universe_name)
        if end_date:
            sql += " AND as_of_date <= ?"
            params.append(end_date)
        sql += " ORDER BY as_of_date ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: dict[str, dict[str, UniverseSnapshotRow]] = {}
        for r in rows:
            item = self._row_to_universe_snapshot(r)
            out.setdefault(item.as_of_date, {})[item.code] = item
        return out

    # ---------- Security Status History (R1-1 PIT ST/Delist) ----------

    def upsert_security_status_history(self, records: list[SecurityStatusRecord]) -> int:
        """Upsert PIT security status transitions (ST / DELISTED / NORMAL)."""
        if not records:
            return 0
        now = _now_iso()
        payload = [
            (
                r.code,
                str(r.status_type or "NORMAL").upper(),
                r.effective_from,
                r.effective_to or "9999-12-31",
                r.detail or "",
                r.source or "system",
                r.updated_at or now,
            )
            for r in records
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO security_status_history (
                    code, status_type, effective_from, effective_to, detail, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, status_type, effective_from) DO UPDATE SET
                    effective_to = excluded.effective_to,
                    detail = CASE WHEN excluded.detail != '' THEN excluded.detail ELSE security_status_history.detail END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_security_status_history(
        self,
        code: str | None = None,
        as_of_date: str | None = None,
    ) -> list[SecurityStatusRecord]:
        sql = "SELECT * FROM security_status_history WHERE 1=1"
        params: list[object] = []
        if code:
            sql += " AND code = ?"
            params.append(code)
        if as_of_date:
            sql += " AND effective_from <= ? AND effective_to >= ?"
            params.extend([as_of_date, as_of_date])
        sql += " ORDER BY code ASC, effective_from ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            SecurityStatusRecord(
                code=str(r["code"]),
                status_type=str(r["status_type"]),
                effective_from=str(r["effective_from"]),
                effective_to=str(r["effective_to"]),
                detail=str(r["detail"]),
                source=str(r["source"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    def get_security_status_as_of(self, code: str, as_of_date: str) -> SecurityStatusRecord | None:
        """Return latest active SecurityStatusRecord for `code` on `as_of_date`, or None."""
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM security_status_history
                WHERE code = ? AND effective_from <= ? AND effective_to >= ?
                ORDER BY effective_from DESC, updated_at DESC
                LIMIT 1
                """,
                (code, as_of_date, as_of_date),
            ).fetchone()
        if not row:
            return None
        return SecurityStatusRecord(
            code=str(row["code"]),
            status_type=str(row["status_type"]),
            effective_from=str(row["effective_from"]),
            effective_to=str(row["effective_to"]),
            detail=str(row["detail"]),
            source=str(row["source"]),
            updated_at=str(row["updated_at"]),
        )

    # ---------- Sync State ----------

    @staticmethod
    def _row_to_sync_state(r: sqlite3.Row) -> SyncState:
        keys = r.keys()
        return SyncState(
            code=r["code"],
            asset_type=AssetType(r["asset_type"]),
            last_source=r["last_source"],
            earliest_trade_date=r["earliest_trade_date"],
            last_trade_date=r["last_trade_date"],
            bar_count=int(r["bar_count"]),
            status=r["status"],
            last_error=r["last_error"],
            last_synced_at=r["last_synced_at"],
            ca_checked_date=str(r["ca_checked_date"]) if "ca_checked_date" in keys and r["ca_checked_date"] else "",
        )

    def upsert_sync_state(self, state: SyncState) -> None:
        synced_at = state.last_synced_at or _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    code, asset_type, last_source, earliest_trade_date, last_trade_date,
                    bar_count, status, last_error, last_synced_at, ca_checked_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    asset_type = excluded.asset_type,
                    last_source = CASE
                        WHEN excluded.last_source != '' THEN excluded.last_source
                        ELSE sync_state.last_source
                    END,
                    earliest_trade_date = CASE
                        WHEN excluded.earliest_trade_date != '' THEN excluded.earliest_trade_date
                        ELSE sync_state.earliest_trade_date
                    END,
                    last_trade_date = CASE
                        WHEN excluded.last_trade_date != '' THEN excluded.last_trade_date
                        ELSE sync_state.last_trade_date
                    END,
                    bar_count = CASE
                        WHEN excluded.bar_count > 0 THEN excluded.bar_count
                        ELSE sync_state.bar_count
                    END,
                    status = excluded.status,
                    last_error = excluded.last_error,
                    last_synced_at = excluded.last_synced_at,
                    ca_checked_date = CASE
                        WHEN excluded.ca_checked_date != '' THEN excluded.ca_checked_date
                        ELSE sync_state.ca_checked_date
                    END
                """,
                (
                    state.code,
                    state.asset_type.value,
                    state.last_source,
                    state.earliest_trade_date,
                    state.last_trade_date,
                    int(state.bar_count),
                    state.status,
                    state.last_error,
                    synced_at,
                    state.ca_checked_date,
                ),
            )

    def get_ca_checked_date(self, code: str) -> str | None:
        """Read per-symbol corporate-action check date from sync_state (fallback to legacy app_meta)."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT ca_checked_date FROM sync_state WHERE code = ?",
                (code,),
            ).fetchone()
            if row and row["ca_checked_date"]:
                return str(row["ca_checked_date"])
            meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (f"ca_checked:{code}",),
            ).fetchone()
        return str(meta_row["value"]) if meta_row and meta_row["value"] else None

    def set_ca_checked_date(self, code: str, checked_date: str) -> None:
        """Persist per-symbol corporate-action check date into sync_state (R1-5)."""
        now = _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE sync_state SET ca_checked_date = ? WHERE code = ?",
                (str(checked_date), code),
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT INTO sync_state (
                        code, asset_type, last_source, earliest_trade_date, last_trade_date,
                        bar_count, status, last_error, last_synced_at, ca_checked_date
                    )
                    VALUES (?, 'stock', '', '', '', 0, 'pending', '', ?, ?)
                    ON CONFLICT(code) DO UPDATE SET ca_checked_date = excluded.ca_checked_date
                    """,
                    (code, now, str(checked_date)),
                )

    def get_sync_states_batch(self, codes: list[str]) -> dict[str, SyncState]:
        """Batch-load SyncState rows keyed by code."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, SyncState] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM sync_state WHERE code IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    st = self._row_to_sync_state(r)
                    out[st.code] = st
        return out

    def get_sync_state(self, code: str) -> SyncState | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM sync_state WHERE code = ?", (code,)).fetchone()
        if not r:
            return None
        return self._row_to_sync_state(r)

    def list_sync_states(self) -> list[SyncState]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM sync_state ORDER BY code ASC").fetchall()
        return [self._row_to_sync_state(r) for r in rows]

    # ---------- Intraday Snapshots ----------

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

    # ---------- Research Experiments ----------

    def save_experiment(self, exp: ExperimentRecord) -> ExperimentRecord:
        run_at = exp.run_at or _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO research_experiments (
                    run_at, tag, scoring_mode, profile_name, fill_mode,
                    start_date, end_date, split_type, params_json, metrics_json,
                    dsr, trial_count, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_at,
                    exp.tag,
                    exp.scoring_mode,
                    exp.profile_name,
                    exp.fill_mode,
                    exp.start_date,
                    exp.end_date,
                    exp.split_type,
                    json.dumps(exp.params, ensure_ascii=False),
                    json.dumps(exp.metrics, ensure_ascii=False),
                    exp.dsr,
                    int(max(1, exp.trial_count)),
                    exp.notes,
                ),
            )
            exp_id = int(cur.lastrowid)
        return exp.model_copy(update={"id": exp_id, "run_at": run_at})

    def list_experiments(
        self,
        limit: int = 50,
        split_type: str | None = None,
        dataset_hash: str | None = None,
    ) -> list[ExperimentRecord]:
        sql = "SELECT * FROM research_experiments WHERE 1=1"
        params: list[object] = []
        if split_type:
            sql += " AND split_type = ?"
            params.append(split_type)
        if dataset_hash:
            sql += " AND json_extract(params_json, '$.data_version.dataset_hash') = ?"
            params.append(str(dataset_hash))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[ExperimentRecord] = []
        for r in rows:
            out.append(
                ExperimentRecord(
                    id=int(r["id"]),
                    run_at=str(r["run_at"]),
                    tag=str(r["tag"]),
                    scoring_mode=str(r["scoring_mode"]),
                    profile_name=str(r["profile_name"]),
                    fill_mode=str(r["fill_mode"]),
                    start_date=str(r["start_date"]),
                    end_date=str(r["end_date"]),
                    split_type=str(r["split_type"]),
                    params=json.loads(r["params_json"]) if r["params_json"] else {},
                    metrics=json.loads(r["metrics_json"]) if r["metrics_json"] else {},
                    dsr=float(r["dsr"]) if r["dsr"] is not None else None,
                    trial_count=int(r["trial_count"]),
                    notes=str(r["notes"]),
                )
            )
        return out

    def count_experiments(
        self,
        *,
        dataset_hash: str | None = None,
        split_type: str | None = None,
    ) -> int:
        sql = "SELECT COUNT(*) AS cnt FROM research_experiments WHERE 1=1"
        params: list[object] = []
        if split_type:
            sql += " AND split_type = ?"
            params.append(split_type)
        if dataset_hash:
            sql += " AND json_extract(params_json, '$.data_version.dataset_hash') = ?"
            params.append(str(dataset_hash))
        with self._read_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["cnt"]) if row else 0

    def delete_experiment(self, exp_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM research_experiments WHERE id = ?", (int(exp_id),))
            return cur.rowcount > 0

    # ---------- Backup, Export & Diagnostics ----------

    # ---------- D1-2 / D1-3 / D1-4: Limit Rules, Quarantine & Data Versions ----------

    def list_limit_rules(self) -> list[dict[str, object]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT board, effective_from, effective_to, is_st, limit_pct, note FROM limit_rules ORDER BY board ASC, effective_from ASC, is_st ASC"
            ).fetchall()
        return [
            {
                "board": str(r["board"]),
                "effective_from": str(r["effective_from"]),
                "effective_to": str(r["effective_to"]),
                "is_st": bool(r["is_st"]),
                "limit_pct": float(r["limit_pct"]),
                "note": str(r["note"]),
            }
            for r in rows
        ]

    def insert_quarantine_rows(self, rows: list[dict[str, object]]) -> int:
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r.get("quarantined_at") or now),
                str(r.get("code") or ""),
                str(r.get("trade_date") or ""),
                str(r.get("category") or "unknown"),
                str(r.get("reason") or ""),
                str(r.get("source") or ""),
                json.dumps(r.get("payload") or {}, ensure_ascii=False),
            )
            for r in rows
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO data_quarantine (
                    quarantined_at, code, trade_date, category, reason, source, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                payload,
            )
        return len(payload)

    def list_quarantine_rows(self, limit: int = 100) -> list[dict[str, object]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM data_quarantine ORDER BY id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "id": int(r["id"]),
                "quarantined_at": str(r["quarantined_at"]),
                "code": str(r["code"]),
                "trade_date": str(r["trade_date"]),
                "category": str(r["category"]),
                "reason": str(r["reason"]),
                "source": str(r["source"]),
                "payload": json.loads(r["payload_json"]) if r["payload_json"] else {},
            }
            for r in rows
        ]

    def count_quarantine_rows(self) -> int:
        with self._read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM data_quarantine").fetchone()
        return int(row["cnt"]) if row else 0

    def compute_current_data_version(self) -> dict[str, object]:
        """Compute deterministic dataset_hash and lineage metadata over bars, CA, calendar, and snapshots (D1-4)."""
        with self._read_conn() as conn:
            bars_row = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(MAX(trade_date), '') AS max_dt FROM daily_bars"
            ).fetchone()
            ca_cnt = int(conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()[0])
            cal_max = str(
                conn.execute("SELECT COALESCE(MAX(trade_date), '') FROM trading_calendar WHERE is_open = 1").fetchone()[0]
                or ""
            )
            snap_max = str(
                conn.execute("SELECT COALESCE(MAX(as_of_date), '') FROM universe_snapshots").fetchone()[0]
                or ""
            )
        bars_rev = self.get_bars_revision()
        adj_method = self.get_meta("adj_method", "legacy_hfq") or "legacy_hfq"
        bars_cnt = int(bars_row["cnt"]) if bars_row else 0
        bars_max_dt = str(bars_row["max_dt"]) if bars_row else ""
        fingerprint_obj = {
            "bars_revision": bars_rev,
            "bars_count": bars_cnt,
            "bars_max_date": bars_max_dt,
            "ca_count": ca_cnt,
            "calendar_max_date": cal_max,
            "universe_snapshot_date": snap_max,
            "adj_method": adj_method,
        }
        digest = hashlib.sha256(
            json.dumps(fingerprint_obj, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:16]
        return {
            **fingerprint_obj,
            "dataset_hash": digest,
        }

    def save_data_version(self, extra_manifest: dict[str, object] | None = None) -> dict[str, object]:
        ver = self.compute_current_data_version()
        now = _now_iso()
        manifest = {**ver, **(extra_manifest or {})}
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO data_versions (
                    created_at, bars_revision, bars_count, bars_max_date,
                    ca_count, calendar_max_date, universe_snapshot_date,
                    adj_method, dataset_hash, manifest_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now,
                    int(ver["bars_revision"]),
                    int(ver["bars_count"]),
                    str(ver["bars_max_date"]),
                    int(ver["ca_count"]),
                    str(ver["calendar_max_date"]),
                    str(ver["universe_snapshot_date"]),
                    str(ver["adj_method"]),
                    str(ver["dataset_hash"]),
                    json.dumps(manifest, ensure_ascii=False),
                ),
            )
            ver_id = int(cur.lastrowid)
        return {**ver, "version_id": ver_id, "created_at": now}

    def list_data_versions(self, limit: int = 20) -> list[dict[str, object]]:
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM data_versions ORDER BY version_id DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            {
                "version_id": int(r["version_id"]),
                "created_at": str(r["created_at"]),
                "bars_revision": int(r["bars_revision"]),
                "bars_count": int(r["bars_count"]),
                "bars_max_date": str(r["bars_max_date"]),
                "ca_count": int(r["ca_count"]),
                "calendar_max_date": str(r["calendar_max_date"]),
                "universe_snapshot_date": str(r["universe_snapshot_date"]),
                "adj_method": str(r["adj_method"]),
                "dataset_hash": str(r["dataset_hash"]),
            }
            for r in rows
        ]

    def _stream_export_bars(
        self,
        sql: str,
        params: list[object],
        out_dir: Path,
        *,
        per_symbol: bool = False,
        chunksize: int = 50_000,
    ) -> tuple[dict[str, str], int, str]:
        """Stream-export daily_bars in chunks to bound peak memory (R1-5)."""
        out_dir.mkdir(parents=True, exist_ok=True)
        use_parquet = True
        pa = None
        pq = None
        try:
            import pyarrow as _pa
            import pyarrow.parquet as _pq

            pa = _pa
            pq = _pq
        except ImportError:
            use_parquet = False

        ext = "parquet" if use_parquet else "csv"
        written: dict[str, str] = {}
        total_rows = 0
        csize = max(1_000, int(chunksize))

        pq_writers: dict[str, object] = {}
        csv_initialized: set[str] = set()
        single_key = "daily_bars"
        single_path = out_dir / f"daily_bars.{ext}"

        def _append_chunk(key: str, target: Path, frame: pd.DataFrame) -> None:
            if use_parquet and pa is not None and pq is not None:
                table = pa.Table.from_pandas(frame, preserve_index=False)
                writer = pq_writers.get(key)
                if writer is None:
                    writer = pq.ParquetWriter(target, table.schema, compression="snappy")
                    pq_writers[key] = writer
                writer.write_table(table)  # type: ignore[union-attr]
            else:
                first_write = key not in csv_initialized
                frame.to_csv(
                    target,
                    mode="w" if first_write else "a",
                    header=first_write,
                    index=False,
                )
                csv_initialized.add(key)
            written[key] = str(target)

        try:
            with self._read_conn() as conn:
                for chunk in pd.read_sql_query(sql, conn, params=params, chunksize=csize):
                    if chunk.empty:
                        continue
                    if "is_suspended" in chunk.columns:
                        chunk["is_suspended"] = chunk["is_suspended"].astype(bool)
                    total_rows += len(chunk)
                    if per_symbol:
                        for code_val, grp in chunk.groupby("code", sort=False):
                            key = str(code_val)
                            _append_chunk(key, out_dir / f"{key}.{ext}", grp.reset_index(drop=True))
                    else:
                        _append_chunk(single_key, single_path, chunk.reset_index(drop=True))
        finally:
            for writer in pq_writers.values():
                try:
                    writer.close()  # type: ignore[union-attr]
                except Exception:
                    pass

        if total_rows == 0 and not per_symbol:
            empty_df = pd.DataFrame(columns=list(self._ALL_BAR_COLUMNS))
            if use_parquet:
                empty_df.to_parquet(single_path, index=False, compression="snappy")
            else:
                empty_df.to_csv(single_path, index=False)
            written[single_key] = str(single_path)

        return written, total_rows, ext

    def export_data_snapshot(
        self,
        dest_dir: Path | str,
        *,
        as_of_date: str | None = None,
        codes: list[str] | None = None,
        per_symbol: bool = False,
        chunksize: int = 50_000,
    ) -> dict[str, object]:
        """Export a reproducible point-in-time Parquet/CSV snapshot plus manifest.json (D1-4 / R1-5)."""
        out_dir = Path(dest_dir)
        sql = "SELECT * FROM daily_bars WHERE 1=1"
        params: list[object] = []
        if as_of_date:
            sql += " AND trade_date <= ?"
            params.append(str(as_of_date)[:10])
        if codes:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            placeholders = ",".join("?" for _ in unique_codes)
            sql += f" AND code IN ({placeholders})"
            params.extend(unique_codes)
        sql += " ORDER BY code ASC, trade_date ASC"

        written, total_rows, ext = self._stream_export_bars(
            sql,
            params,
            out_dir,
            per_symbol=per_symbol,
            chunksize=chunksize,
        )

        ver = self.save_data_version(
            {
                "as_of_date": as_of_date or "",
                "exported_rows": total_rows,
                "format": ext,
                "files": written,
            }
        )
        manifest_path = out_dir / "manifest.json"
        manifest_payload = {
            **ver,
            "as_of_date": as_of_date or ver["bars_max_date"],
            "exported_rows": total_rows,
            "format": ext,
            "files": written,
        }
        manifest_path.write_text(
            json.dumps(manifest_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        return {
            **manifest_payload,
            "manifest_path": str(manifest_path),
        }

    def get_table_stats(self) -> dict[str, int]:
        tables = (
            "watchlist",
            "daily_bars",
            "corporate_actions",
            "trading_calendar",
            "instruments",
            "sync_state",
            "intraday_snapshots",
            "accounts",
            "positions",
            "trades",
            "nav_history",
            "cash_flows",
            "stop_loss_cooldowns",
            "daily_signals",
            "applied_corporate_actions",
            "research_experiments",
            "universe_snapshots",
            "security_status_history",
            "limit_rules",
            "data_quarantine",
            "data_versions",
            "config_releases",
            "release_audit_log",
            "config_drafts",
            "order_confirmations",
        )
        stats: dict[str, int] = {}
        with self._read_conn() as conn:
            for tbl in tables:
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
                stats[tbl] = int(row["cnt"]) if row else 0
        return stats

    def backup_to(self, dest_path: Path | str) -> Path:
        """Create a consistent online snapshot using SQLite's native backup API."""
        target = Path(dest_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.resolve() == self.db_path.resolve():
            raise ValueError("Backup destination cannot be the active database path.")

        src_conn = self._open_raw_connection(isolation_level=None)
        dst_conn = sqlite3.connect(target)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()
        return target

    def create_rolling_backup(
        self,
        backup_dir: Path | str,
        keep_count: int = 7,
        prefix: str = "quant",
    ) -> Path:
        """Write a timestamped backup and prune older backups beyond `keep_count`."""
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = now_cn().strftime("%Y%m%d_%H%M%S_%f")
        dest = bdir / f"{prefix}_{stamp}.db"
        self.backup_to(dest)

        keep = max(1, int(keep_count))
        pattern = f"{prefix}_*.db"
        existing = sorted(
            bdir.glob(pattern),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in existing[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest

    def create_ledger_backup(
        self,
        backup_dir: Path | str,
        keep_count: int = 7,
        prefix: str = "ledger",
    ) -> Path:
        """Write a lightweight SQLite backup containing only core ledger/config tables (R0-10)."""
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = now_cn().strftime("%Y%m%d_%H%M%S_%f")
        dest = bdir / f"{prefix}_{stamp}.db"

        src_conn = self._open_raw_connection(isolation_level=None)
        dst_conn = sqlite3.connect(dest)
        try:
            ver_row = src_conn.execute("PRAGMA user_version").fetchone()
            if ver_row is not None:
                dst_conn.execute(f"PRAGMA user_version = {int(ver_row[0])}")
            for tbl in LEDGER_BACKUP_TABLES:
                ddl_row = src_conn.execute(
                    "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                    (tbl,),
                ).fetchone()
                if ddl_row is None or not ddl_row["sql"]:
                    continue
                dst_conn.execute(str(ddl_row["sql"]))
                cur = src_conn.execute(f"SELECT * FROM {tbl}")
                rows = cur.fetchall()
                if rows:
                    col_count = len(cur.description or [])
                    placeholders = ",".join("?" for _ in range(col_count))
                    dst_conn.executemany(
                        f"INSERT INTO {tbl} VALUES ({placeholders})",
                        [tuple(r) for r in rows],
                    )
            dst_conn.commit()
        finally:
            dst_conn.close()
            src_conn.close()

        keep = max(1, int(keep_count))
        pattern = f"{prefix}_*.db"
        existing = sorted(
            bdir.glob(pattern),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in existing[keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return dest

    def export_bars_to_parquet(
        self,
        dest_dir: Path | str,
        codes: list[str] | None = None,
        per_symbol: bool = False,
        chunksize: int = 50_000,
    ) -> dict[str, str]:
        """Stream-export daily_bars to Parquet (falling back to CSV if pyarrow is unavailable)."""
        out_dir = Path(dest_dir)
        sql = "SELECT * FROM daily_bars"
        params: list[object] = []
        if codes:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            placeholders = ",".join("?" for _ in unique_codes)
            sql += f" WHERE code IN ({placeholders})"
            params.extend(unique_codes)
        sql += " ORDER BY code ASC, trade_date ASC"

        written, _total_rows, _ext = self._stream_export_bars(
            sql,
            params,
            out_dir,
            per_symbol=per_symbol,
            chunksize=chunksize,
        )
        return written
