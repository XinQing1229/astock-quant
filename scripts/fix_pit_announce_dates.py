"""P0-1: 修复 pit_financials.announce_date 系统性滞后（> 法定披露截止日则回退至法定截止日）。

严格无前视：当 announce_date > _statutory_deadline(report_date) 或 < report_date 时，
回退为保守的 A 股法定披露截止日（Q1 04-30 / 中报 08-31 / Q3 10-31 / 年报次年 04-30）。
修复完成后记录血缘到 data_versions 并清空因子磁盘缓存。
"""

from __future__ import annotations

import argparse
from datetime import date
from pathlib import Path

import numpy as np

from astock_quant.data.fundamentals import _parse_announce_date, _statutory_deadline
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.alpha_engine import clear_factor_matrix_cache


def _compute_lag_stats(conn) -> dict[str, object]:
    rows = conn.execute(
        "SELECT report_date, announce_date FROM pit_financials"
    ).fetchall()
    if not rows:
        return {"total": 0, "over_deadline": 0, "under_report": 0, "p50_lag": 0.0, "p99_lag": 0.0, "max_lag": 0}
    lags = []
    over_deadline = 0
    under_report = 0
    for r in rows:
        rep = str(r["report_date"])[:10]
        ann = str(r["announce_date"])[:10]
        dl = _statutory_deadline(rep)
        if ann > dl:
            over_deadline += 1
        if ann < rep:
            under_report += 1
        try:
            lags.append((date.fromisoformat(ann) - date.fromisoformat(rep)).days)
        except ValueError:
            continue
    arr = np.asarray(lags, dtype=float)
    return {
        "total": len(rows),
        "over_deadline": over_deadline,
        "under_report": under_report,
        "p50_lag": float(np.percentile(arr, 50)) if len(arr) else 0.0,
        "p99_lag": float(np.percentile(arr, 99)) if len(arr) else 0.0,
        "max_lag": int(np.max(arr)) if len(arr) else 0,
    }


def repair_pit_announce_dates(db_path: Path, *, dry_run: bool = False) -> dict[str, object]:
    db = QuantDB(db_path)
    with db._read_conn() as conn:
        before_stats = _compute_lag_stats(conn)
        rows = conn.execute(
            "SELECT code, report_date, announce_date FROM pit_financials"
        ).fetchall()

    updates: list[tuple[str, str, str]] = []
    for r in rows:
        code = str(r["code"])
        rep = str(r["report_date"])[:10]
        ann = str(r["announce_date"])[:10]
        fixed = _parse_announce_date(ann, rep)
        if fixed != ann:
            updates.append((fixed, code, rep))

    if dry_run:
        return {
            "dry_run": True,
            "before": before_stats,
            "rows_to_fix": len(updates),
        }

    if updates:
        with db.transaction() as conn:
            conn.executemany(
                "UPDATE pit_financials SET announce_date = ? WHERE code = ? AND report_date = ?",
                updates,
            )

    with db._read_conn() as conn:
        after_stats = _compute_lag_stats(conn)

    ver = db.save_data_version(
        {
            "event": "p0_1_fix_pit_announce_dates",
            "rows_repaired": len(updates),
            "before_stats": before_stats,
            "after_stats": after_stats,
        }
    )
    clear_factor_matrix_cache(clear_disk=True)

    return {
        "dry_run": False,
        "rows_repaired": len(updates),
        "before": before_stats,
        "after": after_stats,
        "data_version_id": ver["version_id"],
        "dataset_hash": ver["dataset_hash"],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Fix lagged pit_financials.announce_date values.")
    parser.add_argument("--db", default="data/quant.db", help="Path to SQLite database")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without writing")
    args = parser.parse_args()
    res = repair_pit_announce_dates(Path(args.db), dry_run=args.dry_run)
    for k, v in res.items():
        print(f"{k}: {v}")


if __name__ == "__main__":
    main()
