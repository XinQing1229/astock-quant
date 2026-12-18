from __future__ import annotations

import fcntl
import json
import logging
import os
import sqlite3
import time
from contextlib import ExitStack, contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator

from astock_quant.models import DailyWorkflowResult, DecisionReport, OrderSide, SignalAction
from astock_quant.notify.webhook import (
    format_decision_markdown,
    format_dual_decision_markdown,
    send_webhook,
)
from astock_quant.storage.maintenance import acquire_maintenance_lock
from astock_quant.core.time_utils import now_cn, now_cn_iso, today_cn_str

if TYPE_CHECKING:
    from astock_quant.service import QuantService

logger = logging.getLogger(__name__)


@contextmanager
def _acquire_runner_lock(lock_path: Path) -> Iterator[bool]:
    """Acquire a non-blocking cross-process exclusive file lock via fcntl.flock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    acquired = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except (BlockingIOError, OSError):
            acquired = False
        if acquired:
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()} {now_cn().isoformat()}\n".encode("utf-8"))
            except OSError:
                pass
        yield acquired
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def _parse_workflow_state(raw: str | None) -> tuple[str, dict]:
    """Parse persisted workflow state from app_meta (legacy entries without 'status' mean completed)."""
    if not raw:
        return "", {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return "completed", {}
    if not isinstance(data, dict):
        return "completed", {}
    status = str(data.get("status") or "").strip().lower()
    if not status:
        # Backward compatibility with pre-R0-11 metadata entries written only upon completion
        status = "completed"
    return status, data


def _has_actionable_or_stop_orders(reports: dict[str, DecisionReport]) -> bool:
    for rep in reports.values():
        for order in rep.orders:
            if order.executable and (
                order.delta_shares != 0
                or order.action in (SignalAction.BUY, SignalAction.SELL)
                or order.side in (OrderSide.BUY, OrderSide.SELL)
            ):
                return True
        for sig in rep.signals:
            if sig.risk.hard_stop_triggered or sig.risk.trailing_stop_triggered or sig.risk.time_stop_triggered:
                return True
    return False


def _build_blocked_quality_result(
    *,
    service: QuantService,
    eff_slot: str,
    eff_date: str,
    is_open: bool,
    cal_refreshed: bool,
    sync_counts: dict[str, int],
    sync_errors: dict[str, str],
    eff_accounts: list[str],
    warnings: list[str],
    started_at: str,
    notify: bool,
    issues: list[Any],
    persist_state: Any,
    slot_label: str,
    warn_prefix: str,
) -> DailyWorkflowResult:
    err_summary = "；".join(f"{e.category}: {e.message}" for e in issues[:5])
    warnings.append(f"{warn_prefix}: {err_summary}")
    notified_blk = False
    notify_blk_msg = ""
    if notify:
        notified_blk, notify_blk_msg = send_webhook(
            service.config.notify,
            f"【门禁阻断】AStock Quant {slot_label}因数据质量异常中止 ({eff_date})",
            f"检测到 **{len(issues)}** 项 ERROR 级数据异常，已中止{slot_label}：\n\n"
            + "\n".join(f"- **{e.category}**: {e.message}" for e in issues[:10]),
            template_color="red",
        )
    finished_blk = now_cn_iso()
    persist_state("blocked_data_quality", {"finished_at": finished_blk, "error": err_summary})
    return DailyWorkflowResult(
        slot=eff_slot,
        run_date=eff_date,
        status="blocked_data_quality",
        is_trading_day=bool(is_open),
        calendar_refreshed=cal_refreshed,
        sync_counts=sync_counts,
        sync_errors=sync_errors,
        accounts=eff_accounts,
        notified=notified_blk,
        notify_message=notify_blk_msg,
        warnings=warnings,
        started_at=started_at,
        finished_at=finished_blk,
    )


def run_daily_workflow(
    service: QuantService,
    slot: str,
    *,
    run_date: str | None = None,
    accounts: list[str] | None = None,
    profile_name: str | None = None,
    notify: bool = True,
    force: bool = False,
) -> DailyWorkflowResult:
    """Run automated daily preclose (14:30) or review (15:35) workflow with file lock & state machine."""
    eff_slot = str(slot or "").strip().lower()
    if eff_slot not in ("preclose", "review"):
        raise ValueError(f"Unsupported daily workflow slot: {slot!r} (expected 'preclose' or 'review')")

    eff_date = (run_date or today_cn_str())[:10]
    if accounts is None:
        service.ledger.init_default_accounts()
        active_rows = service.db.list_accounts(active_only=True)
        eff_accounts = [r["account"] for r in active_rows] or ["paper"]
    else:
        eff_accounts = list(dict.fromkeys(accounts))
    started_at = now_cn_iso()
    t_total = time.perf_counter()
    stage_timings_ms: dict[str, float] = {}
    warnings: list[str] = []

    lock_path = service.db.db_path.parent / ".daily_runner.lock"
    with ExitStack() as lock_stack:
        try:
            lock_stack.enter_context(
                acquire_maintenance_lock(service.db.db_path, exclusive=False, timeout_sec=0.0)
            )
        except TimeoutError:
            logger.warning("Daily workflow [%s] skipped because maintenance exclusive lock is held", eff_slot)
            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="skipped_locked",
                is_trading_day=True,
                calendar_refreshed=False,
                accounts=eff_accounts,
                warnings=["检测到数据库正在执行排他维护（VACUUM / 恢复），已自动跳过本次每日调度。"],
                started_at=started_at,
                finished_at=now_cn_iso(),
            )
        lock_acquired = lock_stack.enter_context(_acquire_runner_lock(lock_path))
        if not lock_acquired:
            logger.warning("Daily workflow [%s] skipped because another runner holds %s", eff_slot, lock_path)
            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="skipped_locked",
                is_trading_day=True,
                calendar_refreshed=False,
                accounts=eff_accounts,
                warnings=[f"检测到另一个每日调度进程正在运行（锁文件: {lock_path.name}），已自动跳过以避免并发冲突。"],
                started_at=started_at,
                finished_at=now_cn_iso(),
            )

        # 1. Refresh / verify trading calendar & enforce trading-day gate
        cal_refreshed, cal_warns = service.market_data.ensure_trading_calendar(reference_date=eff_date)
        warnings.extend(cal_warns)

        is_open = service.db.is_trading_day(eff_date)
        if is_open is None:
            try:
                dt_obj = date.fromisoformat(eff_date)
                is_open = dt_obj.weekday() < 5
            except ValueError:
                is_open = False
            warnings.append("交易日历表为空，已临时按周一至周五工作日判定开市状态。")

        if not is_open and not force:
            logger.info("Daily workflow [%s] skipped on non-trading day %s", eff_slot, eff_date)
            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="skipped_non_trading_day",
                is_trading_day=False,
                calendar_refreshed=cal_refreshed,
                accounts=eff_accounts,
                warnings=warnings,
                started_at=started_at,
                finished_at=now_cn_iso(),
            )

        # 2. Idempotency & state-machine guard: skip only if already completed; allow retry after failure/crash
        meta_key = f"daily_workflow:{eff_slot}:{eff_date}"
        prev_status, prev_meta = _parse_workflow_state(service.db.get_meta(meta_key))
        if not force and prev_status == "completed":
            logger.info("Daily workflow [%s] already completed on %s; skipping duplicate run.", eff_slot, eff_date)
            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="skipped_already_run",
                is_trading_day=bool(is_open),
                calendar_refreshed=cal_refreshed,
                accounts=eff_accounts,
                warnings=[*warnings, f"今日 ({eff_date}) {eff_slot} 工作流已完成，已自动跳过重复运行与推送。"],
                started_at=started_at,
                finished_at=now_cn_iso(),
            )
        if prev_status in ("running", "failed"):
            warnings.append(
                f"检测到前次 {eff_slot} 运行处于 {prev_status} 状态（started_at={prev_meta.get('started_at', 'unknown')}），已自动恢复重试。"
            )

        def _persist_state(status: str, extra: dict | None = None) -> None:
            payload = {
                "status": status,
                "slot": eff_slot,
                "run_date": eff_date,
                "accounts": eff_accounts,
                "pid": os.getpid(),
                "started_at": started_at,
                **(extra or {}),
            }
            service.db.set_meta(meta_key, json.dumps(payload, ensure_ascii=False))

        _persist_state("running")

        sync_counts: dict[str, int] = {}
        sync_errors: dict[str, str] = {}

        try:
            if eff_slot == "review":
                sync_counts, sync_errors = service.sync_market_data(sync_calendar_online=False)
                if sync_errors:
                    err_preview = ", ".join(list(sync_errors.keys())[:5])
                    warnings.append(f"盘后同步有 {len(sync_errors)} 只标的异常: {err_preview}")
                    if notify:
                        err_lines = "\n".join(
                            f"- `{c}`: {m}" for c, m in list(sync_errors.items())[:15]
                        )
                        send_webhook(
                            service.config.notify,
                            f"【同步告警】AStock Quant 盘后日线同步失败 ({len(sync_errors)} 只 | {eff_date})",
                            f"盘后同步存在 **{len(sync_errors)}** 只标的失败：\n\n{err_lines}",
                            template_color="red",
                        )
                # R0-2: Secondary-source reconciliation on held (100%, 20d) + recent pool (5d)
                if getattr(service.config.market, "enable_daily_reconcile", True) and hasattr(
                    service.market_data, "reconcile_batch"
                ):
                    try:
                        held_codes = service.db.list_all_held_codes()
                        tracked_codes = [it.code for it in service.list_watchlist(enabled_only=True)]
                        rec_res = service.market_data.reconcile_batch(
                            tracked_codes,
                            held_codes=held_codes,
                            held_lookback_days=20,
                            pool_lookback_days=5,
                            max_pool_sample=service.config.market.reconcile_max_pool_symbols,
                        )
                        mismatched = list(rec_res.get("mismatched_symbols") or [])
                        if mismatched:
                            preview = ", ".join(mismatched[:8])
                            warnings.append(
                                f"双源对账发现 {len(mismatched)} 只标的差异超阈值（已入隔离表）: {preview}"
                            )
                            if notify:
                                send_webhook(
                                    service.config.notify,
                                    f"【对账告警】AStock Quant 盘后双源对账发现 {len(mismatched)} 只标的差异 ({eff_date})",
                                    f"以下标的在双源对账中超出容差并已写入 `data_quarantine`：\n\n"
                                    + "\n".join(f"- `{c}`" for c in mismatched[:20]),
                                    template_color="orange",
                                )
                    except Exception as exc:
                        logger.warning("Daily secondary-source reconciliation skipped due to error: %s", exc)

                # D1-3 fail-closed audit gate before generating review decisions
                audit_rep = service.audit_data_quality()
                audit_errs = [i for i in audit_rep.issues if i.severity == "ERROR"]
                if audit_errs and not force:
                    return _build_blocked_quality_result(
                        service=service,
                        eff_slot=eff_slot,
                        eff_date=eff_date,
                        is_open=bool(is_open),
                        cal_refreshed=cal_refreshed,
                        sync_counts=sync_counts,
                        sync_errors=sync_errors,
                        eff_accounts=eff_accounts,
                        warnings=warnings,
                        started_at=started_at,
                        notify=notify,
                        issues=audit_errs,
                        persist_state=_persist_state,
                        slot_label="盘后复盘",
                        warn_prefix="数据质量门禁阻断复盘",
                    )
                reports = service.generate_dual_decisions(
                    accounts=eff_accounts,
                    mode="review",
                    profile_name=profile_name,
                    save_report=True,
                    update_nav=True,
                    notify=False,
                    auto_sync=False,
                    reference_date=eff_date,
                    force_data_gate=force,
                )
                # Best-effort non-blocking accumulation of daily ETF shares & option QVIX
                if getattr(service.config.market, "enable_daily_etf_orthogonal_sync", True) and hasattr(
                    service, "sync_etf_orthogonal_daily"
                ):
                    t_ortho = time.perf_counter()
                    try:
                        ortho_res = service.sync_etf_orthogonal_daily(trade_date=eff_date)
                        stage_timings_ms["etf_orthogonal_ms"] = round(
                            (time.perf_counter() - t_ortho) * 1000.0, 2
                        )
                        if isinstance(ortho_res, dict) and not ortho_res.get("skipped"):
                            logger.info(
                                "Daily review ETF orthogonal sync (%s): shares=%s, iv=%s, errors=%d",
                                eff_date,
                                ortho_res.get("shares_written", 0),
                                ortho_res.get("iv_written", 0),
                                len(ortho_res.get("errors") or []),
                            )
                    except Exception as exc:
                        logger.warning(
                            "Daily review ETF orthogonal sync skipped due to error: %s", exc
                        )
            else:
                # R0-1: Lightweight fail-closed preclose audit gate
                pre_audit = service.audit_preclose_readiness(reference_date=eff_date)
                pre_errs = [i for i in pre_audit.issues if i.severity == "ERROR"]
                if pre_errs and not force:
                    return _build_blocked_quality_result(
                        service=service,
                        eff_slot=eff_slot,
                        eff_date=eff_date,
                        is_open=bool(is_open),
                        cal_refreshed=cal_refreshed,
                        sync_counts=sync_counts,
                        sync_errors=sync_errors,
                        eff_accounts=eff_accounts,
                        warnings=warnings,
                        started_at=started_at,
                        notify=notify,
                        issues=pre_errs,
                        persist_state=_persist_state,
                        slot_label="尾盘决策",
                        warn_prefix="数据质量门禁阻断尾盘决策",
                    )
                reports = service.generate_dual_decisions(
                    accounts=eff_accounts,
                    mode="preclose",
                    profile_name=profile_name,
                    save_report=True,
                    update_nav=False,
                    notify=False,
                    auto_sync=True,
                    reference_date=eff_date,
                    force_data_gate=force,
                )

            has_actionable = _has_actionable_or_stop_orders(reports)
            notified = False
            notify_message = ""
            if notify and reports:
                if len(reports) == 1:
                    only_acct, only_rep = next(iter(reports.items()))
                    md = format_decision_markdown(only_rep)
                    acct_tag = only_acct
                    rep_date = only_rep.as_of_date
                else:
                    md = format_dual_decision_markdown(reports, slot=eff_slot)
                    acct_tag = "+".join(reports.keys())
                    rep_date = next(iter(reports.values())).as_of_date

                slot_label = "尾盘确认" if eff_slot == "preclose" else "盘后复盘"
                action_prefix = "【有操作指令】" if (eff_slot == "preclose" and has_actionable) else ""
                title = f"{action_prefix}AStock Quant {slot_label} ({acct_tag} | {rep_date})"
                color = "orange" if (eff_slot == "preclose" and has_actionable) else "blue"
                notified, notify_message = send_webhook(
                    service.config.notify,
                    title,
                    md,
                    template_color=color,
                )
                if not notified:
                    logger.warning("Daily workflow [%s] webhook failed: %s", eff_slot, notify_message)

            finished_at = now_cn_iso()
            stage_timings_ms["total_ms"] = round((time.perf_counter() - t_total) * 1000.0, 2)
            logger.info(
                "Daily workflow [%s] completed on %s for %s in %.1fms (notified=%s, actionable=%s)",
                eff_slot,
                eff_date,
                eff_accounts,
                stage_timings_ms["total_ms"],
                notified,
                has_actionable,
            )
            _persist_state(
                "completed",
                {
                    "has_actionable_orders": has_actionable,
                    "notified": notified,
                    "finished_at": finished_at,
                    "stage_timings_ms": stage_timings_ms,
                },
            )

            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="completed",
                is_trading_day=bool(is_open),
                calendar_refreshed=cal_refreshed,
                sync_counts=sync_counts,
                sync_errors=sync_errors,
                accounts=eff_accounts,
                reports=reports,
                notified=notified,
                notify_message=notify_message,
                has_actionable_orders=has_actionable,
                warnings=warnings,
                started_at=started_at,
                finished_at=finished_at,
            )
        except Exception as exc:
            logger.exception("Daily workflow [%s] failed on %s", eff_slot, eff_date)
            finished_err = now_cn_iso()
            stage_timings_ms["total_ms"] = round((time.perf_counter() - t_total) * 1000.0, 2)
            _persist_state(
                "failed",
                {
                    "error": str(exc),
                    "finished_at": finished_err,
                    "stage_timings_ms": stage_timings_ms,
                },
            )
            notified_err = False
            notify_err_msg = ""
            if notify:
                slot_label = "尾盘确认" if eff_slot == "preclose" else "盘后复盘"
                try:
                    notified_err, notify_err_msg = send_webhook(
                        service.config.notify,
                        f"【执行异常】AStock Quant {slot_label}失败 ({eff_date})",
                        f"每日调度 `{eff_slot}` 在 `{eff_date}` 执行时捕获未预期异常：\n\n- `{type(exc).__name__}: {exc}`",
                        template_color="red",
                    )
                except Exception as nexc:
                    logger.warning("Daily workflow [%s] failure webhook push failed: %s", eff_slot, nexc)
                    notify_err_msg = str(nexc)
            return DailyWorkflowResult(
                slot=eff_slot,
                run_date=eff_date,
                status="failed",
                is_trading_day=bool(is_open),
                calendar_refreshed=cal_refreshed,
                sync_counts=sync_counts,
                sync_errors=sync_errors,
                accounts=eff_accounts,
                notified=notified_err,
                notify_message=notify_err_msg,
                warnings=[*warnings, f"执行异常: {exc}"],
                started_at=started_at,
                finished_at=finished_err,
            )


def run_premarket_check(
    service: QuantService,
    *,
    run_date: str | None = None,
    notify: bool = False,
) -> dict[str, Any]:
    """Fail-closed 09:00 pre-market readiness check (P2-2).

    Refuses to fall back to weekday heuristics when `trading_calendar` is missing or stale.
    """
    from astock_quant.data.symbol import normalize_code

    eff_date = (run_date or today_cn_str())[:10]
    errors: list[str] = []
    warnings: list[str] = []

    is_open = service.db.is_trading_day(eff_date)
    if is_open is None:
        msg = f"交易日历缺失或未覆盖 {eff_date}（Fail-Closed 阻断，请先同步交易日历）"
        errors.append(msg)
        if notify:
            send_webhook(
                service.config.notify,
                f"【盘前自检阻断】交易日历缺失 ({eff_date})",
                msg,
                template_color="red",
            )
        return {
            "status": "blocked_calendar_missing",
            "ok": False,
            "run_date": eff_date,
            "is_trading_day": None,
            "prev_trade_date": None,
            "benchmark_date": "",
            "stale_held_codes": {},
            "errors": errors,
            "warnings": warnings,
        }

    if not is_open:
        return {
            "status": "non_trading_day",
            "ok": True,
            "run_date": eff_date,
            "is_trading_day": False,
            "prev_trade_date": service.db.get_prev_trading_date(eff_date),
            "benchmark_date": "",
            "stale_held_codes": {},
            "errors": [],
            "warnings": [],
        }

    prev_td = service.db.get_prev_trading_date(eff_date)
    primary_bench = normalize_code(service.config.market.benchmark_code, is_index=True)
    held_codes = sorted(service.db.list_all_held_codes())
    check_codes = list(dict.fromkeys([primary_bench, *held_codes]))
    latest_map = service.db.get_latest_bar_dates(check_codes)
    bench_dt = latest_map.get(primary_bench, "")
    stale_held: dict[str, str] = {}

    if not prev_td:
        errors.append(f"无法解析 {eff_date} 的上一交易日")
    else:
        if bench_dt < prev_td:
            errors.append(f"主基准 {primary_bench} 日线落后（本地: {bench_dt or '无'} < 上一交易日: {prev_td}）")
        for c in held_codes:
            c_dt = latest_map.get(c, "")
            if c_dt < prev_td:
                stale_held[c] = c_dt or "无"
        if stale_held:
            errors.append(
                f"有 {len(stale_held)} 只持仓日线未更新至上一交易日 {prev_td}: "
                + ", ".join(f"{k}({v})" for k, v in list(stale_held.items())[:8])
            )

    from astock_quant.services.health_aggregator import evaluate_system_health

    q_count = 0
    if hasattr(service.db, "list_quarantined_data"):
        try:
            q_rows = service.db.list_quarantined_data(resolved=False)
            q_count = len(q_rows)
            if q_rows:
                warnings.append(f"数据隔离表存在 {len(q_rows)} 条未处理异常记录")
        except (sqlite3.Error, AttributeError, RuntimeError) as exc:
            logger.warning("Failed to query quarantined records during premarket check: %s", exc)

    ledger_integrity: dict[str, Any] = {}
    ledger_failures: list[str] = []
    if hasattr(service.db, "list_accounts"):
        try:
            from astock_quant.storage.ledger_integrity import verify_all_accounts_ledger_integrity

            reports = verify_all_accounts_ledger_integrity(service.db)
            for rep in reports:
                ledger_integrity[rep.account] = {
                    "ok": rep.ok,
                    "cash_diff": rep.cash_diff,
                    "position_diffs": len(rep.position_diffs),
                    "events_replayed": rep.events_replayed,
                }
                if not rep.ok:
                    ledger_failures.extend(rep.issues)
                    warnings.extend(rep.issues)
        except Exception as exc:
            logger.warning("Ledger integrity verification failed during premarket check: %s", exc)

    health_report = evaluate_system_health(
        run_date=eff_date,
        premarket_errors=errors,
        premarket_warnings=warnings,
        unresolved_quarantine_count=q_count,
        ledger_integrity_failures=ledger_failures,
    )

    ok = len(errors) == 0
    status = "ok" if ok else "failed"
    if notify and not ok:
        send_webhook(
            service.config.notify,
            f"【盘前自检告警】AStock Quant 盘前数据未就绪 ({eff_date})",
            "\n".join(f"- {e}" for e in errors),
            template_color="red",
        )
    return {
        "status": status,
        "ok": ok,
        "run_date": eff_date,
        "is_trading_day": True,
        "prev_trade_date": prev_td,
        "benchmark_date": bench_dt,
        "stale_held_codes": stale_held,
        "ledger_integrity": ledger_integrity,
        "health_level": health_report.level.value,
        "health_report": health_report.model_dump(),
        "errors": errors,
        "warnings": warnings,
    }


def run_unfilled_reminder(
    service: QuantService,
    *,
    run_date: str | None = None,
    accounts: list[str] | None = None,
    notify: bool = False,
) -> dict[str, Any]:
    """Fail-closed 15:10 unfilled preclose-order reminder check (P2-2)."""
    eff_date = (run_date or today_cn_str())[:10]
    if accounts is None:
        service.ledger.init_default_accounts()
        active_rows = service.db.list_accounts(active_only=True)
        eff_accounts = [r["account"] for r in active_rows] or ["paper"]
    else:
        eff_accounts = list(dict.fromkeys(accounts))

    is_open = service.db.is_trading_day(eff_date)
    if is_open is None:
        return {
            "status": "blocked_calendar_missing",
            "ok": False,
            "run_date": eff_date,
            "is_trading_day": None,
            "unfilled_total": 0,
            "by_account": {},
            "notified": False,
            "error": f"交易日历缺失或未覆盖 {eff_date}（Fail-Closed 阻断）",
        }

    if not is_open:
        return {
            "status": "non_trading_day",
            "ok": True,
            "run_date": eff_date,
            "is_trading_day": False,
            "unfilled_total": 0,
            "by_account": {},
            "notified": False,
        }

    by_account: dict[str, list[dict[str, Any]]] = {}
    unfilled_total = 0
    for acct in eff_accounts:
        _, unconfirmed = service.get_unconfirmed_preclose_orders(account=acct, trade_date=eff_date)
        rows = [
            {
                "code": o.code,
                "name": o.name,
                "side": o.side.value if o.side else "",
                "delta_shares": int(o.delta_shares),
                "ref_price": float(o.ref_price),
            }
            for o in unconfirmed
        ]
        if rows:
            by_account[acct] = rows
            unfilled_total += len(rows)

    notified = False
    if notify and unfilled_total > 0:
        lines = [f"今日 ({eff_date}) 尚有 **{unfilled_total}** 笔尾盘建议单未确认入账："]
        for acct, rows in by_account.items():
            lines.append(f"\n**账户 `{acct}` ({len(rows)} 笔)**")
            for r in rows[:10]:
                lines.append(
                    f"- `{r['code']}` {r['name']} {r['side']} {abs(r['delta_shares'])} 股 @ ¥{r['ref_price']:.3f}"
                )
        notified, _ = send_webhook(
            service.config.notify,
            f"【未成交提醒】今日有 {unfilled_total} 笔尾盘建议单待确认 ({eff_date})",
            "\n".join(lines),
            template_color="orange",
        )

    return {
        "status": "has_unfilled" if unfilled_total > 0 else "all_confirmed",
        "ok": True,
        "run_date": eff_date,
        "is_trading_day": True,
        "unfilled_total": unfilled_total,
        "by_account": by_account,
        "notified": notified,
    }
