from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Literal, TypeVar

from fastapi import HTTPException, Request, Response
from sse_starlette.sse import EventSourceResponse
from starlette.concurrency import run_in_threadpool

from astock_quant.jobs.queue import JobQueue
from astock_quant.models import AsyncJobRecord, JobStatus
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.maintenance import resolve_trusted_backup_dir, validate_backup_file
from astock_quant.storage.releases import MissingActiveReleaseError

TERMINAL_JOB_STATUSES = {JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED}
VALID_ACCOUNTS = {"paper"}
logger = logging.getLogger(__name__)
_APP_DB_LOCK = threading.Lock()
_APP_QUEUE_LOCK = threading.Lock()
_T = TypeVar("_T")

# Recommended layered timeout gradient (outer > inner by 3-5s buffer):
# Provider HTTP request (15s) < FastAPI sync route (25s) < Frontend fetch (30s)
TIMEOUT_GRADIENT_SEC: dict[str, float] = {
    "provider_http": 15.0,
    "fastapi_route": 25.0,
    "frontend_fetch": 30.0,
}


def mark_truncation_header(
    response: Response,
    items: list[_T],
    limit: int,
    *,
    endpoint: str,
    request: Request | None = None,
) -> list[_T]:
    """Attach `X-Truncated` header and emit a warning when a list endpoint hits its `limit` cap."""
    truncated = len(items) >= int(limit) > 0
    response.headers["X-Truncated"] = "true" if truncated else "false"
    if truncated:
        req_id = getattr(getattr(request, "state", None), "request_id", "") if request is not None else ""
        logger.warning(
            "API list result hit limit cap (endpoint=%s, count=%d, limit=%d, request_id=%s)",
            endpoint,
            len(items),
            int(limit),
            req_id or "-",
        )
    return items


def open_db(request: Request) -> QuantDB:
    target_path = Path(request.app.state.db_path)
    existing = getattr(request.app.state, "db", None)
    if isinstance(existing, QuantDB) and existing.db_path == target_path:
        return existing
    with _APP_DB_LOCK:
        existing = getattr(request.app.state, "db", None)
        if isinstance(existing, QuantDB) and existing.db_path == target_path:
            return existing
        infra = request.app.state.infra_config
        db = QuantDB(
            target_path,
            busy_timeout_ms=infra.database.busy_timeout_ms,
            synchronous=infra.database.synchronous,
            pool_read_conns=True,
        )
        request.app.state.db = db
    if existing is not None and hasattr(existing, "close"):
        try:
            existing.close()
        except sqlite3.Error as exc:
            logger.warning("Failed to close previous QuantDB instance on path switch: %s", exc)
    return db


def open_queue(request: Request) -> JobQueue:
    target_path = Path(request.app.state.ops_db_path)
    existing = getattr(request.app.state, "job_queue", None)
    if isinstance(existing, JobQueue) and existing.ops_db_path == target_path:
        return existing
    with _APP_QUEUE_LOCK:
        existing = getattr(request.app.state, "job_queue", None)
        if isinstance(existing, JobQueue) and existing.ops_db_path == target_path:
            return existing
        infra = request.app.state.infra_config
        queue = JobQueue(
            target_path,
            busy_timeout_ms=infra.database.busy_timeout_ms,
            pool_read_conns=True,
        )
        request.app.state.job_queue = queue
    if existing is not None and hasattr(existing, "close"):
        try:
            existing.close()
        except sqlite3.Error as exc:
            logger.warning("Failed to close previous JobQueue instance on path switch: %s", exc)
    return queue


