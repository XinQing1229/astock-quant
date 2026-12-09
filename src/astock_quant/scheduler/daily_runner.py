from __future__ import annotations

import json
import logging
from datetime import date, datetime
from typing import TYPE_CHECKING

from astock_quant.models import DailyWorkflowResult, DecisionReport, OrderSide, SignalAction
from astock_quant.notify.webhook import (
    format_decision_markdown,
    format_dual_decision_markdown,
    send_webhook,
)

if TYPE_CHECKING:
    from astock_quant.service import QuantService

logger = logging.getLogger(__name__)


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
    """Run automated daily preclose (14:30) or review (15:35) workflow with trading-day gate."""
    eff_slot = str(slot or "").strip().lower()
    if eff_slot not in ("preclose", "review"):
        raise ValueError(f"Unsupported daily workflow slot: {slot!r} (expected 'preclose' or 'review')")

    eff_date = (run_date or date.today().isoformat())[:10]
    eff_accounts = list(dict.fromkeys(accounts or ["paper", "live"]))
    started_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    warnings: list[str] = []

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
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

    # 2. Idempotency guard: avoid duplicate push / nav pollution if already completed today
    meta_key = f"daily_workflow:{eff_slot}:{eff_date}"
    if not force and service.db.get_meta(meta_key):
        logger.info("Daily workflow [%s] already ran on %s; skipping duplicate run.", eff_slot, eff_date)
        return DailyWorkflowResult(
            slot=eff_slot,
            run_date=eff_date,
            status="skipped_already_run",
            is_trading_day=bool(is_open),
            calendar_refreshed=cal_refreshed,
            accounts=eff_accounts,
            warnings=[*warnings, f"今日 ({eff_date}) {eff_slot} 工作流已执行过，已自动跳过重复运行与推送。"],
            started_at=started_at,
            finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        )

    sync_counts: dict[str, int] = {}
    sync_errors: dict[str, str] = {}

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
        # D1-3 fail-closed audit gate before generating review decisions
        audit_rep = service.audit_data_quality()
        audit_errs = [i for i in audit_rep.issues if i.severity == "ERROR"]
        if audit_errs and not force:
            err_summary = "；".join(f"{e.category}: {e.message}" for e in audit_errs[:5])
            warnings.append(f"数据质量门禁阻断复盘: {err_summary}")
            notified_blk = False
            notify_blk_msg = ""
            if notify:
                notified_blk, notify_blk_msg = send_webhook(
                    service.config.notify,
                    f"【门禁阻断】AStock Quant 盘后复盘因数据质量异常中止 ({eff_date})",
                    f"检测到 **{len(audit_errs)}** 项 ERROR 级数据异常，已中止复盘：\n\n"
                    + "\n".join(f"- **{e.category}**: {e.message}" for e in audit_errs[:10]),
                    template_color="red",
                )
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
                finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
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
        )
    else:
        reports = service.generate_dual_decisions(
            accounts=eff_accounts,
            mode="preclose",
            profile_name=profile_name,
            save_report=True,
            update_nav=False,
            notify=False,
            auto_sync=True,
            reference_date=eff_date,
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

    finished_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    service.db.set_meta(
        meta_key,
        json.dumps(
            {
                "slot": eff_slot,
                "run_date": eff_date,
                "accounts": eff_accounts,
                "has_actionable_orders": has_actionable,
                "notified": notified,
                "finished_at": finished_at,
            },
            ensure_ascii=False,
        ),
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