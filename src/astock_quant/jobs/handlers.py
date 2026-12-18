from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from astock_quant.config import AppConfig, load_infra_config
from astock_quant.data.universe import resolve_draft_universe_items
from astock_quant.jobs.queue import is_in_trading_yield_window, next_post_window_iso
from astock_quant.jobs.registry import JobType, resolve_job_spec
from astock_quant.models import AsyncJobRecord
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.maintenance import (
    prune_ephemeral_tables,
    resolve_trusted_backup_dir,
    restore_database_from_backup,
    vacuum_sqlite_database,
    validate_backup_dest_path,
)
from astock_quant.storage.releases import ReleaseRepository


class TradingWindowYield(Exception):
    """Raised when a DATA_WRITE job yields for the 14:25-15:05 trading window."""

    def __init__(self, not_before_iso: str, remaining_codes: list[str] | None = None) -> None:
        super().__init__(f"Yielded for trading window until {not_before_iso}")
        self.not_before_iso = not_before_iso
        self.remaining_codes = list(remaining_codes or [])


@dataclass
class JobExecutionContext:
    """Execution context passed to registered async job handlers."""

    job: AsyncJobRecord
    db: QuantDB
    eff_db_path: Path
    eff_ops_db_path: Path
    cfg: AppConfig
    payload: dict[str, Any]
    report: Callable[[int, str], None]
    now_fn: Callable[[], datetime] | None


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively replace NaN/Inf floats with None for strict JSON serialization."""
    import math

    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {str(k): _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _build_service_for_job(
    db: QuantDB,
    infra_config: AppConfig,
    payload: dict[str, Any],
) -> QuantService:
    source = str(payload.get("source") or "").strip().lower()
    draft_id = payload.get("draft_id")
    release_id = payload.get("release_id")
    raw_sk = str(payload.get("strategy_key") or payload.get("scoring_mode") or "").strip()
    eff_sk: str | None = None
    if raw_sk and ReleaseRepository(db).has_strategy(raw_sk):
        eff_sk = raw_sk
    if source == "draft" or draft_id:
        return QuantService.for_draft(
            db,
            infra_config,
            draft_id=str(draft_id or "default"),
            strategy_key=eff_sk,
        )
    return QuantService.for_release(
        db,
        infra_config,
        release_id=int(release_id) if release_id is not None else None,
        strategy_key=eff_sk if release_id is None else None,
    )


def _handle_preclose_refresh(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "loading_bars")
    account = str(ctx.payload.get("account", "paper"))
    if ctx.payload.get("release_id") is not None or ctx.payload.get("source") == "draft":
        svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    else:
        svc = QuantService.for_account(ctx.db, ctx.cfg, account)
    mode = str(ctx.payload.get("mode", "preclose"))
    if mode not in ("preclose", "review"):
        mode = "preclose"
    acct_row = ctx.db.get_account(account)
    profile_name = ctx.payload.get("profile_name") or (acct_row.get("profile_name") if acct_row else None)
    auto_sync_stale = bool(ctx.payload.get("auto_sync_stale", True))
    force_rebalance = bool(ctx.payload.get("force_rebalance", False))
    is_etf = svc.strategy_key == "etf_rotation" or svc.config.strategy.scoring_mode == "etf_rotation"
    ctx.report(20 if is_etf else 35, "syncing_etf_bars" if is_etf else "fetching_quotes")
    report = svc.generate_decision(
        account=account,
        mode=mode,
        profile_name=profile_name,
        save_report=True,
        update_nav=(mode == "review"),
        notify=False,
        auto_sync_stale=auto_sync_stale,
        force_data_gate=bool(ctx.payload.get("force_data_gate", False)),
        force_rebalance=force_rebalance,
        progress_cb=ctx.report if is_etf else None,
    )
    ctx.report(85, "allocating_orders")
    auto_fill_res = svc.auto_fill_paper_orders(account, report, mode=mode)
    actionable_cnt = sum(
        1 for o in report.orders if o.executable and o.delta_shares != 0 and o.side is not None
    )
    ctx.report(100, "completed")
    return {
        "account": report.account,
        "mode": report.mode,
        "as_of_date": report.as_of_date,
        "release_id": report.release_id,
        "version_tag": report.version_tag,
        "generated_at": report.generated_at,
        "is_intraday_preview": report.is_intraday_preview,
        "actionable_count": actionable_cnt,
        "auto_fill": auto_fill_res,
    }


def _handle_sync_market(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(5, "loading_universe")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    items = svc.list_tracked_items()
    remaining_filter = ctx.payload.get("remaining_codes")
    if remaining_filter:
        rem_set = set(str(c) for c in remaining_filter)
        items = [it for it in items if it.code in rem_set]

    def _should_yield() -> bool:
        return is_in_trading_yield_window(ctx.now_fn() if ctx.now_fn else None)

    if _should_yield():
        raise TradingWindowYield(
            next_post_window_iso(ctx.now_fn() if ctx.now_fn else None),
            remaining_codes=[it.code for it in items],
        )

    ctx.report(20, "syncing_bars")
    report = svc.market_data.sync_market_data(
        items,
        include_benchmark=bool(ctx.payload.get("include_benchmark", True)),
        force_full=bool(ctx.payload.get("force_full", False)),
        preferred_source=ctx.payload.get("preferred_source"),
        sync_calendar_online=bool(ctx.payload.get("sync_calendar_online", True)),
        batch_size=int(ctx.payload.get("batch_size", 100)),
        should_yield=_should_yield,
    )
    if report.yielded_for_window:
        raise TradingWindowYield(
            next_post_window_iso(ctx.now_fn() if ctx.now_fn else None),
            remaining_codes=report.remaining_codes,
        )
    ctx.report(100, "completed")
    return report.model_dump()


def _handle_sync_universe(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "resolving_universe")
    presets = ctx.payload.get("presets")
    include_etfs = bool(ctx.payload.get("include_etfs", True))
    defensive_etfs_only = bool(
        ctx.payload.get("defensive_etfs_only", ctx.cfg.universe.defensive_etfs_only)
    )
    exclude_beijing_exchange = bool(
        ctx.payload.get("exclude_beijing_exchange", ctx.cfg.universe.exclude_beijing_exchange)
    )
    items = resolve_draft_universe_items(
        ctx.db,
        presets=presets,
        include_etfs=include_etfs,
        defensive_etfs_only=defensive_etfs_only,
        exclude_beijing_exchange=exclude_beijing_exchange,
        style_benchmarks=ctx.cfg.market.style_benchmarks,
    )
    resolved_dicts = [it.model_dump(mode="json") for it in items]
    draft_revision: int | None = None
    if bool(ctx.payload.get("update_draft", False)):
        ctx.report(75, "updating_draft")
        repo = ReleaseRepository(ctx.db)
        draft_id = str(ctx.payload.get("draft_id", "default"))
        sk = ctx.payload.get("strategy_key")
        draft = repo.get_draft(draft_id, strategy_key=str(sk) if sk else None)
        expected_rev = (
            int(ctx.payload["expected_revision"])
            if ctx.payload.get("expected_revision") is not None
            else draft.revision
        )
        new_spec = dict(draft.universe_spec_json or {})
        if presets is not None:
            new_spec["presets"] = list(presets)
        new_spec["include_etfs"] = include_etfs
        new_spec["defensive_etfs_only"] = defensive_etfs_only
        new_spec["exclude_beijing_exchange"] = exclude_beijing_exchange
        saved = repo.save_draft(
            draft.model_copy(
                update={
                    "universe_spec_json": new_spec,
                    "resolved_universe_json": resolved_dicts,
                }
            ),
            expected_revision=expected_rev,
        )
        draft_revision = saved.revision
    ctx.report(100, "completed")
    return {
        "resolved_count": len(items),
        "draft_revision": draft_revision,
        "resolved_universe_json": resolved_dicts,
    }


def _handle_screen_fundamentals(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(15, "screening_fundamentals")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    codes = ctx.payload.get("codes")
    if codes is None:
        codes = [it.code for it in svc.list_tracked_items()]
    res = svc.refresh_fundamental_risk(
        codes=codes,
        as_of_date=ctx.payload.get("as_of_date"),
        update_latest_snapshot=bool(ctx.payload.get("update_latest_snapshot", True)),
    )
    ctx.report(100, "completed")
    return res


def _handle_backfill_snapshots(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(15, "backfilling_snapshots")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.backfill_universe_snapshots(
        start_date=str(ctx.payload.get("start_date", "2015-01-01")),
        end_date=ctx.payload.get("end_date"),
        presets=ctx.payload.get("presets"),
        universe_name=ctx.payload.get("universe_name"),
        include_fundamental_risk=bool(ctx.payload.get("include_fundamental_risk", False)),
    )
    ctx.report(100, "completed")
    return res


def _handle_run_backtest(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_backtest")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    etf_overrides = ctx.payload.get("etf_overrides")
    use_splice = bool(ctx.payload.get("use_splice", False))
    res = svc.run_backtest(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        codes=ctx.payload.get("codes"),
        scoring_mode=ctx.payload.get("scoring_mode"),
        enable_intraday_stop=ctx.payload.get("enable_intraday_stop"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        etf_overrides=etf_overrides if isinstance(etf_overrides, dict) else None,
        use_splice=use_splice,
    )
    saved_exp_dict: dict[str, Any] | None = None
    if bool(ctx.payload.get("save_experiment", False)):
        ctx.report(90, "saving_experiment")
        extra_params = {"etf_overrides": etf_overrides} if isinstance(etf_overrides, dict) and etf_overrides else None
        saved_exp = svc.save_experiment(
            res,
            tag=str(ctx.payload.get("exp_tag") or ""),
            split_type=str(ctx.payload.get("split_type") or "full"),
            notes=str(ctx.payload.get("notes") or ""),
            extra_params=extra_params,
        )
        saved_exp_dict = saved_exp.model_dump(mode="json")
    ctx.report(100, "completed")
    return _sanitize_json_value(
        {
            "kind": "backtest",
            "source": "draft" if svc.is_draft else "release",
            "version_tag": svc.release_version_tag,
            "start_date": res.start_date,
            "end_date": res.end_date,
            "initial_capital": res.initial_capital,
            "profile_name": res.profile_name,
            "scoring_mode": res.scoring_mode,
            "fill_mode": res.fill_mode,
            "metrics": res.metrics.model_dump(mode="json"),
            "in_sample_metrics": (
                res.in_sample_metrics.model_dump(mode="json")
                if res.in_sample_metrics is not None
                else None
            ),
            "out_of_sample_metrics": (
                res.out_of_sample_metrics.model_dump(mode="json")
                if res.out_of_sample_metrics is not None
                else None
            ),
            "regime_breakdown": {
                k: v.model_dump(mode="json") for k, v in res.regime_breakdown.items()
            },
            "stress_scenarios": [
                s.model_dump(mode="json") for s in res.stress_scenarios
            ],
            "risk_attribution": (
                res.risk_attribution.model_dump(mode="json")
                if res.risk_attribution is not None
                else None
            ),
            "equity_curve": list(res.equity_curve),
            "trade_count": len(res.trades),
            "execution_bias_note": res.execution_bias_note,
            "etf_gate": res.etf_gate,
            "etf_summary": res.etf_summary,
            "yearly_returns": dict(res.yearly_returns),
            "saved_experiment": saved_exp_dict,
        }
    )


def _handle_compare_fills(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "comparing_execution_modes")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    etf_overrides = ctx.payload.get("etf_overrides")
    gap = svc.compare_execution_modes(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        codes=ctx.payload.get("codes"),
        scoring_mode=ctx.payload.get("scoring_mode"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        etf_overrides=etf_overrides if isinstance(etf_overrides, dict) else None,
        use_splice=bool(ctx.payload.get("use_splice", False)),
        progress_cb=ctx.report,
    )
    ctx.report(100, "completed")
    out = gap.model_dump(mode="json")
    out["kind"] = "compare_fills"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_sensitivity(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_sensitivity_check")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    etf_overrides = ctx.payload.get("etf_overrides")
    sweep_preset = str(ctx.payload.get("sweep_preset") or "core_sat_ratio")
    rows = svc.run_sensitivity_check(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        scoring_mode=ctx.payload.get("scoring_mode"),
        codes=ctx.payload.get("codes"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        sweep_preset=sweep_preset,
        etf_overrides=etf_overrides if isinstance(etf_overrides, dict) else None,
        use_splice=bool(ctx.payload.get("use_splice", False)),
        progress_cb=ctx.report,
    )
    ctx.report(100, "completed")
    return _sanitize_json_value(
        {
            "kind": "sensitivity",
            "source": "draft" if svc.is_draft else "release",
            "version_tag": svc.release_version_tag,
            "start_date": ctx.payload.get("start_date") or svc.config.backtest.default_start_date,
            "end_date": ctx.payload.get("end_date") or "",
            "profile_name": ctx.payload.get("profile_name") or svc.config.strategy.active_profile,
            "scoring_mode": ctx.payload.get("scoring_mode") or svc.config.strategy.scoring_mode,
            "fill_mode": str(ctx.payload.get("fill_mode", "next_open")),
            "sweep_preset": sweep_preset,
            "rows": rows,
        }
    )


def _handle_factor_lab(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_factor_lab")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.run_factor_lab(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        scoring_mode=ctx.payload.get("scoring_mode"),
        codes=ctx.payload.get("codes"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        top_k=ctx.payload.get("top_k"),
        include_zoo=bool(ctx.payload.get("include_zoo", False)),
    )
    ctx.report(100, "completed")
    out = res.model_dump(mode="json")
    out["kind"] = "factor_lab"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_walk_forward(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_walk_forward")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    etf_overrides = ctx.payload.get("etf_overrides")
    wf = svc.run_walk_forward(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        train_days=int(ctx.payload.get("train_days", 252)),
        test_days=int(ctx.payload.get("test_days", 126)),
        step_days=int(ctx.payload.get("step_days", 126)),
        window_mode=str(ctx.payload.get("window_mode", "expanding")),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        codes=ctx.payload.get("codes"),
        scoring_mode=ctx.payload.get("scoring_mode"),
        enable_intraday_stop=ctx.payload.get("enable_intraday_stop"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        etf_overrides=etf_overrides if isinstance(etf_overrides, dict) else None,
        use_splice=bool(ctx.payload.get("use_splice", False)),
        progress_cb=ctx.report,
    )
    saved_exp_dict = None
    if bool(ctx.payload.get("save_experiment", False)):
        ctx.report(90, "saving_experiment")
        extra_params = {"etf_overrides": etf_overrides} if isinstance(etf_overrides, dict) and etf_overrides else None
        saved_exp = svc.save_walk_forward_experiment(
            wf,
            tag=str(ctx.payload.get("exp_tag") or ""),
            notes=str(ctx.payload.get("notes") or ""),
            extra_params=extra_params,
        )
        saved_exp_dict = saved_exp.model_dump(mode="json")
    ctx.report(100, "completed")
    out = wf.model_dump(mode="json")
    out["kind"] = "walk_forward"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    out["saved_experiment"] = saved_exp_dict
    return _sanitize_json_value(out)


def _handle_data_backup(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(20, "creating_backup")
    svc = QuantService(config=ctx.cfg, db=ctx.db)
    dest_path = ctx.payload.get("dest_path")
    if dest_path is not None:
        raw_dest = str(dest_path).strip()
        if not raw_dest:
            dest_path = None
        else:
            allowed_dir = resolve_trusted_backup_dir(ctx.eff_db_path, ctx.cfg)
            dest_path = validate_backup_dest_path(raw_dest, allowed_dir=allowed_dir)
    backup_file = svc.backup_database(dest_path=dest_path)
    size_bytes = backup_file.stat().st_size if backup_file.exists() else 0
    ctx.report(100, "completed")
    return {
        "backup_path": str(backup_file),
        "filename": backup_file.name,
        "size_bytes": size_bytes,
    }


def _handle_data_prune(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(20, "pruning_tables")
    res = prune_ephemeral_tables(
        ctx.eff_db_path,
        keep_signal_days=int(ctx.payload.get("keep_signal_days", 90)),
        keep_intraday_days=int(ctx.payload.get("keep_intraday_days", 30)),
        keep_async_jobs_days=int(ctx.payload.get("keep_async_jobs_days", 30)),
        ops_db_path=ctx.eff_ops_db_path if ctx.eff_ops_db_path.exists() else None,
        reference_date=ctx.payload.get("reference_date"),
    )
    ctx.report(100, "completed")
    return res


def _handle_data_vacuum(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(20, "vacuuming_db")
    res = vacuum_sqlite_database(ctx.eff_db_path)
    ctx.report(100, "completed")
    return res


def _handle_data_restore(ctx: JobExecutionContext) -> dict[str, Any]:
    backup_path = ctx.payload.get("backup_path")
    if not backup_path:
        raise ValueError(f"{ctx.job.job_type} 作业缺少 backup_path 参数")
    ctx.report(20, "restoring_db")
    safety_dir = resolve_trusted_backup_dir(ctx.eff_db_path, ctx.cfg)
    res = restore_database_from_backup(
        ctx.eff_db_path,
        Path(str(backup_path)),
        safety_backup_dir=safety_dir,
        allowed_dir=safety_dir,
    )
    ctx.report(100, "completed")
    return res


def _handle_cscv_pbo(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_cscv_pbo")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.run_cscv_pbo(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        scoring_mode=ctx.payload.get("scoring_mode"),
        codes=ctx.payload.get("codes"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        n_splits=int(ctx.payload.get("n_splits", 8)),
        max_combinations=int(ctx.payload.get("max_combinations", 1000)),
    )
    ctx.report(100, "completed")
    out = res.model_dump(mode="json")
    out["kind"] = "cscv_pbo"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_capacity_estimation(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_capacity_estimation")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.run_capacity_estimation(
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        scoring_mode=ctx.payload.get("scoring_mode"),
        codes=ctx.payload.get("codes"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
        capital_tiers=ctx.payload.get("capital_tiers"),
        impact_coeff=float(ctx.payload.get("impact_coeff", 0.5)),
        max_adv_participation_limit=float(ctx.payload.get("max_adv_participation_limit", 0.10)),
    )
    ctx.report(100, "completed")
    out = res.model_dump(mode="json")
    out["kind"] = "capacity_estimation"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_multi_strategy_eval(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_multi_strategy_eval")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.run_multi_strategy_evaluation(
        strategy_keys=ctx.payload.get("strategy_keys"),
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        initial_capital=ctx.payload.get("initial_capital"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        account_for_fees=str(ctx.payload.get("account_for_fees", "paper")),
        codes=ctx.payload.get("codes"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
    )
    ctx.report(100, "completed")
    out = res.model_dump(mode="json")
    out["kind"] = "multi_strategy_eval"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_paper_drift_monitor(ctx: JobExecutionContext) -> dict[str, Any]:
    ctx.report(10, "running_paper_drift_monitor")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    res = svc.run_paper_drift_monitor(
        account=str(ctx.payload.get("account", "paper")),
        start_date=ctx.payload.get("start_date"),
        end_date=ctx.payload.get("end_date"),
        fill_mode=str(ctx.payload.get("fill_mode", "next_open")),
        profile_name=ctx.payload.get("profile_name"),
        scoring_mode=ctx.payload.get("scoring_mode"),
        use_pit_snapshots=bool(ctx.payload.get("use_pit_snapshots", True)),
    )
    ctx.report(100, "completed")
    out = res.model_dump(mode="json")
    out["kind"] = "paper_drift_monitor"
    out["source"] = "draft" if svc.is_draft else "release"
    out["version_tag"] = svc.release_version_tag
    return _sanitize_json_value(out)


def _handle_bias_audit(ctx: JobExecutionContext) -> dict[str, Any]:
    import pandas as pd

    from astock_quant.data.symbol import normalize_code
    from astock_quant.research.bias_audit import (
        run_lookahead_audit,
        run_warmup_sensitivity_audit,
    )
    from astock_quant.strategy.indicators import INDICATOR_COLUMNS, compute_indicators

    ctx.report(10, "load_data")
    svc = _build_service_for_job(ctx.db, ctx.cfg, ctx.payload)
    items = svc.list_watchlist(enabled_only=True)
    raw_codes = ctx.payload.get("codes")
    if isinstance(raw_codes, list) and raw_codes:
        wanted = {normalize_code(str(c)) for c in raw_codes if str(c).strip()}
        items = [it for it in items if it.code in wanted]
    if not items:
        raise ValueError("自选池为空，无法运行策略偏差审计。")

    raw_max_symbols = ctx.payload.get("max_symbols")
    max_symbols = max(1, min(30, int(12 if raw_max_symbols is None else raw_max_symbols)))
    target_codes = [it.code for it in items[:max_symbols]]
    start_date = ctx.payload.get("start_date")
    end_date = ctx.payload.get("end_date")
    raw_bars = ctx.db.get_bars_batch_df(target_codes, start_date=start_date, end_date=end_date)
    bars_by_code = {c: df for c, df in raw_bars.items() if df is not None and not df.empty}
    if not bars_by_code:
        raise ValueError("所选标的无可用日线行情，无法运行策略偏差审计。")

    all_dates = sorted(
        {
            str(d)
            for df in bars_by_code.values()
            if "trade_date" in df.columns
            for d in df["trade_date"].astype(str).tolist()
        }
    )
    if len(all_dates) < 5:
        raise ValueError("可用交易日不足 5 个，无法运行策略偏差审计。")

    raw_check_dates = ctx.payload.get("check_dates")
    if isinstance(raw_check_dates, list) and raw_check_dates:
        check_dates = [str(d).strip() for d in raw_check_dates if str(d).strip()]
    else:
        n_dates = len(all_dates)
        sample_indices = sorted({max(0, min(n_dates - 1, int(n_dates * frac))) for frac in (0.4, 0.7, 0.9)})
        check_dates = [all_dates[idx] for idx in sample_indices]

    ctx.report(40, "lookahead_audit")
    audit_cols = list(INDICATOR_COLUMNS)
    raw_atol = ctx.payload.get("atol")
    lookahead_rep = run_lookahead_audit(
        bars_by_code,
        lambda bm: {code: compute_indicators(df) for code, df in bm.items()},
        check_dates=check_dates,
        atol=float(1e-9 if raw_atol is None else raw_atol),
        columns=audit_cols,
    )

    ctx.report(75, "warmup_sensitivity")
    longest_code = max(bars_by_code, key=lambda c: len(bars_by_code[c]))
    sample_df: pd.DataFrame = bars_by_code[longest_code]
    sample_dates = (
        sorted(sample_df["trade_date"].astype(str).tolist())
        if "trade_date" in sample_df.columns
        else all_dates
    )
    eval_date = str(ctx.payload.get("eval_date") or (sample_dates[-1] if sample_dates else all_dates[-1]))
    raw_windows = ctx.payload.get("warmup_windows")
    if isinstance(raw_windows, list) and raw_windows:
        warmup_windows = tuple(max(1, int(w)) for w in raw_windows)
    else:
        warmup_windows = (60, 120, 250, 500)
    raw_rtol = ctx.payload.get("rtol_warn")
    warmup_rep = run_warmup_sensitivity_audit(
        sample_df,
        compute_indicators,
        eval_date=eval_date,
        warmup_windows=warmup_windows,
        rtol_warn=float(1e-3 if raw_rtol is None else raw_rtol),
        columns=audit_cols,
    )

    ctx.report(100, "completed")
    return _sanitize_json_value(
        {
            "kind": "bias_audit",
            "source": "draft" if svc.is_draft else "release",
            "version_tag": svc.release_version_tag,
            "symbols_audited": sorted(bars_by_code.keys()),
            "warmup_symbol": longest_code,
            "passed": bool(lookahead_rep.passed and warmup_rep.all_converged),
            "lookahead": lookahead_rep.model_dump(mode="json"),
            "warmup_sensitivity": warmup_rep.model_dump(mode="json"),
        }
    )


JOB_HANDLERS: dict[JobType, Callable[[JobExecutionContext], dict[str, Any]]] = {
    JobType.PRECLOSE_REFRESH: _handle_preclose_refresh,
    JobType.SYNC_MARKET: _handle_sync_market,
    JobType.SYNC_UNIVERSE: _handle_sync_universe,
    JobType.SCREEN_FUNDAMENTALS: _handle_screen_fundamentals,
    JobType.BACKFILL_SNAPSHOTS: _handle_backfill_snapshots,
    JobType.RUN_BACKTEST: _handle_run_backtest,
    JobType.COMPARE_FILLS: _handle_compare_fills,
    JobType.SENSITIVITY: _handle_sensitivity,
    JobType.RUN_FACTOR_LAB: _handle_factor_lab,
    JobType.RUN_WALK_FORWARD: _handle_walk_forward,
    JobType.RUN_CSCV_PBO: _handle_cscv_pbo,
    JobType.RUN_CAPACITY_ESTIMATION: _handle_capacity_estimation,
    JobType.RUN_MULTI_STRATEGY_EVAL: _handle_multi_strategy_eval,
    JobType.RUN_PAPER_DRIFT_MONITOR: _handle_paper_drift_monitor,
    JobType.RUN_BIAS_AUDIT: _handle_bias_audit,
    JobType.DATA_BACKUP: _handle_data_backup,
    JobType.DATA_PRUNE: _handle_data_prune,
    JobType.DATA_VACUUM: _handle_data_vacuum,
    JobType.DATA_RESTORE: _handle_data_restore,
}


def execute_job(
    job: AsyncJobRecord,
    *,
    db_path: Path | str | None = None,
    ops_db_path: Path | str | None = None,
    infra_config: AppConfig | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Execute a single AsyncJobRecord via the canonical job registry and return its result summary."""
    cfg = infra_config or load_infra_config()
    eff_db_path = Path(db_path) if db_path is not None else cfg.resolve_db_path()
    eff_ops_db_path = Path(ops_db_path) if ops_db_path is not None else (eff_db_path.parent / "ops.db")
    db = QuantDB(
        eff_db_path,
        busy_timeout_ms=cfg.database.busy_timeout_ms,
        synchronous=cfg.database.synchronous,
    )
    try:
        payload = dict(job.payload or {})

        def _report(pct: int, stage: str) -> None:
            if progress_cb is not None:
                progress_cb(pct, stage)

        spec = resolve_job_spec(job.job_type)
        handler = JOB_HANDLERS.get(spec.canonical_type) if spec is not None else None
        if handler is None:
            raise ValueError(f"Unsupported async job_type: {job.job_type!r}")

        ctx = JobExecutionContext(
            job=job,
            db=db,
            eff_db_path=eff_db_path,
            eff_ops_db_path=eff_ops_db_path,
            cfg=cfg,
            payload=payload,
            report=_report,
            now_fn=now_fn,
        )
        return handler(ctx)
    finally:
        db.close()
