"""系统元数据、涨跌停规则、数据隔离、版本快照与数据库备份导出仓储。"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

import pandas as pd

from astock_quant.core.time_utils import now_cn, now_cn_iso

logger = logging.getLogger(__name__)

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


def _now_iso() -> str:
    return now_cn_iso()


class OpsBackupRepoMixin:
    """App metadata, limit rules, data quarantine, data versions, snapshots, and backups."""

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
                except (OSError, ValueError, RuntimeError) as exc:
                    logger.warning("Failed to close Parquet writer cleanly: %s", exc)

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
