"""SQLite 持久化入口：连接生命周期、事务与 Schema 初始化，并组合各领域仓储。"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from astock_quant.core.time_utils import now_cn_iso
from astock_quant.storage.ledger_repo import LedgerRepoMixin
from astock_quant.storage.bars_repo import MarketBarsRepoMixin
from astock_quant.storage.universe_repo import UniverseMetaRepoMixin
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION, apply_migrations
from astock_quant.storage.ops_repo import LEDGER_BACKUP_TABLES, OpsBackupRepoMixin
from astock_quant.storage.signal_repo import (
    _SIGNAL_ZLIB_PREFIX,
    SignalResearchRepoMixin,
    _decode_signal_payload,
    _encode_signal_payload,
)

logger = logging.getLogger(__name__)

_VALID_SYNCHRONOUS = {"OFF", "NORMAL", "FULL", "EXTRA"}
_SCHEMA_CACHE_LOCK = threading.Lock()
# Maps resolved db path -> inode (st_dev, st_ino) verified at LATEST_SCHEMA_VERSION.
_VERIFIED_SCHEMAS: dict[str, tuple[int, int]] = {}
# Maps resolved db path -> monotonically increasing epoch bumped on restore/schema reset.
_READ_CONN_EPOCHS: dict[str, int] = {}


def _get_read_conn_epoch(resolved_path: str) -> int:
    with _SCHEMA_CACHE_LOCK:
        return _READ_CONN_EPOCHS.get(resolved_path, 0)


def clear_verified_schema_cache(db_path: Path | str | None = None) -> None:
    """Clear in-process schema verification cache and bump read-connection epoch (for restore or tests)."""
    with _SCHEMA_CACHE_LOCK:
        if db_path is None:
            _VERIFIED_SCHEMAS.clear()
            for k in list(_READ_CONN_EPOCHS.keys()):
                _READ_CONN_EPOCHS[k] = _READ_CONN_EPOCHS.get(k, 0) + 1
        else:
            key = str(Path(db_path).resolve())
            _VERIFIED_SCHEMAS.pop(key, None)
            _READ_CONN_EPOCHS[key] = _READ_CONN_EPOCHS.get(key, 0) + 1


def _now_iso() -> str:
    return now_cn_iso()


class QuantDB(
    MarketBarsRepoMixin,
    UniverseMetaRepoMixin,
    LedgerRepoMixin,
    SignalResearchRepoMixin,
    OpsBackupRepoMixin,
):
    """SQLite persistence layer for market bars, metadata, dual ledgers, and analytics."""

    def __init__(
        self,
        db_path: Path | str,
        busy_timeout_ms: int = 15000,
        synchronous: str = "NORMAL",
        *,
        pool_read_conns: bool = False,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = max(100, int(busy_timeout_ms))
        sync_upper = str(synchronous or "NORMAL").strip().upper()
        self.synchronous = sync_upper if sync_upper in _VALID_SYNCHRONOUS else "NORMAL"
        self._pool_read_conns = bool(pool_read_conns)
        self._resolved_path = (
            ":memory:" if str(self.db_path) == ":memory:" else str(self.db_path.resolve())
        )
        self._tx_local = threading.local()
        self._read_local = threading.local()
        self._pooled_conns_lock = threading.Lock()
        self._pooled_conns: set[sqlite3.Connection] = set()
        self._pool_epoch = 0
        self._init_schema()

    def _open_raw_connection(
        self,
        isolation_level: str | None = "",
        *,
        check_same_thread: bool = True,
    ) -> sqlite3.Connection:
        timeout_sec = max(5.0, self.busy_timeout_ms / 1000.0)
        conn = sqlite3.connect(
            self.db_path,
            timeout=timeout_sec,
            isolation_level=isolation_level,
            check_same_thread=check_same_thread,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms};")
        conn.execute(f"PRAGMA synchronous={self.synchronous};")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA cache_size=-65536;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        if str(self.db_path) != ":memory:":
            try:
                conn.execute("PRAGMA mmap_size=536870912;")
            except sqlite3.Error:
                pass
        return conn

    def close_thread_read_conn(self) -> None:
        """Close the current thread's cached read-only SQLite connection if open."""
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        if conn is not None:
            with self._pooled_conns_lock:
                self._pooled_conns.discard(conn)
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.debug("Failed to close thread quant.db read connection: %s", exc)
            self._read_local.conn = None
            self._read_local.epoch = (-1, -1)

    def close(self) -> None:
        """Close all pooled read-only connections opened by this QuantDB instance."""
        self.close_thread_read_conn()
        with self._pooled_conns_lock:
            self._pool_epoch += 1
            conns = list(self._pooled_conns)
            self._pooled_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.debug("Failed to close pooled quant.db read connection: %s", exc)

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
        """Read-only connection; reuses active tx conn or (when enabled) thread-local pooled read conn."""
        active: sqlite3.Connection | None = getattr(self._tx_local, "conn", None)
        if active is not None:
            yield active
            return

        if not self._pool_read_conns or self._resolved_path == ":memory:":
            conn = self._open_raw_connection(isolation_level=None)
            try:
                conn.execute("PRAGMA query_only=ON;")
                yield conn
            finally:
                conn.close()
            return

        with self._pooled_conns_lock:
            local_epoch = self._pool_epoch
        cur_epoch = (_get_read_conn_epoch(self._resolved_path), local_epoch)
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        cached_epoch = getattr(self._read_local, "epoch", (-1, -1))
        if conn is None or cached_epoch != cur_epoch:
            if conn is not None:
                with self._pooled_conns_lock:
                    self._pooled_conns.discard(conn)
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            # Pooled connections are confined to one thread via threading.local() during
            # active use; check_same_thread=False allows close() to reclaim them on teardown.
            conn = self._open_raw_connection(isolation_level=None, check_same_thread=False)
            conn.execute("PRAGMA query_only=ON;")
            with self._pooled_conns_lock:
                local_epoch = self._pool_epoch
                self._pooled_conns.add(conn)
            self._read_local.conn = conn
            self._read_local.epoch = (_get_read_conn_epoch(self._resolved_path), local_epoch)

        try:
            yield conn
        except sqlite3.Error:
            self.close_thread_read_conn()
            raise

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        """Legacy compatibility wrapper routed through BEGIN IMMEDIATE transaction() to prevent deferred write upgrades."""
        with self.transaction() as conn:
            yield conn

    def _init_schema(self) -> None:
        resolved = self._resolved_path
        if resolved == ":memory:":
            return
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
                _READ_CONN_EPOCHS[resolved] = _READ_CONN_EPOCHS.get(resolved, 0) + 1

    def get_schema_version(self) -> int:
        with self._read_conn() as conn:
            row = conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def analyze(self, analysis_limit: int = 400) -> int:
        """Refresh sqlite_stat1 statistics using bounded PRAGMA analysis_limit + ANALYZE."""
        limit = max(100, int(analysis_limit))
        conn = self._open_raw_connection(isolation_level=None)
        try:
            conn.execute(f"PRAGMA analysis_limit={limit};")
            conn.execute("ANALYZE;")
            stat_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
            ).fetchone()
            if not stat_exists:
                return 0
            row = conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()
            return int(row[0]) if row else 0
        finally:
            conn.close()
