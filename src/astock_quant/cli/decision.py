"""CLI 决策、初始化、行情同步、每日工作流、条件单与 Web UI 启动命令。"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Optional

import typer
from rich import box
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    BacktestMetrics,
    BacktestResult,
    DecisionReport,
    ExecutionGapComparison,
    FactorLabResult,
    MarketRegime,
    OrderPlan,
    OrderSide,
    SignalAction,
    WalkForwardResult,
)
from astock_quant.notify.webhook import (
    format_decision_markdown,
    format_dual_decision_markdown,
)
from astock_quant.portfolio.conditional_orders import (
    export_conditional_orders_csv,
    export_conditional_orders_markdown,
)
from astock_quant.service import QuantService

from astock_quant.cli.app import app, console
from astock_quant.cli.renderers import (
    _ACTION_STYLE,
    _REGIME_STYLE,
    _action_text,
    _fmt_money,
    _fmt_pct,
    _fmt_price,
    _fmt_ratio,
    _format_stops,
    _format_triggers,
    _render_backtest_metrics,
    _render_decision_report,
    _render_factor_lab_result,
    _render_is_oos,
    _render_regime_breakdown,
    _render_risk_attribution,
    _render_sensitivity_table,
    _render_stress_scenarios,
)


def _get_service(use_draft: bool = False) -> QuantService:
    import sys

    cli_root = sys.modules['astock_quant.cli.app']

    if use_draft:
        return cli_root._get_service(use_draft=True)
    return cli_root._get_service()



@app.command("init")
def cmd_init(
    no_seed: bool = typer.Option(False, "--no-seed", help="不写入默认自选池，仅初始化数据库与模拟盘账本"),
) -> None:
    """初始化本地 SQLite 数据库、默认模拟盘账本（10万）、默认自选池及初始生产发布 v1。"""
    from astock_quant.config import load_infra_config
    from astock_quant.storage.db import QuantDB
    from astock_quant.storage.migrations import bootstrap_initial_release

    infra = load_infra_config()
    db = QuantDB(
        infra.resolve_db_path(),
        busy_timeout_ms=infra.database.busy_timeout_ms,
        synchronous=infra.database.synchronous,
    )
    service = QuantService(config=infra, db=db)
    info = service.init_workspace(seed_watchlist=not no_seed)
    bootstrap_initial_release(service.db)
    accounts = service.db.list_accounts()

    lines = [
        f"[bold]数据库路径[/bold]：{info['db_path']}",
        f"[bold]自选池数量[/bold]：{info['watchlist_count']} 只（本次新导入 {info['seeded']} 只）",
    ]
    console.print(Panel("\n".join(lines), title="[bold green]工作区初始化完成[/bold green]", border_style="green"))

    acct_table = Table(title="模拟盘账本初始状态", box=box.ROUNDED, header_style="bold cyan")
    acct_table.add_column("账本ID", style="cyan")
    acct_table.add_column("名称")
    acct_table.add_column("初始本金", justify="right")
    acct_table.add_column("可用现金", justify="right")
    for a in accounts:
        acct_table.add_row(
            a["account"],
            a["label"],
            f"¥{_fmt_money(a['initial_capital'])}",
            f"¥{_fmt_money(a['cash'])}",
        )
    console.print(acct_table)


@app.command("sync")
def cmd_sync(
    force_full: bool = typer.Option(False, "--force-full", help="忽略增量缓存，强制全量重拉历史日线"),
    provider: Optional[str] = typer.Option(None, "--provider", help="临时指定优先历史数据源 (tencent / akshare / baostock)"),
) -> None:
    """同步沪深300基准、自选池及当前持仓的历史日线数据到本地数据库。"""
    service = _get_service()
    with console.status("[bold cyan]正在同步日线行情数据，请稍候...[/bold cyan]"):
        counts, errors = service.sync_market_data(force_full=force_full, preferred_source=provider)

    table = Table(title="日线同步结果", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("代码", style="cyan")
    table.add_column("同步K线条数", justify="right")
    table.add_column("状态")

    total_bars = 0
    for code, count in counts.items():
        total_bars += count
        if code in errors:
            status = Text(f"失败: {errors[code]}", style="red")
        elif count > 0:
            status = Text("已更新", style="green")
        else:
            status = Text("已是最新", style="dim")
        table.add_row(code, str(count), status)

    console.print(table)
    console.print(f"[bold]合计写入 {total_bars} 条日线记录。[/bold]")

    if errors:
        err_lines = "\n".join(f"• {code}: {msg}" for code, msg in errors.items())
        console.print(Panel(err_lines, title="[bold yellow]同步警告[/bold yellow]", border_style="yellow"))


def _run_decision_cmd(
    mode: str,
    account: str,
    profile: Optional[str],
    notify: bool,
    save_md: Optional[Path],
    auto_sync: bool = False,
) -> None:
    service = _get_service()
    try:
        with console.status(
            f"[bold cyan]正在生成 {'尾盘实时确认' if mode == 'preclose' else '盘后复盘'} 决策报告...[/bold cyan]"
        ):
            report = service.generate_decision(
                account=account,
                mode=mode,
                profile_name=profile,
                notify=notify,
                auto_sync=auto_sync,
            )
    except Exception as exc:
        console.print(f"[bold red]生成决策失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    _render_decision_report(report)

    if save_md is not None:
        md = format_decision_markdown(report)
        save_md.parent.mkdir(parents=True, exist_ok=True)
        save_md.write_text(md, encoding="utf-8")
        console.print(f"[green]已导出 Markdown 简报至：{save_md}[/green]")


@app.command("review")
def cmd_review(
    account: str = typer.Option("paper", "--account", "-a", help="模拟盘账本名称（默认 paper）"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位 (aggressive / balanced / defensive)"),
    notify: bool = typer.Option(False, "--notify", help="同时推送决策简报到已配置的 Webhook"),
    save_md: Optional[Path] = typer.Option(None, "--save-md", help="将决策简报保存为 Markdown 文件"),
    auto_sync: bool = typer.Option(False, "--auto-sync", help="检测到本地日线落后最新收盘日时自动增量同步"),
) -> None:
    """盘后复盘：基于最新收盘日线生成每日行动清单与明日临界观察价。"""
    _run_decision_cmd(
        mode="review",
        account=account,
        profile=profile,
        notify=notify,
        save_md=save_md,
        auto_sync=auto_sync,
    )


@app.command("preclose")
def cmd_preclose(
    account: str = typer.Option("paper", "--account", "-a", help="模拟盘账本名称（默认 paper）"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位 (aggressive / balanced / defensive)"),
    notify: bool = typer.Option(False, "--notify", help="同时推送决策简报到已配置的 Webhook"),
    save_md: Optional[Path] = typer.Option(None, "--save-md", help="将决策简报保存为 Markdown 文件"),
    dual: bool = typer.Option(False, "--dual", help="单次拉取实时行情并同时生成全部活跃模拟盘决策"),
) -> None:
    """14:30 尾盘实时确认：拼接盘中实时行情生成带 L1 限价建议的可执行买卖清单。"""
    if not dual:
        _run_decision_cmd(mode="preclose", account=account, profile=profile, notify=notify, save_md=save_md)
        return

    service = _get_service()
    try:
        with console.status("[bold cyan]正在单次拉取盘口快照并生成多模拟盘尾盘决策...[/bold cyan]"):
            reports = service.generate_dual_decisions(
                accounts=None,
                mode="preclose",
                profile_name=profile,
                notify=False,
            )
    except Exception as exc:
        console.print(f"[bold red]生成多模拟盘决策失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    for acct_name, rep in reports.items():
        console.rule(f"[bold cyan]账本：{acct_name}[/bold cyan]")
        _render_decision_report(rep)

    md = format_dual_decision_markdown(reports, slot="preclose")
    if notify:
        from astock_quant.notify.webhook import send_webhook

        rep_date = next(iter(reports.values())).as_of_date if reports else date.today().isoformat()
        acct_tag = "+".join(reports.keys()) or "paper"
        ok, msg = send_webhook(service.config.notify, f"AStock Quant 尾盘确认 ({acct_tag} | {rep_date})", md)
        console.print(f"[{'green' if ok else 'yellow'}]Webhook 推送：{'成功' if ok else '未完成'} ({msg})[/{'green' if ok else 'yellow'}]")
    if save_md is not None:
        save_md.parent.mkdir(parents=True, exist_ok=True)
        save_md.write_text(md, encoding="utf-8")
        console.print(f"[green]已导出多模拟盘 Markdown 简报至：{save_md}[/green]")


@app.command("daily")
def cmd_daily(
    slot: str = typer.Option(..., "--slot", help="每日工作流时段：preclose (14:30) 或 review (15:35)"),
    account: Optional[str] = typer.Option(None, "--account", "-a", help="目标模拟盘账本（逗号分隔，留空为全部活跃模拟盘）"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    run_date: Optional[str] = typer.Option(None, "--date", help="指定运行日期 YYYY-MM-DD（默认今日）"),
    no_notify: bool = typer.Option(False, "--no-notify", help="仅生成并持久化报告，不触发 Webhook 推送"),
    force: bool = typer.Option(False, "--force", help="强制执行（跳过非交易日门禁与同日防重锁）"),
) -> None:
    """每日自动化工作流入口（交易日门禁 + 日线/分红同步 + 模拟盘决策生成 + 推送）。"""
    service = _get_service()
    accounts = [a.strip() for a in account.split(",") if a.strip()] if account else None
    try:
        with console.status(f"[bold cyan]正在执行每日自动工作流 ({slot})...[/bold cyan]"):
            res = service.run_daily_workflow(
                slot=slot,
                run_date=run_date,
                accounts=accounts,
                profile_name=profile,
                notify=not no_notify,
                force=force,
            )
    except Exception as exc:
        console.print(f"[bold red]每日工作流执行失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    status_style = (
        "green"
        if res.status == "completed"
        else ("yellow" if res.status.startswith("skipped") else "red")
    )
    summary_lines = [
        f"[bold]时段[/bold]：{res.slot}   [bold]日期[/bold]：{res.run_date}   "
        f"[bold]状态[/bold]：[{status_style}]{res.status}[/{status_style}]   "
        f"[bold]交易日[/bold]：{'是' if res.is_trading_day else '否'}",
        f"[bold]目标账本[/bold]：{', '.join(res.accounts)}   "
        f"[bold]操作指令[/bold]：{'有可执行单/止损触发' if res.has_actionable_orders else '无'}",
        f"[bold]推送结果[/bold]：{'已发送' if res.notified else '未发送'}"
        + (f" ({res.notify_message})" if res.notify_message else ""),
    ]
    if res.sync_counts:
        updated_cnt = sum(1 for v in res.sync_counts.values() if v > 0)
        summary_lines.append(
            f"[bold]日线同步[/bold]：检查 {len(res.sync_counts)} 只，更新 {updated_cnt} 只，失败 {len(res.sync_errors)} 只"
        )
    if res.warnings:
        summary_lines.append("[bold yellow]提示[/bold yellow]：" + "；".join(res.warnings))

    console.print(
        Panel(
            "\n".join(summary_lines),
            title=f"[bold {status_style}]AStock Daily Workflow ({res.slot})[/bold {status_style}]",
            border_style=status_style,
        )
    )



@app.command("conditional-orders")
def cmd_conditional_orders(
    account: str = typer.Option("paper", "--account", "-a", help="模拟盘账本名称（默认 paper）"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位 (aggressive / balanced / defensive)"),
    export: Optional[Path] = typer.Option(None, "--export", help="将条件单导出为 CSV 文件"),
    md_export: Optional[Path] = typer.Option(None, "--md-export", help="将条件单导出为 Markdown 文件"),
) -> None:
    """生成或读取决策中的券商条件单（硬止损 / 移动止盈 / 观察突破买单），支持 CSV 与 Markdown 导出。"""
    service = _get_service()
    try:
        report = service.get_cached_decision(account=account, mode="review", profile_name=profile)
        if report is None:
            with console.status("[bold cyan]正在计算持仓止损止盈与观察条件单...[/bold cyan]"):
                report = service.generate_decision(
                    account=account,
                    mode="review",
                    profile_name=profile,
                    save_report=True,
                    update_nav=False,
                )
    except Exception as exc:
        console.print(f"[bold red]获取条件单失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    cond_orders = list(report.conditional_orders)
    console.print(
        Panel(
            f"[bold]账户[/bold]：{report.summary.label} ([cyan]{report.account}[/cyan])   "
            f"[bold]基准日[/bold]：{report.as_of_date}   "
            f"[bold]条件单数[/bold]：{len(cond_orders)}",
            title="[bold cyan]券商条件单清单[/bold cyan]",
            border_style="cyan",
        )
    )

    if not cond_orders:
        console.print("[dim]当前无有效条件单。[/dim]")
    else:
        table = Table(title="条件单明细", box=box.ROUNDED, show_lines=True, header_style="bold cyan")
        table.add_column("代码", style="cyan", no_wrap=True)
        table.add_column("名称", no_wrap=True)
        table.add_column("类型", justify="center", no_wrap=True)
        table.add_column("方向", justify="center", no_wrap=True)
        table.add_column("现价", justify="right", no_wrap=True)
        table.add_column("触发价", justify="right", no_wrap=True)
        table.add_column("限价", justify="right", no_wrap=True)
        table.add_column("股数", justify="right", no_wrap=True)
        table.add_column("距触发", justify="right", no_wrap=True)
        table.add_column("有效期", justify="center", no_wrap=True)
        table.add_column("说明", overflow="fold")

        for spec in cond_orders:
            side_txt = (
                Text("BUY", style="bold red")
                if spec.side == OrderSide.BUY
                else Text("SELL", style="bold green")
            )
            kind_style = (
                "bold red"
                if spec.order_kind == "HARD_STOP"
                else ("yellow" if spec.order_kind == "TRAILING_STOP" else "cyan")
            )
            table.add_row(
                spec.code,
                spec.name,
                Text(spec.order_kind, style=kind_style),
                side_txt,
                _fmt_price(spec.current_price),
                _fmt_price(spec.trigger_price),
                _fmt_price(spec.limit_price),
                str(spec.shares),
                f"{spec.distance_pct:+.2%}",
                spec.valid_until or "-",
                spec.reason or "-",
            )
        console.print(table)

    if export is not None:
        csv_text = export_conditional_orders_csv(cond_orders)
        export.parent.mkdir(parents=True, exist_ok=True)
        export.write_text(csv_text, encoding="utf-8")
        console.print(f"[green]已导出条件单 CSV 至：{export}[/green]")

    if md_export is not None:
        md_text = export_conditional_orders_markdown(cond_orders, as_of_date=report.as_of_date)
        md_export.parent.mkdir(parents=True, exist_ok=True)
        md_export.write_text(md_text, encoding="utf-8")
        console.print(f"[green]已导出条件单 Markdown 至：{md_export}[/green]")


@app.command("ui")
def cmd_ui(
    port: int = typer.Option(8000, "--port", help="Web 服务端口号（默认 8000）"),
    host: str = typer.Option("127.0.0.1", "--host", help="监听主机地址（仅允许本机回环地址）"),
) -> None:
    """启动 AStock Quant 本地 Web 前后台与异步 Worker 托管器。"""
    from astock_quant.web_server.supervisor import SupervisorLockError, run_supervisor

    console.print(
        f"[bold cyan]正在启动 AStock Quant 双子进程托管器（API + Worker）：http://{host}:{port}/front[/bold cyan]"
    )
    try:
        rc = run_supervisor(host=host, port=port)
    except (SupervisorLockError, ValueError) as exc:
        console.print(f"[bold red]启动失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc
    if rc != 0:
        raise typer.Exit(code=rc)
