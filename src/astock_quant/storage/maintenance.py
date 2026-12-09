from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from astock_quant.time_utils import now_cn, today_cn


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


def restore_database_from_backup(
    target_db_path: Path | str,
    backup_path: Path | str,
    *,
    safety_backup_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Verify backup integrity, save a pre-restore safety copy, and atomically restore SQLite DB."""
    target = Path(target_db_path)
    backup = Path(backup_path)
    if not backup.exists():
        raise FileNotFoundError(f"备份文件不存在: {backup}")

    ok, msg = verify_sqlite_file(backup, full_check=True)
    if not ok:
        raise ValueError(f"备份文件完整性校验失败 ({backup}): {msg}")

    safety_path: Path | None = None
    if target.exists():
        bdir = Path(safety_backup_dir) if safety_backup_dir else target.parent / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = now_cn().strftime("%Y%m%d_%H%M%S_%f")
        safety_path = bdir / f"pre_restore_{stamp}.db"
        shutil.copy2(target, safety_path)

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f".{target.name}.restore_tmp")
    shutil.copy2(backup, tmp_path)
    # Remove stale WAL/SHM sidecars before swapping so SQLite doesn't replay old WAL onto restored DB
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{target}{suffix}")
        if sidecar.exists():
            try:
                sidecar.unlink()
            except OSError:
                pass
    os.replace(tmp_path, target)

    post_ok, post_msg = verify_sqlite_file(target, full_check=False)
    if not post_ok:
        raise RuntimeError(f"恢复后目标库校验失败: {post_msg}")

    return {
        "restored_from": str(backup),
        "target_db": str(target),
        "safety_backup": str(safety_path) if safety_path else "",
        "quick_check": post_msg,
    }


def vacuum_sqlite_database(db_path: Path | str) -> dict[str, Any]:
    """Checkpoint WAL, run VACUUM + ANALYZE, and report file size change."""
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"数据库文件不存在: {path}")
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
    reference_date: str | None = None,
) -> dict[str, int]:
    """Prune old rows from daily_signals and intraday_snapshots."""
    from datetime import date, timedelta

    ref_d = date.fromisoformat(str(reference_date)[:10]) if reference_date else today_cn()
    sig_cutoff = (ref_d - timedelta(days=max(1, int(keep_signal_days)))).isoformat()
    intra_cutoff = (ref_d - timedelta(days=max(1, int(keep_intraday_days)))).isoformat()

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
                cur = conn.execute(
                    "DELETE FROM intraday_snapshots WHERE trade_date < ?", (intra_cutoff,)
                )
                del_intraday = int(cur.rowcount or 0)
        return {
            "deleted_daily_signals": del_signals,
            "deleted_intraday_snapshots": del_intraday,
        }
    finally:
        conn.close()
