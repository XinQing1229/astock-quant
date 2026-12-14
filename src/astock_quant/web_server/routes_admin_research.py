from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request

from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.common import open_admin_service, open_db, validate_account
from astock_quant.web_server.schemas import (
    AlphaModelItemDTO,
    AlphaModelsResponse,
    DeleteExperimentResponse,
    DiagnosticsResponse,
    ExperimentDatasetGroupDTO,
    ExperimentListResponse,
)

router = APIRouter()


@router.get("/alpha-models", response_model=AlphaModelsResponse)
def list_admin_alpha_models(request: Request) -> AlphaModelsResponse:
    """Return registered alpha models for the Research Lab selector, excluding deleted strategy lines."""
    db = open_db(request)
    svc = open_admin_service(request, db=db)
    repo = ReleaseRepository(db)
    deleted_keys = repo.get_deleted_strategy_keys()
    active_sk = repo.get_active_strategy_key()
    all_names, all_labels = svc.list_alpha_models(factor_lab_only=False)
    fl_names, _ = svc.list_alpha_models(factor_lab_only=True)
    fl_set = set(fl_names)
    visible_names = [name for name in all_names if name not in deleted_keys]
    visible_names.sort(key=lambda name: (0 if name == active_sk else 1))
    return AlphaModelsResponse(
        models=[
            AlphaModelItemDTO(
                name=name,
                label=all_labels.get(name, name),
                factor_lab_supported=(name in fl_set),
            )
            for name in visible_names
        ]
    )


@router.get("/data-range")
def get_admin_research_data_range(request: Request) -> dict[str, str | None]:
    """Return the local daily-bar date bounds used to guide research ranges."""
    svc = open_admin_service(request)
    earliest, latest = svc.get_global_bar_date_range()
    return {"earliest_date": earliest, "latest_date": latest}


@router.get("/diagnostics/{code}", response_model=DiagnosticsResponse)
def get_admin_symbol_diagnostics(
    request: Request,
    code: str,
    range: Literal["120d", "250d", "all"] = Query("120d"),
    source: Literal["release", "draft"] = Query("release"),
    account: str = Query("paper"),
    profile_name: Optional[str] = Query(None),
) -> DiagnosticsResponse:
    """Return OHLCV + MA/BOLL/MACD/RSI + signal/factor breakdown + position for a single symbol."""
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_service(request, db=db, source=source)
    try:
        payload = svc.build_symbol_diagnostics_payload(
            code,
            range_key=range,
            account=acct,
            profile_name=profile_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效标的编码: {exc}") from exc

    if payload is None:
        raise HTTPException(status_code=404, detail=f"未找到标的 {code.strip().upper()} 的本地日线数据")
    payload["source"] = source
    return DiagnosticsResponse(**payload)


@router.get("/experiments", response_model=ExperimentListResponse)
def list_admin_experiments(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    split_type: Optional[str] = Query(None),
    current_dataset_only: bool = Query(False),
) -> ExperimentListResponse:
    """List research experiments grouped by dataset_hash with DSR tracking."""
    svc = open_admin_service(request)
    cur_hash = svc.get_current_dataset_hash()
    exps = svc.list_experiments(
        limit=limit,
        split_type=split_type,
        current_dataset_only=current_dataset_only,
    )
    grouped: dict[str, list[Any]] = {}
    for exp in exps:
        params = exp.params or {}
        dv = params.get("data_version") if isinstance(params.get("data_version"), dict) else {}
        dhash = str(dv.get("dataset_hash") or params.get("dataset_hash") or "unknown")
        grouped.setdefault(dhash, []).append(exp)

    groups: list[ExperimentDatasetGroupDTO] = []
    for dhash, items in grouped.items():
        dsrs = [float(e.dsr) for e in items if e.dsr is not None]
        sharpes = [
            float(e.metrics["sharpe_ratio"])
            for e in items
            if isinstance(e.metrics, dict) and e.metrics.get("sharpe_ratio") is not None
        ]
        groups.append(
            ExperimentDatasetGroupDTO(
                dataset_hash=dhash,
                is_current_dataset=bool(cur_hash and dhash == cur_hash),
                count=len(items),
                best_dsr=max(dsrs) if dsrs else None,
                best_sharpe=max(sharpes) if sharpes else None,
                experiments=items,
            )
        )
    groups.sort(key=lambda g: (0 if g.is_current_dataset else 1, -g.count, g.dataset_hash))
    return ExperimentListResponse(
        current_dataset_hash=cur_hash,
        total=len(exps),
        experiments=exps,
        groups=groups,
    )


@router.delete("/experiments/{exp_id}", response_model=DeleteExperimentResponse)
def delete_admin_experiment(request: Request, exp_id: int) -> DeleteExperimentResponse:
    svc = open_admin_service(request)
    deleted = svc.delete_experiment(exp_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"实验记录不存在: #{exp_id}")
    return DeleteExperimentResponse(exp_id=exp_id, deleted=True)


@router.get("/paper-drift")
def get_admin_paper_drift_monitor(
    request: Request,
    account: str = Query("paper"),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    fill_mode: Literal["next_open", "next_vwap"] = Query("next_open"),
    source: Literal["release", "draft"] = Query("release"),
) -> dict[str, Any]:
    """Compare paper account realized NAV against shadow next_open backtest for drift & decay."""
    db = open_db(request)
    acct = validate_account(account, db)
    svc = open_admin_service(request, db=db, source=source)
    try:
        res = svc.run_paper_drift_monitor(
            account=acct,
            start_date=start_date,
            end_date=end_date,
            fill_mode=fill_mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return res.model_dump(mode="json")
