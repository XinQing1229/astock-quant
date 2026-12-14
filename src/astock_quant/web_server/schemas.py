from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from astock_quant.config import FeeConfig
from astock_quant.models import (
    AccountMeta,
    AccountSummary,
    AssetType,
    AsyncJobRecord,
    CashFlowRecord,
    ConfigDraft,
    ConfigRelease,
    ConfirmOrderEntry,
    ConfirmTradesRequest,
    ConfirmTradesResponse,
    CorporateAction,
    DataQualityReport,
    DraftDiffItem,
    ExperimentRecord,
    FrontDecisionDTO,
    FrontSymbolDetailDTO,
    JobLockClass,
    JobStatus,
    OrderConfirmationRecord,
    OrderSide,
    PaperAccountComparisonRow,
    Position,
    ReleaseAuditEntry,
    ReleaseEvidencePack,
    ReleaseMeta,
    SignalResult,
    SkipOrderRequest,
    StrategyLineSummary,
    TradeRecord,
)


class RefreshDecisionRequest(BaseModel):
    account: str = "paper"
    mode: Literal["preclose"] = "preclose"
    auto_sync_stale: bool = True
    force_data_gate: bool = False
    force_rebalance: bool = False


class RefreshDecisionResponse(BaseModel):
    job_id: str
    status: JobStatus
    reused: bool
    dedupe_key: str
    release_id: int
    version_tag: str


class AdminJobSubmitRequest(BaseModel):
    job_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    lock_class: JobLockClass | None = None
    dedupe_key: str | None = None
    cooldown_sec: float = 0.0


class AdminJobSubmitResponse(BaseModel):
    job: AsyncJobRecord
    created: bool


class AdminJobCancelResponse(BaseModel):
    job_id: str
    cancelled: bool
    status: JobStatus | None = None


class MaintenanceStateDTO(BaseModel):
    in_maintenance: bool = False
    reason: str = ""
    updated_at: str = ""


class AdminHealthResponse(BaseModel):
    status: str
    db_path: str
    ops_db_path: str
    quick_check_ok: bool
    schema_version: int
    active_strategy_key: str = ""
    active_release: ReleaseMeta | None = None
    strategy_lines: list[StrategyLineSummary] = Field(default_factory=list)
    maintenance: MaintenanceStateDTO
    queued_jobs: int = 0
    running_jobs: int = 0


# ---------- P2: Release Center & Draft Governance ----------


class ActivateStrategyRequest(BaseModel):
    note: str = ""


class DraftUpdateRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    strategy_json: dict[str, Any] | None = None
    profiles_json: dict[str, Any] | None = None
    universe_spec_json: dict[str, Any] | None = None
    resolved_universe_json: list[dict[str, Any]] | None = None


class DraftDiffResponse(BaseModel):
    draft_id: str = "default"
    strategy_key: str = ""
    draft_revision: int
    base_release_id: int
    active_release_id: int
    active_version_tag: str
    total_changes: int
    items: list[DraftDiffItem] = Field(default_factory=list)
    universe_added: list[str] = Field(default_factory=list)
    universe_removed: list[str] = Field(default_factory=list)
    protected_holdings_warning: list[str] = Field(default_factory=list)


class PublishReleaseRequest(BaseModel):
    note: str = Field(min_length=1, max_length=500)
    expected_revision: int = Field(ge=1)
    expected_active_release_id: int | None = None
    activate_strategy: bool = False
    enforce_l5: bool = False
    experiment_id: int | None = None
    min_soak_days: int = Field(default=20, ge=1, le=250)


class RollbackReleaseRequest(BaseModel):
    note: str = ""
    expected_active_release_id: int | None = None


# ---------- P2: Draft Universe Management ----------


class DraftUniverseAddRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    code: str = Field(min_length=1)
    name: str = ""
    use_market_regime: bool | None = None
    limit_pct: float | None = Field(default=None, gt=0.0, le=0.5)
    benchmark_code: str = ""
    notes: str = ""


class DraftUniverseRemoveRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    code: str = Field(min_length=1)


class DraftUniverseToggleRegimeRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    code: str = Field(min_length=1)
    use_market_regime: bool | None = None


class DraftUniverseDecoupleEtfsRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    keep_defensive_only: bool = True


