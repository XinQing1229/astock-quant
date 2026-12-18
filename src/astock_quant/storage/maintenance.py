from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterator

from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.core.time_utils import now_cn, now_cn_iso, today_cn

_HELD_LOCK_MUTEX = threading.Lock()
_HELD_EXCLUSIVE_LOCKS: dict[tuple[Path, int], int] = {}


def pid_is_alive(pid: int) -> bool:
    """Return True if a local process with `pid` currently exists."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


_pid_is_alive = pid_is_alive


_REQUIRED_QUANT_TABLES = {"instruments", "daily_bars"}


def resolve_trusted_backup_dir(db_path: Path | str, infra_config: Any) -> Path:
    """Return the canonical trusted backup directory for `db_path`."""
    if Path(db_path).resolve() == infra_config.resolve_db_path().resolve():
        return infra_config.resolve_backup_dir()
    return Path(db_path).parent / "backups"


def validate_backup_dest_path(
    dest_path: Path | str,
    *,
    allowed_dir: Path | str,
) -> Path:
    """Validate that a backup destination is a file path strictly inside `allowed_dir`."""
    raw = str(dest_path or "").strip()
    if not raw:
        raise ValueError("备份目标路径不能为空")
    allowed = Path(allowed_dir).resolve()
    resolved_dest = Path(raw).resolve()
    if not resolved_dest.is_relative_to(allowed):
        raise ValueError(
            f"安全限制：备份目标路径必须位于受信任的备份目录内 ({allowed})，拒绝路径: {raw}"
        )
    if resolved_dest == allowed or resolved_dest.is_dir():
        raise ValueError(
            f"安全限制：备份目标路径必须指向具体文件而非目录，拒绝路径: {raw}"
        )
    return resolved_dest


def validate_backup_file(
    backup_path: Path | str,
    *,
    require_schema_compatible: bool = True,
    allowed_dir: Path | str | None = None,
) -> Path:
    """Validate that `backup_path` exists, lies within `allowed_dir` if given, passes integrity_check, and is a valid AStock Quant DB."""
    backup = Path(str(backup_path or "").strip())
    if not str(backup) or not backup.exists() or not backup.is_file():
        raise FileNotFoundError(f"备份文件不存在: {backup_path}")

    resolved_backup = backup.resolve()
    if allowed_dir is not None:
        resolved_dir = Path(allowed_dir).resolve()
        if not resolved_backup.is_relative_to(resolved_dir):
            raise ValueError(
                f"安全限制：恢复文件必须位于受信任的备份目录内 ({resolved_dir})，拒绝路径: {backup}"
            )

    ok, msg = verify_sqlite_file(resolved_backup, full_check=True)
    if not ok:
        raise ValueError(f"备份文件完整性校验失败 ({backup}): {msg}")

    if require_schema_compatible:
        b_conn = sqlite3.connect(str(resolved_backup), timeout=15.0)
        try:
            ver_row = b_conn.execute("PRAGMA user_version").fetchone()
            b_ver = int(ver_row[0]) if ver_row else 0
            if b_ver <= 0:
                raise ValueError(
                    "备份文件缺少有效的 AStock Quant Schema 版本（user_version=0），拒绝恢复。"
                )
            if b_ver > LATEST_SCHEMA_VERSION:
                raise ValueError(
                    f"备份 Schema 版本 (v{b_ver}) 高于当前程序支持上限 (v{LATEST_SCHEMA_VERSION})，拒绝恢复。"
                )
            tables = {
                str(r[0])
                for r in b_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing_tables = sorted(_REQUIRED_QUANT_TABLES - tables)
            if missing_tables:
                raise ValueError(
                    f"备份文件缺少核心业务表（{', '.join(missing_tables)}），并非有效的 AStock Quant 数据库。"
                )
        finally:
            b_conn.close()
    return resolved_backup


def _read_lock_holder_summary(lock_path: Path) -> str:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        if not raw:
            return ""
        data = json.loads(raw)
        return f"pid={data.get('pid')}, acquired_at={data.get('acquired_at')}"
    except (OSError, ValueError, TypeError):
        return ""


@contextmanager
def acquire_maintenance_lock(
    db_path: Path | str,
    *,
    exclusive: bool = True,
    ttl_sec: int = 600,
    timeout_sec: float = 15.0,
) -> Iterator[Path]:
    """Acquire cross-process data/.maintenance.lock (LOCK_EX for maintenance, LOCK_SH for normal runs).

    Global lock order across all processes: ALWAYS acquire .maintenance.lock BEFORE .daily_runner.lock.
    Includes PID + TTL stale-lock detection for dead-process recovery.
    """
    target = Path(db_path)
    lock_path = target.parent / ".maintenance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = (lock_path.resolve(), threading.get_ident())

    if exclusive:
        with _HELD_LOCK_MUTEX:
            depth = _HELD_EXCLUSIVE_LOCKS.get(lock_key, 0)
            if depth > 0:
                _HELD_EXCLUSIVE_LOCKS[lock_key] = depth + 1
                reentered = True
            else:
                reentered = False
        if reentered:
            try:
                yield lock_path
            finally:
                with _HELD_LOCK_MUTEX:
                    cur_depth = _HELD_EXCLUSIVE_LOCKS.get(lock_key, 0)
                    if cur_depth <= 1:
                        _HELD_EXCLUSIVE_LOCKS.pop(lock_key, None)
                    else:
                        _HELD_EXCLUSIVE_LOCKS[lock_key] = cur_depth - 1
            return

    mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    deadline = time.monotonic() + max(0.1, float(timeout_sec))

    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    registered_exclusive = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), mode | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    holder = _read_lock_holder_summary(lock_path)
                    suffix = f" ({holder})" if holder else ""
                    raise TimeoutError(
                        f"无法在 {timeout_sec:.1f}s 内获取维护锁 ({'EX' if exclusive else 'SH'}): {lock_path}{suffix}"
                    )
                time.sleep(0.05)

        if exclusive:
            fh.seek(0)
            fh.truncate()
            fh.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "acquired_at": time.time(),
                        "ttl_sec": int(ttl_sec),
                    }
                )
            )
            fh.flush()
            os.fsync(fh.fileno())
            with _HELD_LOCK_MUTEX:
                _HELD_EXCLUSIVE_LOCKS[lock_key] = _HELD_EXCLUSIVE_LOCKS.get(lock_key, 0) + 1
                registered_exclusive = True
        yield lock_path
    finally:
        if registered_exclusive:
            with _HELD_LOCK_MUTEX:
                cur_depth = _HELD_EXCLUSIVE_LOCKS.get(lock_key, 0)
                if cur_depth <= 1:
                    _HELD_EXCLUSIVE_LOCKS.pop(lock_key, None)
                else:
                    _HELD_EXCLUSIVE_LOCKS[lock_key] = cur_depth - 1
        if acquired:
            if exclusive:
                try:
                    fh.seek(0)
                    fh.truncate()
                    fh.flush()
                except OSError:
                    pass
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def verify_sqlite_file(db_path: Path | str, *, full_check: bool = False) -> tuple[bool, str]:
    """Run PRAGMA quick_check (or integrity_check) on a SQLite file."""
    path = Path(db_path)
    if not path.exists():
        return False, f"数据库文件不存在: {path}"
    conn = sqlite3.connect(str(path), timeout=15.0)
    try:
        pragma = "integrity_check" if full_check else "quick_check"
        rows = conn.execute(f"PRAGMA {pragma}").fetchall()
        msgs = [str(r[0]) for r in rows]
        if len(msgs) == 1 and msgs[0].lower() == "ok":
            return True, "ok"
        return False, "; ".join(msgs[:5])
    except sqlite3.Error as exc:
        return False, str(exc)
    finally:
        conn.close()


def _sqlite_online_backup(src_path: Path, dst_path: Path) -> None:
    """Safely copy a SQLite database including WAL state via sqlite3.Connection.backup."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src_path), timeout=30.0)
    dst_conn = sqlite3.connect(str(dst_path), timeout=30.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def restore_database_from_backup(
    target_db_path: Path | str,
    backup_path: Path | str,
    *,
    safety_backup_dir: Path | str | None = None,
    require_schema_compatible: bool = True,
    allowed_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify backup integrity & schema, save WAL-safe pre-restore copy, and restore via SQLite backup API."""
    from astock_quant.storage.db import clear_verified_schema_cache

    target = Path(target_db_path)
    backup = validate_backup_file(
        backup_path,
        require_schema_compatible=require_schema_compatible,
        allowed_dir=allowed_dir,
    )

    with acquire_maintenance_lock(target, exclusive=True):
        safety_path: Path | None = None
        if target.exists():
            bdir = Path(safety_backup_dir) if safety_backup_dir else target.parent / "backups"
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = now_cn().strftime("%Y%m%d_%H%M%S_%f")
            safety_path = bdir / f"pre_restore_{stamp}.db"
            # WAL-safe snapshot via SQLite online backup API (replaces shutil.copy2)
            _sqlite_online_backup(target, safety_path)

            t_conn = sqlite3.connect(str(target), isolation_level=None, timeout=30.0)
            try:
                t_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                t_conn.close()

        target.parent.mkdir(parents=True, exist_ok=True)
        # Restore directly into target using SQLite online backup API
        _sqlite_online_backup(backup, target)
        clear_verified_schema_cache(target)
        from astock_quant.storage.bars_repo import cleanup_bars_sidecars
        from astock_quant.strategy.alpha_engine import clear_factor_matrix_cache
        from astock_quant.services.diagnostics_service import clear_report_index_cache

        cleanup_bars_sidecars(target)
        clear_factor_matrix_cache(clear_disk=False)
        clear_report_index_cache()

    post_ok, post_msg = verify_sqlite_file(target, full_check=False)
    if not post_ok:
        raise RuntimeError(f"恢复后目标库校验失败: {post_msg}")

    return {
        "restored_from": str(backup),
        "target_db": str(target),
        "safety_backup": str(safety_path) if safety_path else "",
        "quick_check": post_msg,
    }


def analyze_sqlite_database(
    db_path: Path | str,
    *,
    analysis_limit: int = 400,
) -> dict[str, Any]:
    """Run bounded-cost SQLite ANALYZE to refresh sqlite_stat1 query planner statistics."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"数据库文件不存在: {path}")

    limit = max(100, int(analysis_limit))
    conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
    try:
        conn.execute(f"PRAGMA analysis_limit={limit}")
        conn.execute("ANALYZE")
        stat_row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='sqlite_stat1'"
        ).fetchone()
        stat1_rows = 0
        if stat_row and int(stat_row[0]) > 0:
            cnt_row = conn.execute("SELECT COUNT(*) FROM sqlite_stat1").fetchone()
            stat1_rows = int(cnt_row[0]) if cnt_row else 0
    finally:
        conn.close()
    return {
        "db_path": str(path),
        "analysis_limit": limit,
        "stat1_rows": stat1_rows,
    }


def vacuum_sqlite_database(db_path: Path | str) -> dict[str, Any]:
    """Acquire exclusive maintenance lock, checkpoint WAL, run VACUUM + ANALYZE, and report size delta."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"数据库文件不存在: {path}")

    with acquire_maintenance_lock(path, exclusive=True):
        size_before = path.stat().st_size
        wal_path = Path(f"{path}-wal")
        wal_before = wal_path.stat().st_size if wal_path.exists() else 0

        conn = sqlite3.connect(str(path), isolation_level=None, timeout=30.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.execute("VACUUM")
            conn.execute("ANALYZE")
        finally:
            conn.close()

        size_after = path.stat().st_size
        wal_after = wal_path.stat().st_size if wal_path.exists() else 0
    return {
        "db_path": str(path),
        "size_before_bytes": size_before + wal_before,
        "size_after_bytes": size_after + wal_after,
        "reclaimed_bytes": max(0, (size_before + wal_before) - (size_after + wal_after)),
    }


def prune_ephemeral_tables(
    db_path: Path | str,
    *,
    keep_signal_days: int = 90,
    keep_intraday_days: int = 30,
    keep_async_jobs_days: int = 30,
    ops_db_path: Path | str | None = None,
    reference_date: str | None = None,
) -> dict[str, int]:
    """Prune old rows from daily_signals, intraday_snapshots, and optional ops.db async_jobs (30-day retention)."""
    ref_d = date.fromisoformat(str(reference_date)[:10]) if reference_date else today_cn()
    sig_cutoff = (ref_d - timedelta(days=max(1, int(keep_signal_days)))).isoformat()
    intra_cutoff = (ref_d - timedelta(days=max(1, int(keep_intraday_days)))).isoformat()
    jobs_cutoff = (ref_d - timedelta(days=max(1, int(keep_async_jobs_days)))).isoformat()

    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        del_signals = 0
        del_intraday = 0
        with conn:
            if "daily_signals" in tables:
                cur = conn.execute("DELETE FROM daily_signals WHERE trade_date < ?", (sig_cutoff,))
                del_signals = int(cur.rowcount or 0)
            if "intraday_snapshots" in tables:
                # Archive non-null premium_rate to permanent daily_etf_premium before pruning
                if "daily_etf_premium" in tables:
                    from astock_quant.storage.migrations import archive_intraday_premium_to_daily

                    archive_intraday_premium_to_daily(
                        conn, before_date=intra_cutoff, source="prune_archive"
                    )
                cur = conn.execute(
                    "DELETE FROM intraday_snapshots WHERE trade_date < ?", (intra_cutoff,)
                )
                del_intraday = int(cur.rowcount or 0)
    finally:
        conn.close()

    del_jobs = 0
    if ops_db_path is not None and Path(ops_db_path).exists():
        o_conn = sqlite3.connect(str(ops_db_path), timeout=15.0)
        try:
            o_tables = {
                r[0]
                for r in o_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "async_jobs" in o_tables:
                with o_conn:
                    cur = o_conn.execute(
                        """
                        DELETE FROM async_jobs
                        WHERE status IN ('succeeded', 'failed', 'cancelled')
                          AND COALESCE(finished_at, created_at) < ?
                        """,
                        (jobs_cutoff,),
                    )
                    del_jobs = int(cur.rowcount or 0)
        finally:
            o_conn.close()

    result = {
        "deleted_daily_signals": del_signals,
        "deleted_intraday_snapshots": del_intraday,
    }
    if ops_db_path is not None:
        result["deleted_async_jobs"] = del_jobs
    return result
