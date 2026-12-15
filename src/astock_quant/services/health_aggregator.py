"""Unified 3-state operational health aggregator (`HEALTHY` / `DEGRADED` / `FAULTED`).

Consolidates scattered operational signals (trading calendar coverage, held bar staleness,
ledger replay integrity, provider 429 cooldowns, intraday volume-ratio degradation, and
unresolved quarantine rows) into one deterministic `SystemHealthReport`.
"""

from __future__ import annotations

from typing import Any

from astock_quant.models import HealthIssue, SystemHealthLevel, SystemHealthReport


def evaluate_system_health(
    *,
    run_date: str = "",
    premarket_errors: list[str] | None = None,
    premarket_warnings: list[str] | None = None,
    cooled_down_providers: list[str] | None = None,
    volume_ratio_degraded: bool = False,
    unresolved_quarantine_count: int = 0,
    ledger_integrity_failures: list[str] | None = None,
) -> SystemHealthReport:
    """Aggregate operational health signals into HEALTHY / DEGRADED / FAULTED."""
    issues: list[HealthIssue] = []

    for err in premarket_errors or []:
        issues.append(
            HealthIssue(
                component="premarket_check",
                severity=SystemHealthLevel.FAULTED,
                code="PREMARKET_BLOCK",
                message=str(err),
            )
        )

    for lf in ledger_integrity_failures or []:
        issues.append(
            HealthIssue(
                component="ledger_integrity",
                severity=SystemHealthLevel.FAULTED,
                code="LEDGER_DRIFT",
                message=str(lf),
            )
        )

    for prov in cooled_down_providers or []:
        issues.append(
            HealthIssue(
                component="market_provider",
                severity=SystemHealthLevel.DEGRADED,
                code="PROVIDER_COOLDOWN",
                message=f"数据源 {prov} 处于 429/异常冷却期，已自动切换至次级源",
            )
        )

    if volume_ratio_degraded:
        issues.append(
            HealthIssue(
                component="intraday_volume",
                severity=SystemHealthLevel.DEGRADED,
                code="VOLUME_RATIO_DEGRADED",
                message="个股盘中量比校准样本不足，已退化为通用 U 型曲线",
            )
        )

    if unresolved_quarantine_count > 0:
        issues.append(
            HealthIssue(
                component="data_quarantine",
                severity=SystemHealthLevel.DEGRADED,
                code="QUARANTINE_PENDING",
                message=f"数据隔离区存在 {int(unresolved_quarantine_count)} 条未处理异常记录",
            )
        )

    for warn in premarket_warnings or []:
        if not any(i.message == str(warn) for i in issues):
            issues.append(
                HealthIssue(
                    component="premarket_check",
                    severity=SystemHealthLevel.DEGRADED,
                    code="PREMARKET_WARNING",
                    message=str(warn),
                )
            )

    if any(i.severity == SystemHealthLevel.FAULTED for i in issues):
        level = SystemHealthLevel.FAULTED
        can_decide = False
        can_exec = False
        summary = f"[故障阻断] 存在 {sum(1 for i in issues if i.severity == SystemHealthLevel.FAULTED)} 项阻断级异常"
    elif any(i.severity == SystemHealthLevel.DEGRADED for i in issues):
        level = SystemHealthLevel.DEGRADED
        can_decide = True
        can_exec = True
        summary = f"[降级运行] 存在 {len(issues)} 项降级提醒，允许生成决策但请关注数据质量"
    else:
        level = SystemHealthLevel.HEALTHY
        can_decide = True
        can_exec = True
        summary = "[运行健康] 数据源、交易日历与账本校验均正常"

    return SystemHealthReport(
        level=level,
        run_date=run_date,
        can_generate_decision=can_decide,
        can_auto_execute=can_exec,
        issues=issues,
        summary=summary,
    )


def format_webhook_health_prefix(report: SystemHealthReport) -> str:
    if report.level == SystemHealthLevel.FAULTED:
        return "[故障阻断] "
    if report.level == SystemHealthLevel.DEGRADED:
        return "[降级运行] "
    return ""
