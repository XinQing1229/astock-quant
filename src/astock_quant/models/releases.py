from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field

from astock_quant.models.market import OrderSide


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class JobLockClass(str, Enum):
    CPU_READONLY = "CPU_READONLY"
    DATA_WRITE = "DATA_WRITE"
    MAINTENANCE_EXCLUSIVE = "MAINTENANCE_EXCLUSIVE"


class StrategyLineSummary(BaseModel):
    strategy_key: str
    label: str = ""
    is_active_strategy: bool = False
    active_release_id: int | None = None
    active_version_tag: str = ""
    active_content_hash: str = ""
    draft_id: str = ""
    draft_revision: int = 1
    draft_changes_count: int = 0
    release_count: int = 0
    universe_count: int = 0
    updated_at: str = ""


class ReleaseMeta(BaseModel):
    release_id: int
    strategy_key: str = "alpha_static_pit"
    version_tag: str
    parent_release_id: int | None = None
    content_hash: str
    note: str = ""
    created_at: str = ""
    is_active: bool = False
    is_global_active: bool = False
    universe_count: int = 0


class ConfigRelease(BaseModel):
    release_id: int
    strategy_key: str = "alpha_static_pit"
    version_tag: str
    parent_release_id: int | None = None
    content_hash: str
    strategy_json: dict[str, Any] = Field(default_factory=dict)
    profiles_json: dict[str, Any] = Field(default_factory=dict)
    universe_spec_json: dict[str, Any] = Field(default_factory=dict)
    resolved_universe_json: list[dict[str, Any]] = Field(default_factory=list)
    note: str = ""
    created_at: str = ""


class ReleaseAuditEntry(BaseModel):
    audit_id: int | None = None
    strategy_key: str = ""
    action: str  # "publish" | "rollback" | "switch_strategy"
    from_release_id: int | None = None
    to_release_id: int
    note: str = ""
    created_at: str = ""


class ConfigDraft(BaseModel):
    draft_id: str = "default"
    strategy_key: str = "alpha_static_pit"
    base_release_id: int
    revision: int = 1
    strategy_json: dict[str, Any] = Field(default_factory=dict)
    profiles_json: dict[str, Any] = Field(default_factory=dict)
    universe_spec_json: dict[str, Any] = Field(default_factory=dict)
    resolved_universe_json: list[dict[str, Any]] = Field(default_factory=list)
    updated_at: str = ""


class DraftDiffItem(BaseModel):
    section: str  # "strategy" | "profiles" | "universe_spec" | "resolved_universe"
    path: str
    change_type: str  # "added" | "removed" | "modified"
    old_value: Any = None
    new_value: Any = None


class AsyncJobRecord(BaseModel):
    job_id: str
    job_type: str
    lock_class: JobLockClass = JobLockClass.CPU_READONLY
    dedupe_key: str | None = None
    status: JobStatus = JobStatus.QUEUED
    payload: dict[str, Any] = Field(default_factory=dict)
    progress_pct: int = 0
    stage: str = ""
    result_ref: dict[str, Any] | None = None
    error_message: str = ""
    worker_pid: int | None = None
    heartbeat_at: str | None = None
    not_before: str | None = None
    created_at: str = ""
    started_at: str | None = None
    finished_at: str | None = None


class OrderConfirmationRecord(BaseModel):
    account: str
    trade_date: str
    release_id: int
    code: str
    side: OrderSide
    suggested_shares: int
    confirmed_shares: int = 0
    remaining_shares: int = 0
    status: str = "pending"  # "pending" | "partial" | "filled" | "skipped" | "superseded"
    trade_ids: list[int] = Field(default_factory=list)
    updated_at: str = ""


class SyncRunReport(BaseModel):
    total: int = 0
    succeeded: int = 0
    failed: int = 0
    retried_succeeded: int = 0
    counts: dict[str, int] = Field(default_factory=dict)
    errors: dict[str, str] = Field(default_factory=dict)
    source_health: dict[str, int] = Field(default_factory=dict)
    reconcile_summary: dict[str, Any] = Field(default_factory=dict)
    elapsed_sec: float = 0.0
    yielded_for_window: bool = False
    remaining_codes: list[str] = Field(default_factory=list)
    batches_completed: int = 0
