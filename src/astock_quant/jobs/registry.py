from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from astock_quant.models import JobLockClass


class JobType(str, Enum):
    """Canonical async job types supported by JobQueue, JobWorker, and ProcessSupervisor."""

    PRECLOSE_REFRESH = "preclose_refresh"
    SYNC_MARKET = "sync_market"
    SYNC_UNIVERSE = "sync_universe"
    SCREEN_FUNDAMENTALS = "screen_fundamentals"
    BACKFILL_SNAPSHOTS = "backfill_snapshots"
    RUN_BACKTEST = "run_backtest"
    COMPARE_FILLS = "compare_fills"
    SENSITIVITY = "sensitivity"
    RUN_FACTOR_LAB = "run_factor_lab"
    RUN_WALK_FORWARD = "run_walk_forward"
    RUN_CSCV_PBO = "run_cscv_pbo"
    RUN_CAPACITY_ESTIMATION = "run_capacity_estimation"
    RUN_MULTI_STRATEGY_EVAL = "run_multi_strategy_eval"
    RUN_PAPER_DRIFT_MONITOR = "run_paper_drift_monitor"
    RUN_BIAS_AUDIT = "run_bias_audit"
    DATA_BACKUP = "data_backup"
    DATA_PRUNE = "data_prune"
    DATA_VACUUM = "data_vacuum"
    DATA_RESTORE = "data_restore"


@dataclass(frozen=True)
class JobSpec:
    """Single source of truth binding a job type, its aliases, and its lock class."""

    canonical_type: JobType
    lock_class: JobLockClass
    aliases: tuple[str, ...] = ()
    stages: tuple[str, ...] = ()


JOB_SPECS: tuple[JobSpec, ...] = (
    JobSpec(JobType.PRECLOSE_REFRESH, JobLockClass.DATA_WRITE),
    JobSpec(JobType.SYNC_MARKET, JobLockClass.DATA_WRITE),
    JobSpec(JobType.SYNC_UNIVERSE, JobLockClass.DATA_WRITE),
    JobSpec(JobType.SCREEN_FUNDAMENTALS, JobLockClass.DATA_WRITE),
    JobSpec(JobType.BACKFILL_SNAPSHOTS, JobLockClass.DATA_WRITE),
    JobSpec(
        JobType.RUN_BACKTEST,
        JobLockClass.CPU_READONLY,
        aliases=("backtest",),
        stages=("load_data", "compute_factors", "ml_rolling", "simulate_portfolio", "gate_eval"),
    ),
    JobSpec(
        JobType.COMPARE_FILLS,
        JobLockClass.CPU_READONLY,
        aliases=("compare_execution_modes",),
    ),
    JobSpec(
        JobType.SENSITIVITY,
        JobLockClass.CPU_READONLY,
        aliases=("run_sensitivity_check",),
    ),
    JobSpec(JobType.RUN_FACTOR_LAB, JobLockClass.CPU_READONLY, aliases=("factor_lab",)),
    JobSpec(
        JobType.RUN_WALK_FORWARD,
        JobLockClass.CPU_READONLY,
        aliases=("walk_forward",),
    ),
    JobSpec(JobType.RUN_CSCV_PBO, JobLockClass.CPU_READONLY, aliases=("cscv_pbo",)),
    JobSpec(
        JobType.RUN_CAPACITY_ESTIMATION,
        JobLockClass.CPU_READONLY,
        aliases=("capacity_estimation",),
    ),
    JobSpec(
        JobType.RUN_MULTI_STRATEGY_EVAL,
        JobLockClass.CPU_READONLY,
        aliases=("multi_strategy_eval",),
    ),
    JobSpec(
        JobType.RUN_PAPER_DRIFT_MONITOR,
        JobLockClass.CPU_READONLY,
        aliases=("paper_drift_monitor",),
    ),
    JobSpec(
        JobType.RUN_BIAS_AUDIT,
        JobLockClass.CPU_READONLY,
        aliases=("bias_audit",),
        stages=("load_data", "lookahead_audit", "warmup_sensitivity"),
    ),
    JobSpec(JobType.DATA_BACKUP, JobLockClass.DATA_WRITE),
    JobSpec(JobType.DATA_PRUNE, JobLockClass.MAINTENANCE_EXCLUSIVE),
    JobSpec(JobType.DATA_VACUUM, JobLockClass.MAINTENANCE_EXCLUSIVE, aliases=("vacuum_db",)),
    JobSpec(JobType.DATA_RESTORE, JobLockClass.MAINTENANCE_EXCLUSIVE, aliases=("restore_db",)),
)

_SPEC_BY_NAME: dict[str, JobSpec] = {}
DEFAULT_JOB_LOCK_CLASS: dict[str, JobLockClass] = {}
for _spec in JOB_SPECS:
    _SPEC_BY_NAME[_spec.canonical_type.value] = _spec
    DEFAULT_JOB_LOCK_CLASS[_spec.canonical_type.value] = _spec.lock_class
    for _alias in _spec.aliases:
        _SPEC_BY_NAME[_alias] = _spec
        DEFAULT_JOB_LOCK_CLASS[_alias] = _spec.lock_class


def resolve_job_spec(job_type: str) -> JobSpec | None:
    """Resolve a canonical type or legacy alias to its JobSpec."""
    key = str(job_type or "").strip()
    return _SPEC_BY_NAME.get(key)


def get_default_lock_class(job_type: str) -> JobLockClass:
    """Return the default JobLockClass for `job_type`, falling back to CPU_READONLY."""
    spec = resolve_job_spec(job_type)
    return spec.lock_class if spec is not None else JobLockClass.CPU_READONLY
