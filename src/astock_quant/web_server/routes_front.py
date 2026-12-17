from __future__ import annotations

import logging
import threading
from typing import Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse

from astock_quant.models import (
    AccountMeta,
    AsyncJobRecord,
    ConfirmTradesRequest,
    ConfirmTradesResponse,
    DecisionReport,
    FrontDecisionDTO,
    FrontSymbolDetailDTO,
    FrontSymbolSearchItemDTO,
    JobStatus,
    OrderConfirmationRecord,
    SkipOrderRequest,
)
from astock_quant.service import QuantService
from astock_quant.storage.releases import (
    MissingActiveReleaseError,
    ReleaseRepository,
    RevisionConflictError,
)
from astock_quant.core.time_utils import today_cn_str
from astock_quant.web_server.common import (
    get_job_or_404,
    open_account_release_service,
    open_db,
    open_queue,
    open_release_service,
    stream_job_events_response,
    validate_account,
)
from astock_quant.web_server.schemas import (
    RefreshDecisionRequest,
    RefreshDecisionResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/front", tags=["front"])

_COLD_START_LOCKS_GUARD = threading.Lock()
_COLD_START_LOCKS: dict[tuple[str, str, str], threading.Lock] = {}


def _get_cold_start_lock(db_path: str, account: str, mode: str, release_id: int | None = None) -> threading.Lock:
    del release_id  # Bounded key space per (db_path, account, mode) to prevent unbounded lock growth across releases.
    key = (db_path, account, mode)
    with _COLD_START_LOCKS_GUARD:
        lock = _COLD_START_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _COLD_START_LOCKS[key] = lock
        return lock


@router.get("/accounts", response_model=list[AccountMeta])
def list_front_accounts(
    request: Request,
    include_archived: bool = Query(False),
) -> list[AccountMeta]:
    """List accounts visible on the front desk (active accounts by default)."""
    db = open_db(request)
    svc = open_release_service(request, db)
    return svc.list_account_metas(active_only=not include_archived)


@router.get("/decision", response_model=FrontDecisionDTO)
def get_front_decision(
    request: Request,
    account: str = Query("paper"),
    mode: Literal["preclose", "review"] = Query("preclose"),
    strict_release: bool = Query(False),
) -> FrontDecisionDTO:
    """Return slim FrontDecisionDTO (< 100 KB) for the account's bound release."""
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_account_release_service(request, acct, db)
    acct_row = db.get_account(acct)
    eff_profile = str(acct_row["profile_name"]) if (acct_row and acct_row.get("profile_name")) else None

    report = svc.get_cached_decision(account=acct, mode=mode, profile_name=eff_profile)
    if report is None:
        raw = db.get_latest_signal_report(
            acct, mode=mode, profile_name=eff_profile, release_id=svc.release_id
        )
        if raw is not None:
            try:
                report = DecisionReport.model_validate(raw)
            except Exception as exc:
                logger.warning("Failed to parse stored decision report: %s", exc)
                report = None

    if report is None and not strict_release:
        raw_prev = db.get_latest_signal_report(acct, mode=mode, release_id=None)
        if raw_prev is not None:
            try:
                parsed_prev = DecisionReport.model_validate(raw_prev)
                if parsed_prev.release_id is not None and int(parsed_prev.release_id) > 0:
                    report = parsed_prev
            except Exception as exc:
                logger.warning("Failed to parse stored fallback decision report: %s", exc)

    if report is None:
        lock = _get_cold_start_lock(str(db.db_path), acct, mode, svc.release_id)
        with lock:
            report = svc.get_cached_decision(account=acct, mode=mode, profile_name=eff_profile)
            if report is None:
                try:
                    report = svc.generate_decision(
                        account=acct,
                        mode=mode,
                        profile_name=eff_profile,
                        save_report=True,
                        update_nav=False,
                        notify=False,
                        auto_sync=False,
                        auto_sync_stale=False,
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=404,
                        detail=f"暂无可用的 {mode} 决策快照，请先同步行情或触发刷新：{exc}",
                    ) from exc

    return svc.build_front_decision_dto(report, top_n=15)


@router.get("/symbols/search", response_model=list[FrontSymbolSearchItemDTO])
def search_front_symbols(
    request: Request,
    q: str = Query(""),
    account: str = Query("paper"),
    mode: Literal["preclose", "review"] = Query("preclose"),
    limit: int = Query(20, ge=1, le=100),
) -> list[FrontSymbolSearchItemDTO]:
    """Search stocks/ETFs by code, name, or industry with latest score and limit price."""
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_account_release_service(request, acct, db)
    return svc.search_front_symbols(q, account=acct, mode=mode, limit=limit)


@router.get("/decision/symbol/{code}", response_model=FrontSymbolDetailDTO)
def get_front_symbol_detail(
    request: Request,
    code: str,
    account: str = Query("paper"),
    mode: Literal["preclose", "review"] = Query("preclose"),
    live_quote: bool = Query(False),
) -> FrontSymbolDetailDTO:
    """Return on-demand single-symbol score, suggested limit price, stop levels, factor scores, and reasons."""
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_account_release_service(request, acct, db)
    try:
        dto = svc.get_symbol_diagnostics_dto(
            code,
            account=acct,
            mode=mode,
            live_quote=live_quote,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if dto is None:
        raise HTTPException(status_code=404, detail=f"未找到标的 {code} 的本地行情与诊断信号")
    return dto


@router.post("/decision/refresh", response_model=RefreshDecisionResponse)
def refresh_front_decision(
    request: Request,
    body: RefreshDecisionRequest,
) -> RefreshDecisionResponse:
    """Trigger single-flight async 14:30 preclose refresh bound to the account's resolved release."""
    db = open_db(request)
    acct = validate_account(body.account, db)
    try:
        active = QuantService.resolve_account_release(db, acct)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    trade_date = today_cn_str()
    force_tag = ":force" if body.force_rebalance else ""
    dedupe_key = f"{body.mode}:{acct}:{trade_date}:{active.release_id}{force_tag}"
    queue = open_queue(request)
    is_etf = active.strategy_key == "etf_rotation"
    job, created = queue.enqueue(
        "preclose_refresh",
        payload={
            "account": acct,
            "mode": body.mode,
            "release_id": active.release_id,
            "strategy_key": active.strategy_key,
            "auto_sync_stale": body.auto_sync_stale,
            "force_data_gate": body.force_data_gate,
            "force_rebalance": body.force_rebalance,
        },
        dedupe_key=dedupe_key,
        cooldown_sec=5.0 if is_etf else 30.0,
    )
    return RefreshDecisionResponse(
        job_id=job.job_id,
        status=job.status,
        reused=not created,
        dedupe_key=dedupe_key,
        release_id=active.release_id,
        version_tag=active.version_tag,
    )


@router.get("/decision/refresh/active", response_model=Optional[AsyncJobRecord])
def get_active_front_refresh(
    request: Request,
    account: str = Query("paper"),
    mode: Literal["preclose", "review"] = Query("preclose"),
) -> Optional[AsyncJobRecord]:
    """Return the latest queued/running preclose_refresh job for (account, mode), or None."""
    db = open_db(request)
    acct = validate_account(account, db)
    queue = open_queue(request)
    for job in queue.list_jobs(job_type="preclose_refresh", limit=20):
        if job.status not in (JobStatus.QUEUED, JobStatus.RUNNING):
            continue
        payload = job.payload or {}
        job_acct = str(payload.get("account", "paper"))
        job_mode = str(payload.get("mode", "preclose"))
        if job_acct == acct and job_mode == mode:
            return job
    return None


@router.get("/jobs/{job_id}", response_model=AsyncJobRecord)
def get_front_job(request: Request, job_id: str) -> AsyncJobRecord:
    """Poll single async job status."""
    return get_job_or_404(request, job_id)


@router.get("/jobs/{job_id}/events")
async def stream_front_job_events(request: Request, job_id: str) -> EventSourceResponse:
    """Stream SSE progress events for a front-desk refresh job until terminal status."""
    return await stream_job_events_response(request, job_id)


@router.post("/trades/confirm", response_model=ConfirmTradesResponse)
def confirm_front_trades(
    request: Request,
    body: ConfirmTradesRequest,
) -> ConfirmTradesResponse:
    """Atomically confirm filled trades with release guard, preview lock, lot/overfill checks, and idempotency."""
    if not body.entries:
        raise HTTPException(status_code=400, detail="entries 不能为空")

    db = open_db(request)
    acct = validate_account(body.account, db)
    svc = open_account_release_service(request, acct, db)
    try:
        actual_rel: int | None = QuantService.resolve_account_release(db, acct).release_id
    except MissingActiveReleaseError:
        actual_rel = ReleaseRepository(db).get_active_release_id()
    if actual_rel is None or int(actual_rel) != int(body.expected_active_release_id):
        raise HTTPException(
            status_code=409,
            detail=(
                f"活跃发布版本已变更（当前快照为 release #{body.expected_active_release_id}，"
                f"线上最新为 #{actual_rel}），请先点击「按新版本重算」更新决策后再确认成交。"
            ),
            headers={"X-Error-Code": "RELEASE_CONFLICT"},
        )

    # Block confirmation if the matching preclose report is still in pre-14:30 intraday preview mode.
    raw_rep = db.get_signal_report_for_date(
        acct,
        body.trade_date,
        mode="preclose",
        release_id=int(body.expected_active_release_id),
    )
    if raw_rep is not None:
        try:
            rep = DecisionReport.model_validate(raw_rep)
            if rep.is_intraday_preview:
                raise HTTPException(
                    status_code=409,
                    detail="当前快照处于 14:30 前盘中预览态（is_intraday_preview=true），已锁定禁止确认成交。",
                )
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Failed to validate preclose report for preview guard: %s", exc)
            if not isinstance(raw_rep, dict) or bool(raw_rep.get("is_intraday_preview", True)):
                raise HTTPException(
                    status_code=409,
                    detail="当前快照校验失败或处于盘中预览态，已保守锁定禁止确认成交，请先重新刷新决策快照。",
                ) from exc

    try:
        return svc.confirm_trades_batch(
            account=acct,
            trade_date=body.trade_date,
            entries=body.entries,
            submission_batch_uuid=body.submission_batch_uuid,
            expected_active_release_id=body.expected_active_release_id,
        )
    except RevisionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
            headers={"X-Error-Code": "RELEASE_CONFLICT"},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/orders/skip", response_model=OrderConfirmationRecord)
def skip_front_order(
    request: Request,
    body: SkipOrderRequest,
) -> OrderConfirmationRecord:
    """Idempotently mark an actionable preclose order as skipped."""
    db = open_db(request)
    acct = validate_account(body.account, db)
    svc = open_account_release_service(request, acct, db)
    try:
        return svc.skip_preclose_order(
            account=acct,
            trade_date=body.trade_date,
            code=body.code,
            side=body.side,
            expected_active_release_id=body.expected_active_release_id,
            reason=body.reason,
        )
    except RevisionConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=str(exc),
            headers={"X-Error-Code": "RELEASE_CONFLICT"},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
