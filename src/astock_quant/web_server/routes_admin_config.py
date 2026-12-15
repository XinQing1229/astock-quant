from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response

from astock_quant.config import export_config_json_schema
from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    default_use_market_regime,
    detect_asset_type,
    normalize_code,
)
from astock_quant.data.universe import DEFENSIVE_ETFS
from astock_quant.models import (
    AssetType,
    ConfigDraft,
    ConfigRelease,
    JobStatus,
    ReleaseAuditEntry,
    ReleaseEvidencePack,
    ReleaseMeta,
    StrategyLineSummary,
    WatchlistItem,
)
from astock_quant.storage.maintenance import verify_sqlite_file
from astock_quant.storage.releases import (
    MissingActiveReleaseError,
    ReleaseRepository,
    ReleaseValidationError,
    RevisionConflictError,
)
from astock_quant.web_server.common import (
    mark_truncation_header,
    open_admin_service,
    open_db,
    open_queue,
)
from astock_quant.web_server.schemas import (
    ActivateStrategyRequest,
    AdminHealthResponse,
    DraftDiffResponse,
    DraftUniverseAddRequest,
    DraftUniverseDecoupleEtfsRequest,
    DraftUniverseDecoupleResponse,
    DraftUniverseRemoveRequest,
    DraftUniverseToggleRegimeRequest,
    DraftUpdateRequest,
    MaintenanceStateDTO,
    PublishReleaseRequest,
    RollbackReleaseRequest,
)

router = APIRouter()

_DEFENSIVE_ETF_CODES = {
    normalize_code(str(e["code"]), is_index=False) for e in DEFENSIVE_ETFS
}


@router.get("/health", response_model=AdminHealthResponse)
def get_admin_health(request: Request) -> AdminHealthResponse:
    """Return SQLite health, active release metadata, per-strategy lines, maintenance state, and job counts."""
    db_path = request.app.state.db_path
    ops_db_path = request.app.state.ops_db_path
    ok, _ = verify_sqlite_file(db_path, full_check=False)
    db = open_db(request)
    repo = ReleaseRepository(db)
    active_meta: ReleaseMeta | None = None
    active_sk = ""
    strategy_lines: list[StrategyLineSummary] = []
    try:
        active_sk = repo.get_active_strategy_key()
        releases = repo.list_releases(limit=50, strategy_key=active_sk)
        for r in releases:
            if r.is_global_active or r.is_active:
                active_meta = r
                break
        strategy_lines = repo.list_strategy_lines()
    except MissingActiveReleaseError:
        pass

    queue = open_queue(request)
    maint = queue.get_maintenance_state()
    queued = len(queue.list_jobs(status=JobStatus.QUEUED, limit=200))
    running = len(queue.list_jobs(status=JobStatus.RUNNING, limit=200))

    return AdminHealthResponse(
        status="maintenance" if maint["in_maintenance"] else ("ok" if ok else "degraded"),
        db_path=str(db_path),
        ops_db_path=str(ops_db_path),
        quick_check_ok=ok,
        schema_version=db.get_schema_version(),
        active_strategy_key=active_sk,
        active_release=active_meta,
        strategy_lines=strategy_lines,
        maintenance=MaintenanceStateDTO(**maint),
        queued_jobs=queued,
        running_jobs=running,
    )


@router.get("/strategies", response_model=list[StrategyLineSummary])
def list_admin_strategies(request: Request) -> list[StrategyLineSummary]:
    """List all isolated strategy lines with their independent active release & draft status."""
    db = open_db(request)
    return ReleaseRepository(db).list_strategy_lines(ensure_registered=True)


@router.post("/strategies/{strategy_key}/activate", response_model=ConfigRelease)
def activate_admin_strategy(
    request: Request,
    strategy_key: str,
    body: ActivateStrategyRequest | None = None,
) -> ConfigRelease:
    """Atomically switch the global active production strategy to `strategy_key`."""
    db = open_db(request)
    repo = ReleaseRepository(db)
    note = body.note.strip() if body is not None else ""
    try:
        return repo.set_active_strategy(strategy_key, note=note)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/config/schema")
