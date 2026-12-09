from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from astock_quant.config import AppConfig, load_infra_config
from astock_quant.data.universe import resolve_draft_universe_items
from astock_quant.jobs.queue import is_in_trading_yield_window, next_post_window_iso
from astock_quant.models import AsyncJobRecord
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.maintenance import (
    restore_database_from_backup,
    vacuum_sqlite_database,
)


class TradingWindowYield(Exception):
    """Raised when a DATA_WRITE job yields for the 14:25-15:05 trading window."""

    def __init__(self, not_before_iso: str, remaining_codes: list[str] | None = None) -> None:
        super().__init__(f"Yielded for trading window until {not_before_iso}")
        self.not_before_iso = not_before_iso
        self.remaining_codes = list(remaining_codes or [])


def _build_service_for_job(
    db: QuantDB,
    infra_config: AppConfig,
    payload: dict[str, Any],
) -> QuantService:
    draft_id = payload.get("draft_id")
    release_id = payload.get("release_id")
    if draft_id:
        return QuantService.for_draft(db, infra_config, draft_id=str(draft_id))
    return QuantService.for_release(
        db,
        infra_config,
        release_id=int(release_id) if release_id is not None else None,
    )


def execute_job(
    job: AsyncJobRecord,
    *,
    db_path: Path | str | None = None,
    infra_config: AppConfig | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Execute a single AsyncJobRecord and return its serializable result summary."""
    cfg = infra_config or load_infra_config()
    eff_db_path = Path(db_path) if db_path is not None else cfg.resolve_db_path()
    db = QuantDB(
        eff_db_path,
        busy_timeout_ms=cfg.database.busy_timeout_ms,
        synchronous=cfg.database.synchronous,
    )
    payload = dict(job.payload or {})
    jtype = job.job_type

    def _report(pct: int, stage: str) -> None:
        if progress_cb is not None:
            progress_cb(pct, stage)

    if jtype == "sync_market":
        _report(5, "loading_universe")
        svc = _build_service_for_job(db, cfg, payload)
        items = svc.list_tracked_items()
        remaining_filter = payload.get("remaining_codes")
        if remaining_filter:
            rem_set = set(str(c) for c in remaining_filter)
            items = [it for it in items if it.code in rem_set]

        def _should_yield() -> bool:
            return is_in_trading_yield_window(now_fn() if now_fn else None)

        if _should_yield():
            raise TradingWindowYield(
                next_post_window_iso(now_fn() if now_fn else None),
                remaining_codes=[it.code for it in items],
            )

        _report(20, "syncing_bars")
        report = svc.market_data.sync_market_data(
            items,
            include_benchmark=bool(payload.get("include_benchmark", True)),
            force_full=bool(payload.get("force_full", False)),
            preferred_source=payload.get("preferred_source"),
            sync_calendar_online=bool(payload.get("sync_calendar_online", True)),
            batch_size=int(payload.get("batch_size", 100)),
            should_yield=_should_yield,
        )
        if report.yielded_for_window:
            raise TradingWindowYield(
                next_post_window_iso(now_fn() if now_fn else None),
                remaining_codes=report.remaining_codes,
            )
        _report(100, "completed")
        return report.model_dump()

    if jtype == "sync_universe":
        _report(10, "resolving_universe")
        items = resolve_draft_universe_items(
            db,
            presets=payload.get("presets"),
            include_etfs=bool(payload.get("include_etfs", True)),
            defensive_etfs_only=bool(payload.get("defensive_etfs_only", cfg.universe.defensive_etfs_only)),
            exclude_beijing_exchange=bool(
                payload.get("exclude_beijing_exchange", cfg.universe.exclude_beijing_exchange)
            ),
            style_benchmarks=cfg.market.style_benchmarks,
        )
        _report(100, "completed")
        return {
            "resolved_count": len(items),
            "resolved_universe_json": [it.model_dump(mode="json") for it in items],
        }

    if jtype == "run_backtest":
        _report(10, "running_backtest")
        svc = _build_service_for_job(db, cfg, payload)
        res = svc.run_backtest(
            start_date=payload.get("start_date"),
            end_date=payload.get("end_date"),
            initial_capital=payload.get("initial_capital"),
            fill_mode=str(payload.get("fill_mode", "close")),
            profile_name=payload.get("profile_name"),
            account_for_fees=str(payload.get("account_for_fees", "paper")),
            codes=payload.get("codes"),
            scoring_mode=payload.get("scoring_mode"),
            enable_intraday_stop=payload.get("enable_intraday_stop"),
            use_pit_snapshots=bool(payload.get("use_pit_snapshots", True)),
        )
        _report(100, "completed")
        return {
            "start_date": res.start_date,
            "end_date": res.end_date,
            "profile_name": res.profile_name,
            "scoring_mode": res.scoring_mode,
            "fill_mode": res.fill_mode,
            "metrics": res.metrics.model_dump(),
        }

    if jtype == "run_factor_lab":
        _report(10, "running_factor_lab")
        svc = _build_service_for_job(db, cfg, payload)
        res = svc.run_factor_lab(
            start_date=payload.get("start_date"),
            end_date=payload.get("end_date"),
            scoring_mode=payload.get("scoring_mode"),
            codes=payload.get("codes"),
            account_for_fees=str(payload.get("account_for_fees", "paper")),
            top_k=payload.get("top_k"),
            include_zoo=bool(payload.get("include_zoo", False)),
        )
        _report(100, "completed")
        return {
            "start_date": res.start_date,
            "end_date": res.end_date,
            "scoring_mode": res.scoring_mode,
            "symbol_count": res.symbol_count,
            "sample_days": res.sample_days,
            "verdict": res.verdict,
        }

    if jtype == "vacuum_db":
        _report(20, "vacuuming_db")
        res = vacuum_sqlite_database(eff_db_path)
        _report(100, "completed")
        return res

    if jtype == "restore_db":
        backup_path = payload.get("backup_path")
        if not backup_path:
            raise ValueError("restore_db 作业缺少 backup_path 参数")
        _report(20, "restoring_db")
        res = restore_database_from_backup(
            eff_db_path,
            Path(str(backup_path)),
            safety_backup_dir=cfg.resolve_backup_dir(),
        )
        _report(100, "completed")
        return res

    raise ValueError(f"Unsupported async job_type: {jtype!r}")
