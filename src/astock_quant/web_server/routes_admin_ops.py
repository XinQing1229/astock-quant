from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sse_starlette.sse import EventSourceResponse

from astock_quant.jobs.registry import JobType, resolve_job_spec
from astock_quant.models import AsyncJobRecord, DataQualityReport, JobStatus
from astock_quant.storage.maintenance import (
    restore_database_from_backup,
    validate_backup_dest_path,
)
from astock_quant.core.time_utils import CN_TZ
from astock_quant.web_server.common import (
    get_job_or_404,
    mark_truncation_header,
    open_admin_service,
    open_queue,
    prevalidate_backup_file,
    resolve_backup_dir,
    stream_job_events_response,
)
from astock_quant.web_server.schemas import (
    AdminJobCancelResponse,
    AdminJobSubmitRequest,
    AdminJobSubmitResponse,
    BackupFileEntry,
    DataHealthResponse,
    DataRestoreRequest,
    DataRestoreResponse,
)
from astock_quant.web_server.supervisor import is_supervisor_running

router = APIRouter()


@router.get("/data/health", response_model=DataHealthResponse)
def get_admin_data_health(request: Request) -> DataHealthResponse:
    svc = open_admin_service(request)
    return DataHealthResponse(**svc.check_database_health())


@router.get("/data/audit", response_model=DataQualityReport)
def get_admin_data_audit(
    request: Request,
    mode: Literal["database", "preclose"] = Query("database"),
    reference_date: Optional[str] = Query(None),
) -> DataQualityReport:
    svc = open_admin_service(request)
    if mode == "preclose":
        return svc.audit_preclose_readiness(reference_date=reference_date)
    return svc.audit_data_quality()


@router.get("/data/backups", response_model=list[BackupFileEntry])
def list_admin_backups(request: Request) -> list[BackupFileEntry]:
    bdir = resolve_backup_dir(request)
    if not bdir.exists():
        return []
    entries: list[BackupFileEntry] = []
    for p in sorted(bdir.glob("*.db"), key=lambda f: f.stat().st_mtime, reverse=True):
        st = p.stat()
        entries.append(
            BackupFileEntry(
                filename=p.name,
                path=str(p),
                size_bytes=int(st.st_size),
                modified_at=datetime.fromtimestamp(st.st_mtime, tz=CN_TZ).isoformat(),
            )
        )
    return entries


@router.post("/data/backup", response_model=BackupFileEntry)
def create_admin_backup(request: Request) -> BackupFileEntry:
    svc = open_admin_service(request)
    bpath = svc.backup_database()
    st = bpath.stat()
    return BackupFileEntry(
        filename=bpath.name,
        path=str(bpath),
        size_bytes=int(st.st_size),
        modified_at=datetime.fromtimestamp(st.st_mtime, tz=CN_TZ).isoformat(),
    )


@router.post("/data/restore", response_model=DataRestoreResponse)
def restore_admin_database(
    request: Request,
    body: DataRestoreRequest,
) -> DataRestoreResponse:
    """Safely pre-validate backup integrity/schema/path and perform supervisor-orchestrated or inline cold restore."""
    backup_dir = resolve_backup_dir(request)
    backup_path = prevalidate_backup_file(body.backup_path, allowed_dir=backup_dir)
    queue = open_queue(request)

    if is_supervisor_running(request.app.state.db_path):
        job, _ = queue.enqueue(
            JobType.DATA_RESTORE.value,
            payload={"backup_path": str(backup_path)},
        )
        return DataRestoreResponse(
            restored_from=str(backup_path),
            target_db=str(request.app.state.db_path),
            safety_backup="",
            quick_check="scheduled",
            mode="supervisor",
            job_id=job.job_id,
        )

    queue.set_maintenance_mode(True, reason=f"正在从 {backup_path.name} 执行安全冷恢复")
    try:
        res = restore_database_from_backup(
            request.app.state.db_path,
            backup_path,
            safety_backup_dir=backup_dir,
            require_schema_compatible=True,
            allowed_dir=backup_dir,
        )
        return DataRestoreResponse(**res, mode="inline")
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"数据库恢复失败: {exc}") from exc
    finally:
        queue.set_maintenance_mode(False, reason="")


@router.get("/jobs", response_model=list[AsyncJobRecord])
def list_admin_jobs(
    request: Request,
    response: Response,
    status: Optional[JobStatus] = Query(None),
    job_type: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
) -> list[AsyncJobRecord]:
    """List async jobs from isolated ops.db."""
    queue = open_queue(request)
    items = queue.list_jobs(status=status, job_type=job_type, limit=limit)
    return mark_truncation_header(response, items, limit, endpoint="/api/admin/jobs", request=request)


@router.post("/jobs", response_model=AdminJobSubmitResponse)
def submit_admin_job(
    request: Request,
    body: AdminJobSubmitRequest,
) -> AdminJobSubmitResponse:
    """Enqueue an async background job in ops.db with canonical lock_class enforcement and restore validation."""
    spec = resolve_job_spec(body.job_type)
    if spec is None:
        raise HTTPException(status_code=400, detail=f"不支持的后台任务类型: {body.job_type!r}")
    if spec.canonical_type == JobType.DATA_RESTORE:
        backup_path = str((body.payload or {}).get("backup_path") or "").strip()
        if not backup_path:
            raise HTTPException(status_code=400, detail="恢复任务缺少 backup_path 参数")
        prevalidate_backup_file(backup_path, allowed_dir=resolve_backup_dir(request))
    elif spec.canonical_type == JobType.DATA_BACKUP:
        dest_raw = (body.payload or {}).get("dest_path")
        if dest_raw is not None and str(dest_raw).strip():
            try:
                validate_backup_dest_path(str(dest_raw), allowed_dir=resolve_backup_dir(request))
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    queue = open_queue(request)
    job, created = queue.enqueue(
        body.job_type,
        payload=body.payload,
        lock_class=spec.lock_class,
        dedupe_key=body.dedupe_key,
        cooldown_sec=body.cooldown_sec,
    )
    return AdminJobSubmitResponse(job=job, created=created)


@router.get("/jobs/{job_id}", response_model=AsyncJobRecord)
def get_admin_job(request: Request, job_id: str) -> AsyncJobRecord:
    return get_job_or_404(request, job_id)


@router.get("/jobs/{job_id}/events")
async def stream_admin_job_events(request: Request, job_id: str) -> EventSourceResponse:
    return await stream_job_events_response(request, job_id)


@router.post("/jobs/{job_id}/cancel", response_model=AdminJobCancelResponse)
def cancel_admin_job(request: Request, job_id: str) -> AdminJobCancelResponse:
    queue = open_queue(request)
    job = queue.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
    cancelled = queue.cancel_job(job_id)
    updated = queue.get_job(job_id)
    return AdminJobCancelResponse(
        job_id=job_id,
        cancelled=cancelled,
        status=updated.status if updated is not None else None,
    )