def get_admin_config_schema() -> dict[str, Any]:
    """Export JSON Schema + UI grouping metadata for Strategy, RiskProfile, and Universe."""
    return export_config_json_schema()


@router.get("/draft", response_model=ConfigDraft)
def get_admin_draft(
    request: Request,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    try:
        return ReleaseRepository(db).get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/draft", response_model=ConfigDraft)
def update_admin_draft(
    request: Request,
    body: DraftUpdateRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        current = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    updates: dict[str, Any] = {}
    if body.strategy_json is not None:
        updates["strategy_json"] = body.strategy_json
    if body.profiles_json is not None:
        updates["profiles_json"] = body.profiles_json
    if body.universe_spec_json is not None:
        updates["universe_spec_json"] = body.universe_spec_json
    if body.resolved_universe_json is not None:
        updates["resolved_universe_json"] = body.resolved_universe_json

    updated = current.model_copy(update=updates) if updates else current
    try:
        return repo.save_draft(updated, expected_revision=body.expected_revision)
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/draft/reset", response_model=ConfigDraft)
def reset_admin_draft(
    request: Request,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    try:
        return ReleaseRepository(db).reset_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/draft/sync-etf-yaml", response_model=ConfigDraft)
def sync_admin_draft_etf_yaml(
    request: Request,
    draft_id: str = Query("default"),
    strategy_key: str = Query("etf_rotation"),
    expected_revision: int | None = Query(None),
    sync_resolved_universe: bool = Query(True),
) -> ConfigDraft:
    """Reload config/etf_strategy.yaml into the etf_rotation draft snapshot before publishing a new version."""
    db = open_db(request)
    try:
        return ReleaseRepository(db).sync_etf_yaml_to_draft(
            draft_id=draft_id,
            strategy_key=strategy_key,
            expected_revision=expected_revision,
            sync_resolved_universe=sync_resolved_universe,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/draft/diff", response_model=DraftDiffResponse)
def get_admin_draft_diff(
    request: Request,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> DraftDiffResponse:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        _, eff_sk = repo.resolve_draft_key(draft_id=draft_id, strategy_key=strategy_key)
        active = repo.get_active_release(strategy_key=eff_sk)
        draft = repo.get_draft(draft_id=draft_id, strategy_key=eff_sk)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    diff_items = repo.compute_draft_diff(draft, active)
    active_codes = {
        str(it.get("code", ""))
        for it in active.resolved_universe_json
        if it.get("enabled", True) and it.get("code")
    }
    draft_codes = {
        str(it.get("code", ""))
        for it in draft.resolved_universe_json
        if it.get("enabled", True) and it.get("code")
    }
    added = sorted(draft_codes - active_codes)
    removed = sorted(active_codes - draft_codes)

    held_codes: set[str] = set()
    for acct_row in db.list_accounts(active_only=True):
        acct_name = str(acct_row["account"])
        for pos in db.list_positions(acct_name):
            if pos.total_shares > 0:
                held_codes.add(pos.code)
    protected_warning = sorted(held_codes - draft_codes)

    return DraftDiffResponse(
        draft_id=draft.draft_id,
        strategy_key=draft.strategy_key,
        draft_revision=draft.revision,
        base_release_id=draft.base_release_id,
        active_release_id=active.release_id,
        active_version_tag=active.version_tag,
        total_changes=len(diff_items),
        items=diff_items,
        universe_added=added,
        universe_removed=removed,
        protected_holdings_warning=protected_warning,
    )


@router.get("/releases", response_model=list[ReleaseMeta])
def list_admin_releases(
    request: Request,
    response: Response,
    limit: int = Query(50, ge=1, le=200),
    strategy_key: str | None = Query(None),
    all_strategies: bool = Query(False),
) -> list[ReleaseMeta]:
    """List immutable configuration releases ordered newest-first (per-strategy by default)."""
    db = open_db(request)
    items = ReleaseRepository(db).list_releases(
        limit=limit,
        strategy_key=strategy_key,
        all_strategies=all_strategies,
    )
    return mark_truncation_header(response, items, limit, endpoint="/api/admin/releases", request=request)


@router.get("/releases/audit", response_model=list[ReleaseAuditEntry])
def list_admin_release_audit(
    request: Request,
    response: Response,
    limit: int = Query(100, ge=1, le=500),
    strategy_key: str | None = Query(None),
) -> list[ReleaseAuditEntry]:
    db = open_db(request)
    items = ReleaseRepository(db).list_audit_log(limit=limit, strategy_key=strategy_key)
    return mark_truncation_header(response, items, limit, endpoint="/api/admin/releases/audit", request=request)


@router.get("/releases/l5-gate", response_model=ReleaseEvidencePack)
def get_admin_release_l5_gate(
    request: Request,
    source: Literal["draft", "release"] = Query("draft"),
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
    release_id: int | None = Query(None),
    experiment_id: int | None = Query(None),
    account: str = Query("paper"),
    start_date: str | None = Query(None),
    end_date: str | None = Query(None),
    min_soak_days: int = Query(20, ge=1, le=250),
) -> ReleaseEvidencePack:
    """Build read-only L5 Research Evidence Pack & Paper Soak gate evaluation."""
    db = open_db(request)
    svc = open_admin_service(
        request, db=db, source=source, draft_id=draft_id, strategy_key=strategy_key
    )
    try:
        return svc.build_release_evidence_pack(
            source=source,
            draft_id=draft_id,
            strategy_key=strategy_key,
            release_id=release_id,
            experiment_id=experiment_id,
            account=account,
            start_date=start_date,
            end_date=end_date,
            min_soak_days=min_soak_days,
        )
    except (MissingActiveReleaseError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/releases/publish", response_model=ConfigRelease)
def publish_admin_release(
    request: Request,
    body: PublishReleaseRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigRelease:
    db = open_db(request)
    repo = ReleaseRepository(db)
    if body.enforce_l5:
        svc = open_admin_service(
            request, db=db, source="draft", draft_id=draft_id, strategy_key=strategy_key
        )
        try:
            pack = svc.build_release_evidence_pack(
                source="draft",
                draft_id=draft_id,
                strategy_key=strategy_key,
                experiment_id=body.experiment_id,
                min_soak_days=body.min_soak_days,
            )
        except (MissingActiveReleaseError, ValueError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if not pack.l5_gate.passed:
            raise HTTPException(status_code=400, detail=pack.l5_gate.summary)
    try:
        return repo.publish_draft(
            note=body.note.strip(),
            expected_revision=body.expected_revision,
            expected_active_release_id=body.expected_active_release_id,
            draft_id=draft_id,
            strategy_key=strategy_key,
            activate_strategy=body.activate_strategy,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ReleaseValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/releases/{release_id}", response_model=ConfigRelease)
def get_admin_release(request: Request, release_id: int) -> ConfigRelease:
    db = open_db(request)
    rel = ReleaseRepository(db).get_release(release_id)
    if rel is None:
        raise HTTPException(status_code=404, detail=f"发布版本不存在: #{release_id}")
    return rel


@router.post("/releases/{release_id}/rollback", response_model=ConfigRelease)
def rollback_admin_release(
    request: Request,
    release_id: int,
    body: RollbackReleaseRequest,
) -> ConfigRelease:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        return repo.rollback_to_release(
            target_release_id=release_id,
            note=body.note.strip(),
            expected_active_release_id=body.expected_active_release_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/draft/universe/add", response_model=ConfigDraft)
def add_draft_universe_symbol(
    request: Request,
    body: DraftUniverseAddRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        norm = normalize_code(body.code.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效标的编码: {exc}") from exc

    atype = detect_asset_type(norm)
    inst = db.get_instrument(norm)
    resolved_name = body.name.strip() or (inst.name if inst and inst.name else norm)
    norm_bm = ""
    if body.benchmark_code.strip():
        try:
            norm_bm = normalize_code(body.benchmark_code.strip(), is_index=True)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"无效基准编码: {exc}") from exc

    item = WatchlistItem(
        code=norm,
        name=resolved_name,
        asset_type=atype,
        limit_pct=(
            body.limit_pct
            if body.limit_pct is not None
            else default_limit_pct(norm, atype, resolved_name)
        ),
        use_market_regime=(
            body.use_market_regime
            if body.use_market_regime is not None
            else default_use_market_regime(norm, atype)
        ),
        enabled=True,
        notes=body.notes.strip(),
        benchmark_code=norm_bm,
    )

    try:
        draft = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    new_items = [
        dict(it) for it in draft.resolved_universe_json if str(it.get("code", "")) != norm
    ]
    new_items.append(item.model_dump(mode="json"))

    try:
        saved = repo.save_draft(
            draft.model_copy(update={"resolved_universe_json": new_items}),
            expected_revision=body.expected_revision,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.upsert_instrument(
        build_instrument_meta(
            code=norm,
            name=resolved_name,
            asset_type=atype,
            limit_pct=item.limit_pct,
            benchmark_code=norm_bm,
        ),
        overwrite_manual_fields=False,
    )
    return saved


@router.post("/draft/universe/remove", response_model=ConfigDraft)
def remove_draft_universe_symbol(
    request: Request,
    body: DraftUniverseRemoveRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        norm = normalize_code(body.code.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效标的编码: {exc}") from exc

    try:
        draft = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    new_items = [
        dict(it) for it in draft.resolved_universe_json if str(it.get("code", "")) != norm
    ]
    if len(new_items) == len(draft.resolved_universe_json):
        raise HTTPException(status_code=404, detail=f"草稿股票池中未找到标的: {norm}")

    try:
        return repo.save_draft(
            draft.model_copy(update={"resolved_universe_json": new_items}),
            expected_revision=body.expected_revision,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/draft/universe/toggle-regime", response_model=ConfigDraft)
def toggle_draft_universe_regime(
    request: Request,
    body: DraftUniverseToggleRegimeRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> ConfigDraft:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        norm = normalize_code(body.code.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"无效标的编码: {exc}") from exc

    try:
        draft = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    found = False
    new_items: list[dict[str, Any]] = []
    for raw in draft.resolved_universe_json:
        item = dict(raw)
        if str(item.get("code", "")) == norm:
            found = True
            cur_val = bool(item.get("use_market_regime", True))
            item["use_market_regime"] = (
                bool(body.use_market_regime)
                if body.use_market_regime is not None
                else (not cur_val)
            )
        new_items.append(item)

    if not found:
        raise HTTPException(status_code=404, detail=f"草稿股票池中未找到标的: {norm}")

    try:
        return repo.save_draft(
            draft.model_copy(update={"resolved_universe_json": new_items}),
            expected_revision=body.expected_revision,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/draft/universe/decouple-etfs", response_model=DraftUniverseDecoupleResponse)
def decouple_draft_universe_etfs(
    request: Request,
    body: DraftUniverseDecoupleEtfsRequest,
    draft_id: str = Query("default"),
    strategy_key: str | None = Query(None),
) -> DraftUniverseDecoupleResponse:
    db = open_db(request)
    repo = ReleaseRepository(db)
    try:
        draft = repo.get_draft(draft_id=draft_id, strategy_key=strategy_key)
    except MissingActiveReleaseError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    new_items: list[dict[str, Any]] = []
    removed_count = 0
    kept_defensive = 0
    for raw in draft.resolved_universe_json:
        item = dict(raw)
        code = str(item.get("code", ""))
        atype = str(item.get("asset_type", "")).upper()
        if atype == AssetType.ETF.value:
            if body.keep_defensive_only and code in _DEFENSIVE_ETF_CODES:
                kept_defensive += 1
                new_items.append(item)
            else:
                removed_count += 1
        else:
            new_items.append(item)

    new_spec = dict(draft.universe_spec_json or {})
    new_spec["defensive_etfs_only"] = bool(body.keep_defensive_only)
    try:
        saved = repo.save_draft(
            draft.model_copy(
                update={
                    "universe_spec_json": new_spec,
                    "resolved_universe_json": new_items,
                }
            ),
            expected_revision=body.expected_revision,
        )
    except RevisionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return DraftUniverseDecoupleResponse(
        draft=saved,
        removed_count=removed_count,
        kept_defensive_count=kept_defensive,
    )
