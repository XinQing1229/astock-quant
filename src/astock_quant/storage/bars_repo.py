"""自选池、日线行情、交易日历、盘中快照与除权除息仓储。"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from pathlib import Path

import pandas as pd

from astock_quant.core.time_utils import now_cn_iso, today_cn_str
from astock_quant.models import (
    AssetType,
    DailyBar,
    WatchlistItem,
)
from astock_quant.storage.market_aux_repo import MarketAuxRepoMixin

logger = logging.getLogger(__name__)

_SIDECAR_BUILD_LOCK = threading.Lock()
_SIDECAR_MIN_DB_BYTES = 5_000_000
_SIDECAR_MIN_CODES = 50


def cleanup_bars_sidecars(db_path: Path | str) -> int:
    """Remove all Parquet sidecar files associated with `db_path` (e.g. after DB restore)."""
    target_db = Path(db_path)
    cache_dir = target_db.parent / "cache"
    if not cache_dir.is_dir():
        return 0
    prefix = f"{target_db.stem}_bars_rev_"
    removed = 0
    with _SIDECAR_BUILD_LOCK:
        for old in cache_dir.glob(f"{prefix}*.parquet"):
            try:
                old.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def _now_iso() -> str:
    return now_cn_iso()


class MarketBarsRepoMixin(MarketAuxRepoMixin):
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

    def list_recent_bar_trade_dates(self, limit: int = 1) -> list[str]:
        """Return up to `limit` most recent distinct trade dates in `daily_bars` (newest first)."""
        lim = int(limit)
        if lim <= 0:
            return []
        with self._read_conn() as conn:
            rows = conn.execute(
                "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT ?",
                (lim,),
            ).fetchall()
        return [str(r["trade_date"]) for r in rows]

    def list_present_bar_codes(self, codes: list[str]) -> list[str]:
        """Return subset of `codes` that currently have at least one row in `daily_bars`."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return []
        found: set[str] = set()
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT DISTINCT code FROM daily_bars WHERE code IN ({placeholders})",
                    chunk,
                ).fetchall()
                found.update(str(r["code"]) for r in rows)
        return [c for c in unique_codes if c in found]

    def get_bar_raw_closes_map(self, codes: list[str]) -> dict[str, dict[str, float]]:
        """Return `{code: {trade_date: raw_close}}` for positive `raw_close` bars of `codes`."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, dict[str, float]] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT code, trade_date, raw_close FROM daily_bars WHERE code IN ({placeholders}) AND raw_close > 0",
                    chunk,
                ).fetchall()
                for r in rows:
                    out.setdefault(str(r["code"]), {})[str(r["trade_date"])] = float(
                        r["raw_close"]
                    )
        return out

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

    def _sidecar_parquet_path(self, rev: int) -> Path:
        return self.db_path.parent / "cache" / f"{self.db_path.stem}_bars_rev_{rev}.parquet"

    def _can_use_bars_sidecar(self, sel_cols: list[str], n_codes: int) -> bool:
        if n_codes < _SIDECAR_MIN_CODES:
            return False
        if getattr(self._tx_local, "depth", 0) > 0:
            return False
        if not set(sel_cols).issubset(self._PRUNED_BAR_COLUMNS):
            return False
        try:
            if str(self.db_path) == ":memory:" or not self.db_path.exists():
                return False
            return self.db_path.stat().st_size >= _SIDECAR_MIN_DB_BYTES
        except OSError:
            return False

    def _ensure_bars_sidecar(self, rev: int) -> Path | None:
        target = self._sidecar_parquet_path(rev)
        if target.exists():
            return target
        with _SIDECAR_BUILD_LOCK:
            if target.exists():
                return target
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                pruned_sql = ", ".join(self._PRUNED_BAR_COLUMNS)
                with self._read_conn() as conn:
                    full_df = pd.read_sql_query(f"SELECT {pruned_sql} FROM daily_bars", conn)
                if full_df.empty:
                    return None
                if "is_suspended" in full_df.columns:
                    full_df["is_suspended"] = full_df["is_suspended"].astype(bool)
                full_df = full_df.sort_values(["trade_date", "code"], kind="mergesort")
                tmp_path = target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
                full_df.to_parquet(
                    tmp_path,
                    index=False,
                    engine="pyarrow",
                    compression="snappy",
                    row_group_size=200_000,
                )
                os.replace(tmp_path, target)
                # Clean up stale revision sidecars for this DB
                prefix = f"{self.db_path.stem}_bars_rev_"
                for old in target.parent.glob(f"{prefix}*.parquet"):
                    if old.name != target.name:
                        try:
                            old.unlink()
                        except OSError:
                            pass
                return target
            except Exception:
                return None

    def _read_bars_from_sidecar(
        self,
        sidecar_path: Path,
        unique_codes: list[str],
        sel_cols: list[str],
        start_date: str | None,
        end_date: str | None,
    ) -> dict[str, pd.DataFrame] | None:
        try:
            filters: list[tuple[str, str, object]] = []
            if start_date:
                filters.append(("trade_date", ">=", str(start_date)))
            if end_date:
                filters.append(("trade_date", "<=", str(end_date)))
            df = pd.read_parquet(
                sidecar_path,
                columns=sel_cols,
                engine="pyarrow",
                filters=filters if filters else None,
            )
            if df.empty:
                empty = pd.DataFrame(columns=sel_cols)
                return {c: empty.copy() for c in unique_codes}
            code_set = set(unique_codes)
            df = df[df["code"].isin(code_set)]
            if df.empty:
                empty = pd.DataFrame(columns=sel_cols)
                return {c: empty.copy() for c in unique_codes}
            if "is_suspended" in df.columns:
                df["is_suspended"] = df["is_suspended"].astype(bool)
            # Sidecar is sorted by (trade_date, code), so within each code trade_date is already ascending.
            empty_tpl = df.iloc[0:0].copy()
            out: dict[str, pd.DataFrame] = {c: empty_tpl.copy() for c in unique_codes}
            for code_val, grp in df.groupby("code", sort=False):
                g = grp.reset_index(drop=True)
                g.attrs["_bars_sorted_unique"] = True
                out[str(code_val)] = g
            return out
        except Exception:
            return None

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

        if self._can_use_bars_sidecar(sel_cols, len(unique_codes)):
            rev = self.get_bars_revision()
            sidecar = self._ensure_bars_sidecar(rev)
            if sidecar is not None:
                cached = self._read_bars_from_sidecar(
                    sidecar, unique_codes, sel_cols, start_date, end_date
                )
                if cached is not None:
                    return cached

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
            g = grp.reset_index(drop=True)
            g.attrs["_bars_sorted_unique"] = True
            out[str(code_val)] = g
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
            if need_full:
                if columns is None:
                    sel_cols = list(self._PRUNED_BAR_COLUMNS)
                else:
                    allowed = set(self._ALL_BAR_COLUMNS)
                    sel_cols = [c for c in columns if c in allowed]
                    if "code" not in sel_cols:
                        sel_cols.insert(0, "code")
                    if "trade_date" not in sel_cols:
                        sel_cols.insert(1, "trade_date")
                col_sql = ", ".join(sel_cols)
                frames: list[pd.DataFrame] = []
                with self._read_conn() as conn:
                    for i in range(0, len(need_full), chunk_size):
                        chunk = need_full[i : i + chunk_size]
                        placeholders = ",".join("?" for _ in chunk)
                        sql = (
                            f"SELECT {col_sql} FROM ("
                            f"  SELECT {col_sql}, ROW_NUMBER() OVER (PARTITION BY code ORDER BY trade_date DESC) AS rn "
                            f"  FROM daily_bars WHERE code IN ({placeholders})"
                            f") sub WHERE rn <= ? ORDER BY code ASC, trade_date ASC"
                        )
                        part = pd.read_sql_query(sql, conn, params=[*chunk, n])
                        if not part.empty:
                            frames.append(part)
                if frames:
                    df_full = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
                    if "is_suspended" in df_full.columns:
                        df_full["is_suspended"] = df_full["is_suspended"].astype(bool)
                    for code_val, grp in df_full.groupby("code", sort=False):
                        raw_map[str(code_val)] = grp.reset_index(drop=True)

        return {
            c: (df.tail(n).reset_index(drop=True) if len(df) > n else df)
            for c, df in raw_map.items()
        }

    def warm_bars_sidecar_async(self) -> bool:
        """Trigger background Parquet sidecar rebuild when DB qualifies, avoiding request-thread stalls."""
        try:
            if str(self.db_path) == ":memory:" or not self.db_path.exists():
                return False
            if self.db_path.stat().st_size < _SIDECAR_MIN_DB_BYTES:
                return False
            rev = self.get_bars_revision()
            if self._sidecar_parquet_path(rev).exists():
                return False
        except OSError:
            return False

        def _bg_build() -> None:
            try:
                self._ensure_bars_sidecar(rev)
            except Exception as exc:
                logger.warning("Background bars sidecar build failed (rev=%s): %s", rev, exc)

        threading.Thread(target=_bg_build, name="bars-sidecar-warm", daemon=True).start()
        return True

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
