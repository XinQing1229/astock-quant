from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from astock_quant.jobs.registry import DEFAULT_JOB_LOCK_CLASS, get_default_lock_class
from astock_quant.models import AsyncJobRecord, JobLockClass, JobStatus
from astock_quant.storage.maintenance import pid_is_alive
from astock_quant.core.time_utils import CN_TZ, now_cn, now_cn_iso

logger = logging.getLogger(__name__)
_OPS_INIT_LOCK = threading.Lock()
_INITIALIZED_OPS_DBS: set[Path] = set()

_OPS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS async_jobs (
    job_id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    lock_class TEXT NOT NULL,
    dedupe_key TEXT,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    progress_pct INTEGER NOT NULL DEFAULT 0,
    stage TEXT NOT NULL DEFAULT '',
    result_ref_json TEXT,
    error_message TEXT NOT NULL DEFAULT '',
    worker_pid INTEGER,
    heartbeat_at TEXT,
    not_before TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_async_jobs_status_created
ON async_jobs(status, not_before, created_at);

CREATE INDEX IF NOT EXISTS idx_async_jobs_dedupe
ON async_jobs(dedupe_key, status, finished_at);

CREATE TABLE IF NOT EXISTS maintenance_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    in_maintenance INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);
"""


def is_in_trading_yield_window(dt: datetime | None = None) -> bool:
    """Return True during A-share pre-close critical window (Mon-Fri 14:25 <= t < 15:05 CN)."""
    cur = dt.astimezone(CN_TZ) if (dt is not None and dt.tzinfo is not None) else (dt or now_cn())
    if cur.weekday() >= 5:
        return False
    hm = (cur.hour, cur.minute)
    return (14, 25) <= hm < (15, 5)


def next_post_window_iso(dt: datetime | None = None) -> str:
    """Return ISO timestamp for 15:05:00+08:00 on the same day as `dt`."""
    cur = dt.astimezone(CN_TZ) if (dt is not None and dt.tzinfo is not None) else (dt or now_cn())
    target = cur.replace(hour=15, minute=5, second=0, microsecond=0)
    if target.tzinfo is None:
        target = target.replace(tzinfo=CN_TZ)
    return target.isoformat()


class JobQueue:
    """SQLite-backed async job queue stored in an isolated `ops.db`."""

    def __init__(
        self,
        ops_db_path: Path | str,
        *,
        busy_timeout_ms: int = 10000,
        pool_read_conns: bool = False,
    ) -> None:
        self.ops_db_path = Path(ops_db_path)
        self.ops_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.busy_timeout_ms = max(1000, int(busy_timeout_ms))
        self._pool_read_conns = bool(pool_read_conns)
        self._read_local = threading.local()
        self._pooled_conns_lock = threading.Lock()
        self._pooled_conns: set[sqlite3.Connection] = set()
        self._pool_epoch = 0
        resolved = self.ops_db_path.resolve()
        with _OPS_INIT_LOCK:
            if resolved not in _INITIALIZED_OPS_DBS or not self.ops_db_path.exists():
                self._init_schema()
                _INITIALIZED_OPS_DBS.add(resolved)

    def _current_file_sig(self) -> tuple[int, int] | None:
        try:
            st = self.ops_db_path.stat()
            return (int(st.st_dev), int(st.st_ino))
        except OSError:
            return None

    def _open_read_connection(self, *, check_same_thread: bool = True) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.ops_db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=check_same_thread,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
        conn.execute("PRAGMA query_only = ON")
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
                logger.debug("Failed to close thread ops.db read connection: %s", exc)
            self._read_local.conn = None
            self._read_local.sig = None
            self._read_local.epoch = -1

    def close(self) -> None:
        """Close all pooled read-only connections opened by this JobQueue instance."""
        self.close_thread_read_conn()
        with self._pooled_conns_lock:
            self._pool_epoch += 1
            conns = list(self._pooled_conns)
            self._pooled_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except sqlite3.Error as exc:
                logger.debug("Failed to close pooled ops.db read connection: %s", exc)

    @contextmanager
    def _read_conn(self) -> Iterator[sqlite3.Connection]:
        """Read-only connection; uses thread-local pool with inode & close-epoch check when enabled."""
        if not self._pool_read_conns:
            conn = self._open_read_connection()
            try:
                yield conn
            finally:
                conn.close()
            return

        cur_sig = self._current_file_sig()
        with self._pooled_conns_lock:
            cur_epoch = self._pool_epoch
        conn: sqlite3.Connection | None = getattr(self._read_local, "conn", None)
        cached_sig: tuple[int, int] | None = getattr(self._read_local, "sig", None)
        cached_epoch: int = getattr(self._read_local, "epoch", -1)
        if conn is None or cached_epoch != cur_epoch or (cur_sig is not None and cached_sig != cur_sig):
            if conn is not None:
                self.close_thread_read_conn()
            # Pooled connections are confined to one thread via threading.local() during
            # active use; check_same_thread=False allows close() to reclaim them on teardown.
            conn = self._open_read_connection(check_same_thread=False)
            with self._pooled_conns_lock:
                cur_epoch = self._pool_epoch
                self._pooled_conns.add(conn)
            self._read_local.conn = conn
            self._read_local.sig = self._current_file_sig()
            self._read_local.epoch = cur_epoch
        try:
            yield conn
        except sqlite3.Error:
            self.close_thread_read_conn()
            raise

    @contextmanager
    def _connect(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            str(self.ops_db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            conn.execute("PRAGMA synchronous = NORMAL")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")
        except Exception:
            if write and conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        init_conn = sqlite3.connect(
            str(self.ops_db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            init_conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms}")
            init_conn.execute("PRAGMA journal_mode = WAL")
            init_conn.execute("PRAGMA synchronous = NORMAL")
        finally:
            init_conn.close()
        with self._connect(write=True) as conn:
            for stmt in _OPS_SCHEMA_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
            conn.execute(
                """
                INSERT OR IGNORE INTO maintenance_state (id, in_maintenance, reason, updated_at)
                VALUES (1, 0, '', ?)
                """,
                (now_cn_iso(),),
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> AsyncJobRecord:
        return AsyncJobRecord(
            job_id=str(row["job_id"]),
            job_type=str(row["job_type"]),
            lock_class=JobLockClass(str(row["lock_class"])),
            dedupe_key=row["dedupe_key"],
            status=JobStatus(str(row["status"])),
            payload=json.loads(row["payload_json"]) if row["payload_json"] else {},
            progress_pct=int(row["progress_pct"]),
            stage=str(row["stage"] or ""),
            result_ref=json.loads(row["result_ref_json"]) if row["result_ref_json"] else None,
            error_message=str(row["error_message"] or ""),
            worker_pid=int(row["worker_pid"]) if row["worker_pid"] is not None else None,
            heartbeat_at=row["heartbeat_at"],
            not_before=row["not_before"],
            created_at=str(row["created_at"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    def enqueue(
        self,
        job_type: str,
        payload: dict[str, Any] | None = None,
        *,
        lock_class: JobLockClass | None = None,
        dedupe_key: str | None = None,
        cooldown_sec: float = 30.0,
        not_before: str | None = None,
        now_dt: datetime | None = None,
    ) -> tuple[AsyncJobRecord, bool]:
        """Enqueue a job with active-job deduplication and post-completion cooldown."""
        eff_lock = lock_class or get_default_lock_class(job_type)
        eff_dedupe = (dedupe_key or "").strip() or None
        cur_dt = now_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cur_iso = cur_dt.isoformat()

        with self._connect(write=True) as conn:
            if eff_dedupe is not None:
                active_row = conn.execute(
                    """
                    SELECT * FROM async_jobs
                    WHERE dedupe_key = ? AND status IN ('queued', 'running')
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (eff_dedupe,),
                ).fetchone()
                if active_row is not None:
                    return self._row_to_record(active_row), False

                if cooldown_sec > 0:
                    recent_row = conn.execute(
                        """
                        SELECT * FROM async_jobs
                        WHERE dedupe_key = ? AND status = 'succeeded' AND finished_at IS NOT NULL
                        ORDER BY finished_at DESC LIMIT 1
                        """,
                        (eff_dedupe,),
                    ).fetchone()
                    if recent_row is not None:
                        try:
                            fin_dt = datetime.fromisoformat(str(recent_row["finished_at"]))
                            if fin_dt.tzinfo is None:
                                fin_dt = fin_dt.replace(tzinfo=CN_TZ)
                            if (cur_dt - fin_dt).total_seconds() < float(cooldown_sec):
                                return self._row_to_record(recent_row), False
                        except ValueError:
                            pass

            job_id = uuid.uuid4().hex
            conn.execute(
                """
                INSERT INTO async_jobs (
                    job_id, job_type, lock_class, dedupe_key, status,
                    payload_json, progress_pct, stage, result_ref_json,
                    error_message, worker_pid, heartbeat_at, not_before,
                    created_at, started_at, finished_at
                ) VALUES (?, ?, ?, ?, 'queued', ?, 0, 'queued', NULL, '', NULL, NULL, ?, ?, NULL, NULL)
                """,
                (
                    job_id,
                    str(job_type),
                    eff_lock.value,
                    eff_dedupe,
                    json.dumps(payload or {}, ensure_ascii=False),
                    not_before,
                    cur_iso,
                ),
            )
            row = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_record(row), True

    def get_job(self, job_id: str) -> AsyncJobRecord | None:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: JobStatus | str | None = None,
        statuses: tuple[JobStatus | str, ...] | list[JobStatus | str] | None = None,
        job_type: str | None = None,
        limit: int = 50,
    ) -> list[AsyncJobRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            st_val = status.value if isinstance(status, JobStatus) else str(status)
            clauses.append("status = ?")
            params.append(st_val)
        if statuses is not None:
            st_vals = [s.value if isinstance(s, JobStatus) else str(s) for s in statuses]
            if not st_vals:
                return []
            placeholders = ", ".join("?" for _ in st_vals)
            clauses.append(f"status IN ({placeholders})")
            params.extend(st_vals)
        if job_type is not None:
            clauses.append("job_type = ?")
            params.append(str(job_type))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM async_jobs {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_record(r) for r in rows]

    def claim_next_job(
        self,
        worker_pid: int,
        *,
        lock_classes: list[JobLockClass] | None = None,
        now_dt: datetime | None = None,
    ) -> AsyncJobRecord | None:
        cur_dt = now_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cur_iso = cur_dt.isoformat()

        with self._connect(write=True) as conn:
            # Enforce serial execution for DATA_WRITE and exclusive execution for MAINTENANCE_EXCLUSIVE
            running_rows = conn.execute(
                "SELECT lock_class FROM async_jobs WHERE status = 'running'"
            ).fetchall()
            running_classes = {str(r["lock_class"]) for r in running_rows}
            if JobLockClass.MAINTENANCE_EXCLUSIVE.value in running_classes:
                return None

            allowed = (
                [lc.value for lc in lock_classes]
                if lock_classes
                else [lc.value for lc in JobLockClass]
            )
            if JobLockClass.DATA_WRITE.value in running_classes:
                allowed = [lc for lc in allowed if lc != JobLockClass.DATA_WRITE.value]
            if running_classes:
                allowed = [lc for lc in allowed if lc != JobLockClass.MAINTENANCE_EXCLUSIVE.value]
            if not allowed:
                return None

            placeholders = ",".join("?" for _ in allowed)
            row = conn.execute(
                f"""
                SELECT * FROM async_jobs
                WHERE status = 'queued'
                  AND lock_class IN ({placeholders})
                  AND (not_before IS NULL OR not_before <= ?)
                ORDER BY CASE WHEN job_type = 'preclose_refresh' THEN 0 ELSE 1 END, created_at ASC
                LIMIT 1
                """,
                (*allowed, cur_iso),
            ).fetchone()
            if row is None:
                return None

            conn.execute(
                """
                UPDATE async_jobs
                SET status = 'running',
                    worker_pid = ?,
                    started_at = COALESCE(started_at, ?),
                    heartbeat_at = ?,
                    stage = 'running'
                WHERE job_id = ? AND status = 'queued'
                """,
                (int(worker_pid), cur_iso, cur_iso, str(row["job_id"])),
            )
            updated = conn.execute(
                "SELECT * FROM async_jobs WHERE job_id = ?", (str(row["job_id"]),)
            ).fetchone()
            return self._row_to_record(updated)

    def update_progress(self, job_id: str, progress_pct: int, stage: str = "") -> None:
        pct = max(0, min(100, int(progress_pct)))
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE async_jobs
                SET progress_pct = ?, stage = ?, heartbeat_at = ?
                WHERE job_id = ? AND status = 'running'
                """,
                (pct, str(stage), now_cn_iso(), job_id),
            )

    def heartbeat(self, job_id: str) -> None:
        with self._connect(write=True) as conn:
            conn.execute(
                "UPDATE async_jobs SET heartbeat_at = ? WHERE job_id = ? AND status = 'running'",
                (now_cn_iso(), job_id),
            )

    def complete_job(self, job_id: str, result_ref: dict[str, Any] | None = None) -> None:
        now_iso = now_cn_iso()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE async_jobs
                SET status = 'succeeded',
                    progress_pct = 100,
                    stage = 'completed',
                    result_ref_json = ?,
                    finished_at = ?,
                    heartbeat_at = ?
                WHERE job_id = ? AND status = 'running'
                """,
                (
                    json.dumps(result_ref, ensure_ascii=False) if result_ref is not None else None,
                    now_iso,
                    now_iso,
                    job_id,
                ),
            )

    def fail_job(self, job_id: str, error_message: str) -> None:
        now_iso = now_cn_iso()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                UPDATE async_jobs
                SET status = 'failed',
                    stage = 'failed',
                    error_message = ?,
                    finished_at = ?,
                    heartbeat_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(error_message), now_iso, now_iso, job_id),
            )

    def cancel_job(self, job_id: str, reason: str = "用户取消") -> bool:
        now_iso = now_cn_iso()
        with self._connect(write=True) as conn:
            cur = conn.execute(
                """
                UPDATE async_jobs
                SET status = 'cancelled',
                    stage = 'cancelled',
                    error_message = ?,
                    finished_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(reason), now_iso, job_id),
            )
            return cur.rowcount > 0

    def requeue_with_not_before(
        self,
        job_id: str,
        not_before_iso: str,
        *,
        stage: str = "yielded_for_trading_window",
        progress_pct: int | None = None,
        payload_update: dict[str, Any] | None = None,
    ) -> None:
        with self._connect(write=True) as conn:
            row = conn.execute("SELECT payload_json, progress_pct FROM async_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return
            payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
            if payload_update:
                payload.update(payload_update)
            eff_pct = int(row["progress_pct"]) if progress_pct is None else max(0, min(100, int(progress_pct)))
            conn.execute(
                """
                UPDATE async_jobs
                SET status = 'queued',
                    worker_pid = NULL,
                    not_before = ?,
                    stage = ?,
                    progress_pct = ?,
                    payload_json = ?,
                    heartbeat_at = ?
                WHERE job_id = ? AND status = 'running'
                """,
                (
                    str(not_before_iso),
                    str(stage),
                    eff_pct,
                    json.dumps(payload, ensure_ascii=False),
                    now_cn_iso(),
                    job_id,
                ),
            )

    @staticmethod
    def _pid_is_alive(pid: int | None) -> bool:
        if pid is None or pid <= 0:
            return True
        return pid_is_alive(int(pid))

    def refresh_active_heartbeats(self, *, now_dt: datetime | None = None) -> int:
        """Refresh heartbeat_at for running jobs whose worker_pid is still alive (used on clock jumps)."""
        cur_dt = now_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cur_iso = cur_dt.isoformat()
        refreshed = 0

        with self._connect(write=True) as conn:
            rows = conn.execute(
                "SELECT job_id, worker_pid FROM async_jobs WHERE status = 'running'"
            ).fetchall()
            for r in rows:
                wpid = int(r["worker_pid"]) if r["worker_pid"] is not None else None
                if wpid is not None and not self._pid_is_alive(wpid):
                    continue
                conn.execute(
                    "UPDATE async_jobs SET heartbeat_at = ? WHERE job_id = ? AND status = 'running'",
                    (cur_iso, str(r["job_id"])),
                )
                refreshed += 1
        return refreshed

    def expire_stale_preclose_jobs(self, *, now_dt: datetime | None = None) -> list[str]:
        """Cancel queued preclose_refresh jobs whose 14:30-14:55 trading window has elapsed after wake-up."""
        cur_dt = now_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cur_iso = cur_dt.isoformat()
        expired_ids: list[str] = []

        with self._connect(write=True) as conn:
            rows = conn.execute(
                """
                SELECT job_id, created_at, payload_json FROM async_jobs
                WHERE status = 'queued' AND job_type = 'preclose_refresh'
                """
            ).fetchall()
            for r in rows:
                try:
                    payload = json.loads(str(r["payload_json"] or "{}"))
                    if isinstance(payload, dict) and payload.get("strategy_key") == "etf_rotation":
                        continue
                except (json.JSONDecodeError, TypeError, ValueError) as exc:
                    logger.warning(
                        "Failed to parse payload_json for queued preclose_refresh job %s: %s",
                        r["job_id"],
                        exc,
                    )
                raw_created = str(r["created_at"] or "")
                try:
                    created_dt = datetime.fromisoformat(raw_created)
                except ValueError:
                    continue
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=CN_TZ)
                else:
                    created_dt = created_dt.astimezone(CN_TZ)

                local_cur = cur_dt.astimezone(CN_TZ)
                past_date = created_dt.date() < local_cur.date()
                crossed_window = (
                    created_dt.date() == local_cur.date()
                    and (created_dt.hour, created_dt.minute) < (14, 55)
                    and (local_cur.hour, local_cur.minute) >= (14, 55)
                )
                if past_date or crossed_window:
                    jid = str(r["job_id"])
                    conn.execute(
                        """
                        UPDATE async_jobs
                        SET status = 'cancelled',
                            stage = 'expired_after_clock_jump',
                            error_message = '检测到系统休眠唤醒时钟跳跃且已跨出 14:30–14:55 交易窗口，已自动取消过期尾盘任务',
                            finished_at = ?
                        WHERE job_id = ? AND status = 'queued'
                        """,
                        (cur_iso, jid),
                    )
                    expired_ids.append(jid)
        return expired_ids

    def reclaim_stale_jobs(
        self,
        timeout_sec: float = 60.0,
        *,
        now_dt: datetime | None = None,
    ) -> list[str]:
        """Mark running jobs with dead worker_pid or stale heartbeats (> timeout_sec) as failed."""
        cur_dt = now_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cur_iso = cur_dt.isoformat()
        reclaimed: list[str] = []

        with self._connect(write=True) as conn:
            rows = conn.execute(
                "SELECT job_id, worker_pid, heartbeat_at, started_at FROM async_jobs WHERE status = 'running'"
            ).fetchall()
            for r in rows:
                wpid = int(r["worker_pid"]) if r["worker_pid"] is not None else None
                pid_dead = wpid is not None and not self._pid_is_alive(wpid)
                hb_stale = False
                ts_raw = r["heartbeat_at"] or r["started_at"]
                if ts_raw:
                    try:
                        hb_dt = datetime.fromisoformat(str(ts_raw))
                        if hb_dt.tzinfo is None:
                            hb_dt = hb_dt.replace(tzinfo=CN_TZ)
                        hb_stale = (cur_dt - hb_dt).total_seconds() > float(timeout_sec)
                    except ValueError:
                        pass
                if pid_dead or hb_stale:
                    jid = str(r["job_id"])
                    err_msg = (
                        "worker_interrupted"
                        if pid_dead
                        else f"Worker 心跳超时（>{int(timeout_sec)}s），已自动回收"
                    )
                    conn.execute(
                        """
                        UPDATE async_jobs
                        SET status = 'failed',
                            stage = 'stale_reclaimed',
                            error_message = ?,
                            finished_at = ?
                        WHERE job_id = ? AND status = 'running'
                        """,
                        (err_msg, cur_iso, jid),
                    )
                    reclaimed.append(jid)
        return reclaimed

    def prune_finished_jobs(
        self,
        keep_days: int = 30,
        *,
        reference_dt: datetime | None = None,
    ) -> int:
        cur_dt = reference_dt or now_cn()
        if cur_dt.tzinfo is None:
            cur_dt = cur_dt.replace(tzinfo=CN_TZ)
        cutoff = (cur_dt - timedelta(days=max(1, int(keep_days)))).isoformat()
        with self._connect(write=True) as conn:
            cur = conn.execute(
                """
                DELETE FROM async_jobs
                WHERE status IN ('succeeded', 'failed', 'cancelled')
                  AND finished_at IS NOT NULL
                  AND finished_at < ?
                """,
                (cutoff,),
            )
            return int(cur.rowcount)

    def set_maintenance_mode(self, enabled: bool, reason: str = "") -> None:
        now_iso = now_cn_iso()
        with self._connect(write=True) as conn:
            conn.execute(
                """
                INSERT INTO maintenance_state (id, in_maintenance, reason, updated_at)
                VALUES (1, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    in_maintenance = excluded.in_maintenance,
                    reason = excluded.reason,
                    updated_at = excluded.updated_at
                """,
                (1 if enabled else 0, str(reason), now_iso),
            )

    def get_maintenance_state(self) -> dict[str, Any]:
        with self._read_conn() as conn:
            row = conn.execute("SELECT * FROM maintenance_state WHERE id = 1").fetchone()
            if row is None:
                return {"in_maintenance": False, "reason": "", "updated_at": ""}
            return {
                "in_maintenance": bool(row["in_maintenance"]),
                "reason": str(row["reason"] or ""),
                "updated_at": str(row["updated_at"] or ""),
            }