class DraftUniverseDecoupleResponse(BaseModel):
    draft: ConfigDraft
    removed_count: int
    kept_defensive_count: int


# ---------- P2: Data Ops & Safe Restore ----------


class DataHealthResponse(BaseModel):
    db_path: str
    quick_check_ok: bool
    quick_check: str
    schema_version: int
    db_size_bytes: int
    wal_size_bytes: int
    latest_trading_date: str = ""
    table_stats: dict[str, int] = Field(default_factory=dict)


class BackupFileEntry(BaseModel):
    filename: str
    path: str
    size_bytes: int
    modified_at: str


class DataRestoreRequest(BaseModel):
    backup_path: str = Field(min_length=1)


class DataRestoreResponse(BaseModel):
    restored_from: str
    target_db: str
    safety_backup: str = ""
    quick_check: str = "ok"
    mode: str = "inline"
    job_id: str | None = None


# ---------- P2: Dual-Ledger Management ----------


class AdminAccountSummaryResponse(BaseModel):
    summary: AccountSummary
    fees: FeeConfig
    hard_stops: dict[str, float | None] = Field(default_factory=dict)


class NavPointDTO(BaseModel):
    trade_date: str
    cash: float = 0.0
    market_value: float = 0.0
    total_equity: float = 0.0
    daily_return: float = 0.0
    cum_return: float = 0.0
    total_shares: float = 0.0
    unit_nav: float = 1.0


class ImportPositionRequest(BaseModel):
    code: str = Field(min_length=1)
    name: str = ""
    asset_type: AssetType | None = None
    shares: int = Field(gt=0)
    avg_cost: float = Field(gt=0.0)
    entry_date: str = Field(min_length=10, max_length=10)
    set_cash: float | None = Field(default=None, ge=0.0)
    entry_atr: float = Field(default=0.0, ge=0.0)
    peak_price: float | None = Field(default=None, gt=0.0)
    available_shares: int | None = Field(default=None, ge=0)


class AdjustCashRequest(BaseModel):
    new_cash: float = Field(ge=0.0)
    new_initial_capital: float | None = Field(default=None, gt=0.0)


class RecordCashFlowRequest(BaseModel):
    flow_date: str = Field(min_length=10, max_length=10)
    amount: float
    note: str = ""


class RecordTradeRequest(BaseModel):
    trade_date: str = Field(min_length=10, max_length=10)
    code: str = Field(min_length=1)
    side: OrderSide
    shares: int = Field(gt=0)
    price: float = Field(gt=0.0)
    name: str = ""
    entry_atr: float = Field(default=0.0, ge=0.0)
    custom_fee: float | None = Field(default=None, ge=0.0)
    note: str = ""
    override_t1: bool = False


class ApplyPendingCARequest(BaseModel):
    code: str = Field(min_length=1)
    ex_date: str = Field(min_length=10, max_length=10)


class ManualCARequest(BaseModel):
    code: str = Field(min_length=1)
    cash_dividend_per_share: float = Field(default=0.0, ge=0.0)
    bonus_shares_ratio: float = Field(default=0.0, ge=0.0)
    trade_date: str = ""
    note: str = ""


class ResetAccountRequest(BaseModel):
    initial_capital: float | None = Field(default=None, gt=0.0)


class CreatePaperAccountRequest(BaseModel):
    account: str = Field(min_length=1, max_length=64)
    label: str = Field(default="", max_length=80)
    initial_capital: float = Field(default=100000.0, gt=0.0)
    strategy_key: str | None = None
    release_id: int | None = None
    profile_name: str | None = None
    auto_fill_mode: Literal["manual", "preclose_ref", "review_close", "next_open_catchup"] = "manual"


class UpdateAccountConfigRequest(BaseModel):
    label: str | None = Field(default=None, max_length=80)
    strategy_key: str | None = None
    release_id: int | None = None
    profile_name: str | None = None
    auto_fill_mode: Literal["manual", "preclose_ref", "review_close", "next_open_catchup"] | None = None
    status: Literal["active", "archived"] | None = None
    clear_strategy_key: bool = False
    clear_release_id: bool = False
    clear_profile_name: bool = False


# ---------- P3: Diagnostics, Alpha Models & Experiment Tracking ----------