def open_release_service(request: Request, db: QuantDB | None = None) -> QuantService:
    eff_db = db or open_db(request)
    try:
        return QuantService.for_release(eff_db, request.app.state.infra_config)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def open_account_release_service(
    request: Request,
    account: str,
    db: QuantDB | None = None,
) -> QuantService:
    eff_db = db or open_db(request)
    try:
        return QuantService.for_account(eff_db, request.app.state.infra_config, account)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def open_admin_service(
    request: Request,
    db: QuantDB | None = None,
    *,
    source: Literal["release", "draft"] = "release",
    draft_id: str = "default",
    strategy_key: str | None = None,
) -> QuantService:
    eff_db = db or open_db(request)
    infra = request.app.state.infra_config
    try:
        if source == "draft":
            return QuantService.for_draft(eff_db, infra, draft_id=draft_id, strategy_key=strategy_key)
        return QuantService.for_release(eff_db, infra, strategy_key=strategy_key)
    except MissingActiveReleaseError:
        return QuantService(config=infra, db=eff_db)


def open_admin_account_service(
    request: Request,
    account: str,
    db: QuantDB | None = None,
) -> QuantService:
    """Build an account-bound QuantService for admin ledger routes, falling back safely if uninitialized."""
    eff_db = db or open_db(request)
    infra = request.app.state.infra_config
    try:
        return QuantService.for_account(eff_db, infra, account)
    except MissingActiveReleaseError:
        return open_admin_service(request, db=eff_db)


def validate_account(account: str, db: QuantDB | None = None) -> str:
    clean = str(account or "").strip().lower()
    if not clean:
        raise HTTPException(status_code=400, detail="账户名称不能为空")
    if clean == "live":
        raise HTTPException(status_code=400, detail="实盘账户已移除，仅支持模拟盘账户")
    if clean in VALID_ACCOUNTS:
        return clean
    if db is not None and db.get_account(clean) is not None:
        return clean
    raise HTTPException(
        status_code=404 if db is not None else 400,
        detail=f"账户不存在或不支持: {account!r}",
    )


def resolve_backup_dir(request: Request) -> Path:
    return resolve_trusted_backup_dir(request.app.state.db_path, request.app.state.infra_config)


def prevalidate_backup_file(
    backup_path_raw: str,
    *,
    allowed_dir: Path | None = None,
) -> Path:
    try:
        return validate_backup_file(
            backup_path_raw,
            require_schema_compatible=True,
            allowed_dir=allowed_dir,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (ValueError, sqlite3.Error) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def get_job_or_404(request: Request, job_id: str) -> AsyncJobRecord:
    queue = open_queue(request)
    job = queue.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    return job


def make_job_event_id(job: AsyncJobRecord) -> str:
    raw = f"{job.status.value}|{int(job.progress_pct)}|{job.stage}|{job.error_message}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]
    return f"{job.status.value}:{int(job.progress_pct)}:{digest}"


async def stream_job_events_response(
    request: Request,
    job_id: str,
    *,
    max_duration_sec: float = 1800.0,
) -> EventSourceResponse:
    queue = open_queue(request)
    initial = await run_in_threadpool(queue.get_job, job_id)
    if initial is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")

    last_event_id = (
        request.headers.get("last-event-id")
        or request.query_params.get("last_event_id")
        or ""
    ).strip() or None

    async def _event_gen():
        last_emitted_id: str | None = last_event_id
        started_mono = time.monotonic()
        idle_ticks = 0
        while True:
            if await request.is_disconnected():
                break
            if max_duration_sec > 0 and (time.monotonic() - started_mono) >= max_duration_sec:
                logger.info("Closing SSE job stream after max duration (job_id=%s)", job_id)
                break
            cur = await run_in_threadpool(queue.get_job, job_id)
            if cur is None:
                break
            event_id = make_job_event_id(cur)
            if event_id != last_emitted_id:
                last_emitted_id = event_id
                idle_ticks = 0
                yield {
                    "id": event_id,
                    "event": "progress",
                    "data": json.dumps(cur.model_dump(mode="json"), ensure_ascii=False),
                }
            else:
                idle_ticks += 1
            if cur.status in TERMINAL_JOB_STATUSES:
                break
            sleep_sec = 0.4 if idle_ticks < 5 else (0.8 if idle_ticks < 15 else 1.5)
            await asyncio.sleep(sleep_sec)

    return EventSourceResponse(_event_gen(), ping=15)
