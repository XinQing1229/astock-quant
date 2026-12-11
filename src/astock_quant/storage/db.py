"""SQLite 持久化入口：连接生命周期、事务与 Schema 初始化，并组合各领域仓储。"""

from __future__ import annotations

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

_VALID_SYNCHRONOUS = {"OFF", "NORMAL", "FULL", "EXTRA"}
_SCHEMA_CACHE_LOCK = threading.Lock()
# Maps resolved db path -> inode (st_dev, st_ino) verified at LATEST_SCHEMA_VERSION.
_VERIFIED_SCHEMAS: dict[str, tuple[int, int]] = {}


def clear_verified_schema_cache(db_path: Path | str | None = None) -> None:
    """Clear in-process schema verification cache (for maintenance restore or tests)."""
    with _SCHEMA_CACHE_LOCK:
        if db_path is None:
            _VERIFIED_SCHEMAS.clear()
        else:
            _VERIFIED_SCHEMAS.pop(str(Path(db_path).resolve()), None)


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
        conn.execute("PRAGMA cache_size=-65536;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        if str(self.db_path) != ":memory:":
            try:
                conn.execute("PRAGMA mmap_size=536870912;")
            except sqlite3.Error:
                pass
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