class DiagnosticBarDTO(BaseModel):
    trade_date: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    ma5: float | None = None
    ma10: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    boll_upper: float | None = None
    boll_mid: float | None = None
    boll_lower: float | None = None
    macd_dif: float | None = None
    macd_dea: float | None = None
    macd_hist: float | None = None
    rsi14: float | None = None


class DiagnosticsResponse(BaseModel):
    code: str
    name: str
    asset_type: str
    source: Literal["release", "draft"] = "release"
    version_tag: str = ""
    account: str = "paper"
    range: Literal["120d", "250d", "all"] = "120d"
    total_bars: int = 0
    bars: list[DiagnosticBarDTO] = Field(default_factory=list)
    signal: SignalResult | None = None
    position: Position | None = None


class AlphaModelItemDTO(BaseModel):
    name: str
    label: str
    factor_lab_supported: bool = True


class AlphaModelsResponse(BaseModel):
    models: list[AlphaModelItemDTO] = Field(default_factory=list)


class ExperimentDatasetGroupDTO(BaseModel):
    dataset_hash: str
    is_current_dataset: bool = False
    count: int = 0
    best_dsr: float | None = None
    best_sharpe: float | None = None
    experiments: list[ExperimentRecord] = Field(default_factory=list)


class ExperimentListResponse(BaseModel):
    current_dataset_hash: str = ""
    total: int = 0
    experiments: list[ExperimentRecord] = Field(default_factory=list)
    groups: list[ExperimentDatasetGroupDTO] = Field(default_factory=list)


class DeleteExperimentResponse(BaseModel):
    exp_id: int
    deleted: bool


def export_openapi_schema(output_path: Path | str) -> Path:
    """Export FastAPI OpenAPI JSON schema for frontend TypeScript contract generation."""
    from astock_quant.web_server.app import create_app

    app = create_app()
    schema = app.openapi()
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(schema, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


__all__ = [
    "AccountMeta",
    "AccountSummary",
    "CreatePaperAccountRequest",
    "PaperAccountComparisonRow",
    "UpdateAccountConfigRequest",
    "AdjustCashRequest",
    "AdminAccountSummaryResponse",
    "AdminHealthResponse",
    "AdminJobCancelResponse",
    "AdminJobSubmitRequest",
    "AdminJobSubmitResponse",
    "AlphaModelItemDTO",
    "AlphaModelsResponse",
    "ApplyPendingCARequest",
    "AssetType",
    "AsyncJobRecord",
    "BackupFileEntry",
    "CashFlowRecord",
    "ConfigDraft",
    "ConfigRelease",
    "ConfirmOrderEntry",
    "ConfirmTradesRequest",
    "ConfirmTradesResponse",
    "CorporateAction",
    "DataHealthResponse",
    "DataQualityReport",
    "DataRestoreRequest",
    "DataRestoreResponse",
    "DeleteExperimentResponse",
    "DiagnosticBarDTO",
    "DiagnosticsResponse",
    "DraftDiffItem",
    "DraftDiffResponse",
    "DraftUniverseAddRequest",
    "DraftUniverseDecoupleEtfsRequest",
    "DraftUniverseDecoupleResponse",
    "DraftUniverseRemoveRequest",
    "DraftUniverseToggleRegimeRequest",
    "DraftUpdateRequest",
    "ExperimentDatasetGroupDTO",
    "ExperimentListResponse",
    "ExperimentRecord",
    "FeeConfig",
    "FrontDecisionDTO",
    "FrontSymbolDetailDTO",
    "ImportPositionRequest",
    "JobLockClass",
    "JobStatus",
    "MaintenanceStateDTO",
    "ManualCARequest",
    "NavPointDTO",
    "OrderConfirmationRecord",
    "OrderSide",
    "Position",
    "PublishReleaseRequest",
    "RecordCashFlowRequest",
    "RecordTradeRequest",
    "RefreshDecisionRequest",
    "RefreshDecisionResponse",
    "ReleaseAuditEntry",
    "ActivateStrategyRequest",
    "ReleaseEvidencePack",
    "ReleaseMeta",
    "ResetAccountRequest",
    "RollbackReleaseRequest",
    "SignalResult",
    "SkipOrderRequest",
    "StrategyLineSummary",
    "TradeRecord",
    "export_openapi_schema",
]
