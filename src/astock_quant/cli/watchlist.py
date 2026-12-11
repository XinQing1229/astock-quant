"""CLI 自选股/股票池管理与事件/快照同步命令。"""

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

from astock_quant.cli.app import console, watchlist_app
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


@watchlist_app.command("list")
def watchlist_list() -> None:
    """列出当前自选股/ETF观察池。"""
    service = _get_service()
    items = service.list_watchlist(enabled_only=False)
    if not items:
        console.print("[yellow]自选池为空，可使用 astock init 或 astock watchlist add 添加标的。[/yellow]")
        return

    table = Table(title=f"自选股 / ETF 观察池（共 {len(items)} 只）", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("代码", style="cyan")
    table.add_column("名称")
    table.add_column("类型", justify="center")
    table.add_column("涨跌幅限制", justify="right")
    table.add_column("大盘过滤", justify="center")
    table.add_column("状态", justify="center")
    table.add_column("备注")

    for item in items:
        table.add_row(
            item.code,
            item.name,
            item.asset_type.value,
            f"{item.limit_pct:.0%}",
            "[green]开启[/green]" if item.use_market_regime else "[yellow]关闭[/yellow]",
            "[green]启用[/green]" if item.enabled else "[dim]停用[/dim]",
            item.notes or "-",
        )
    console.print(table)


@watchlist_app.command("add")
def watchlist_add(
    code_arg: str = typer.Argument(..., help="6位证券代码或带前缀代码，如 510300 / 002594 / SH600519"),
    name: str = typer.Option("", "--name", "-n", help="自定义标的名称（留空则自动查询）"),
    no_regime: bool = typer.Option(False, "--no-regime", help="关闭沪深300大盘环境过滤（适合黄金/美股/债基等跨类ETF）"),
    limit_pct: Optional[float] = typer.Option(None, "--limit-pct", help="自定义涨跌幅限制，如 0.10 / 0.20"),
    notes: str = typer.Option("", "--notes", help="备注信息"),
) -> None:
    """向自选池新增或更新标的。"""
    service = _get_service()
    try:
        item = service.add_watchlist_symbol(
            code=code_arg,
            name=name,
            use_market_regime=False if no_regime else None,
            limit_pct=limit_pct,
            notes=notes,
        )
    except Exception as exc:
        console.print(f"[bold red]添加失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]已加入自选池：[/green][bold]{item.name}[/bold] ([cyan]{item.code}[/cyan]) | "
        f"类型={item.asset_type.value} | 涨跌幅={item.limit_pct:.0%} | "
        f"大盘过滤={'开启' if item.use_market_regime else '关闭'}"
    )


@watchlist_app.command("remove")
def watchlist_remove(
    code_arg: str = typer.Argument(..., help="要移除的证券代码"),
) -> None:
    """从自选池中移除指定标的。"""
    service = _get_service()
    try:
        norm = normalize_code(code_arg)
        removed = service.remove_watchlist_symbol(norm)
    except Exception as exc:
        console.print(f"[bold red]移除失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if removed:
        console.print(f"[green]已从自选池移除：{norm}[/green]")
    else:
        console.print(f"[yellow]自选池中未找到标的：{norm}[/yellow]")


@watchlist_app.command("sync-universe")
def watchlist_sync_universe(
    preset: list[str] = typer.Option(
        ["csi800_liq1000"],
        "--preset",
        "-p",
        help="指数预设（可重复指定）：csi300 / csi800 / csi800_liq1000 / hs300 / zz500 / zz1000 / sz50 / cyb / kc50",
    ),
    etfs: bool = typer.Option(True, "--etfs/--no-etfs", help="是否同时导入避险/精选 ETF"),
    defensive_etfs_only: bool = typer.Option(
        True,
        "--defensive-etfs-only/--all-etfs",
        help="仅保留 4 只低相关跨类避险 ETF，不混入 A 股行业/宽基 ETF",
    ),
    fetch_mv: bool = typer.Option(
        True,
        "--fetch-mv/--no-fetch-mv",
        help="同步拉取流通市值用于真实市值中性化",
    ),
    deactivate_removed: bool = typer.Option(
        True,
        "--deactivate-removed/--keep-removed",
        help="剔除已移出指数成分的标的（仍自动保护当前持仓标的）",
    ),
    enrich_meta: bool = typer.Option(True, "--enrich-meta/--no-enrich-meta", help="同步补全行业、上市日期与 ST 标记"),
) -> None:
    """一键批量同步指数成分股与独立避险 ETF 到自选池（支持复合预设、流通市值与 PIT 快照）。"""
    service = _get_service()
    with console.status(f"[bold cyan]正在同步标的池 ({', '.join(preset)}) 与行业/市值元数据...[/bold cyan]"):
        res = service.sync_universe(
            presets=preset,
            include_etfs=etfs,
            defensive_etfs_only=defensive_etfs_only,
            deactivate_removed=deactivate_removed,
            enrich_metadata=enrich_meta,
            fetch_float_mv=fetch_mv,
        )
    console.print(
        Panel(
            f"[bold]指数预设[/bold]：{', '.join(res.presets) or '-'}\n"
            f"[bold]导入总数[/bold]：{res.total_imported} 只（新增 {res.added_count} / 更新 {res.updated_count} / 停用移出 {res.deactivated_count}）\n"
            f"[bold]行业补全[/bold]：{res.industry_filled_count} 只\n"
            f"[bold]持仓保护[/bold]：{', '.join(res.protected_held_codes) if res.protected_held_codes else '无'}"
            + ("\n[yellow]提示：[/yellow]" + "；".join(res.warnings) if res.warnings else ""),
            title="[bold green]大池导入完成[/bold green]",
            border_style="green",
        )
    )


@watchlist_app.command("decouple-etfs")
def watchlist_decouple_etfs() -> None:
    """将混排在截面池中的 A 股 ETF 与重复高波 ETF 停用，仅保留 4 只低相关跨类避险 ETF。"""
    service = _get_service()
    res = service.decouple_etf_pool(keep_defensive_only=True)
    console.print(
        f"[green]ETF 池解耦完成：[/green]停用混排/重复 ETF {res['deactivated']} 只，"
        f"保护持仓 {res['protected']} 只，确保 4 只核心避险 ETF 在池（新增 {res['defensive_added']} 只）。"
    )


@watchlist_app.command("enrich-meta")
def watchlist_enrich_meta(
    sw_industry: bool = typer.Option(
        True,
        "--sw-industry/--raw-industry",
        help="统一归一化为申万一级行业（31类）",
    ),
) -> None:
    """批量补全当前自选池的申万一级行业分类、上市日期与 ST 状态。"""
    service = _get_service()
    with console.status("[bold cyan]正在补全自选池申万一级行业与上市元数据...[/bold cyan]"):
        res = service.enrich_watchlist_metadata(prefer_sw_industry=sw_industry)
    console.print(
        f"[green]元数据补全完成：[/green]处理 {res['total']} 只，更新 {res['updated']} 只，行业已标注 {res['industry_filled']} 只。"
    )


@watchlist_app.command("screen-fundamentals")
def watchlist_screen_fundamentals(
    as_of: Optional[str] = typer.Option(None, "--date", help="排雷评估基准日期 YYYY-MM-DD（默认今日）"),
) -> None:
    """运行季度基本面排雷（净资产为负 / 连续两年亏损 / 审计意见非标），并同步标记到数据库与最新快照。"""
    service = _get_service()
    with console.status("[bold cyan]正在执行全池季度基本面排雷...[/bold cyan]"):
        res = service.refresh_fundamental_risk(as_of_date=as_of)
    flagged_list = res.get("flagged_codes") or []
    preview = ", ".join(flagged_list[:15]) + (f" 等共 {len(flagged_list)} 只" if len(flagged_list) > 15 else "")
    console.print(
        Panel(
            f"[bold]股票池总数[/bold]：{res['total']} 只  |  "
            f"[bold]成功评估[/bold]：{res['evaluated']} 只  |  "
            f"[bold]命中排雷[/bold]：[bold red]{res['flagged']}[/bold red] 只\n"
            f"[bold]排雷标的[/bold]：{preview or '无'}",
            title="[bold green]季度基本面排雷完成[/bold green]",
            border_style="green",
        )
    )


@watchlist_app.command("sync-events")
def watchlist_sync_events(
    as_of: Optional[str] = typer.Option(None, "--date", help="基准日期 YYYY-MM-DD（默认今日）"),
    lookahead_days: int = typer.Option(35, "--lookahead-days", help="限售解禁向后拉取的自然日天数（默认 35 天）"),
) -> None:
    """同步东财限售股解禁日历与业绩预告到本地数据库，供 14:30 前置风控排雷。"""
    service = _get_service()
    with console.status("[bold cyan]正在同步限售股解禁日历与业绩预告...[/bold cyan]"):
        res = service.sync_event_risks(
            as_of_date=as_of,
            unlock_lookahead_calendar_days=lookahead_days,
        )
    warns = res.get("warnings") or []
    console.print(
        Panel(
            f"[bold]基准日期[/bold]：{res['as_of_date']}  |  [bold]解禁窗口至[/bold]：{res['unlock_window_end']}\n"
            f"[bold]业绩预告报告期[/bold]：{', '.join(res.get('report_dates') or []) or '-'}\n"
            f"[bold]写入限售解禁[/bold]：{res['unlocks_written']} 条  |  "
            f"[bold]写入业绩预告[/bold]：{res['forecasts_written']} 条"
            + ("\n[yellow]提示：[/yellow]" + "；".join(warns) if warns else ""),
            title="[bold green]事件风险数据同步完成[/bold green]",
            border_style="yellow" if warns else "green",
        )
    )


@watchlist_app.command("backfill-snapshots")
def watchlist_backfill_snapshots(
    start: str = typer.Option("2015-01-01", "--start", help="历史快照起始日期 YYYY-MM-DD"),
    end: Optional[str] = typer.Option(None, "--end", help="历史快照结束日期 YYYY-MM-DD（默认今日）"),
    preset: list[str] = typer.Option(
        ["csi800"],
        "--preset",
        "-p",
        help="历史成分股预设（BaoStock 支持 hs300 / zz500 / sz50 / csi800，其余按本地上市日期因果重建）",
    ),
    fundamental_risk: bool = typer.Option(
        False,
        "--fundamental-risk/--no-fundamental-risk",
        help="是否按季度同步回填历史基本面排雷标记",
    ),
) -> None:
    """按季度补录历史 PIT 股票池快照（universe_snapshots），消除回测幸存者偏差。"""
    service = _get_service()
    with console.status(f"[bold cyan]正在回填 {start} ~ {end or '今日'} 季度 PIT 股票池快照...[/bold cyan]"):
        res = service.backfill_universe_snapshots(
            start_date=start,
            end_date=end,
            presets=preset,
            include_fundamental_risk=fundamental_risk,
        )
    warns = res.get("warnings") or []
    console.print(
        Panel(
            f"[bold]快照池名[/bold]：{res['universe_name']}  |  "
            f"[bold]写入季度数[/bold]：{res['dates_written']}  |  "
            f"[bold]总记录数[/bold]：{res['rows_written']:,}"
            + ("\n[yellow]提示：[/yellow]" + "；".join(warns) if warns else ""),
            title="[bold green]历史 PIT 快照回填完成[/bold green]",
            border_style="green",
        )
    )


@watchlist_app.command("sync-etf-ca")
def watchlist_sync_etf_ca(
    codes: Optional[str] = typer.Option(None, "--codes", help="逗号分隔的 ETF 代码（默认同步观察池全部启用 ETF）"),
) -> None:
    """同步避险/观察池 ETF 的官方分红与折算公司行为至本地库（P1-2）。"""
    service = _get_service()
    code_list = [c.strip() for c in codes.split(",") if c.strip()] if codes else None
    with console.status("[bold cyan]正在同步 ETF 官方分红/折算记录...[/bold cyan]"):
        res = service.sync_etf_corporate_actions(codes=code_list)
    errs = res.get("errors") or {}
    per_code = res.get("per_code") or {}
    detail = "  ".join(f"{k}:{v}" for k, v in per_code.items())
    console.print(
        Panel(
            f"[bold]目标 ETF[/bold]：{', '.join(res.get('codes') or []) or '-'}\n"
            f"[bold]同步记录总数[/bold]：{res.get('total_actions', 0)}  |  "
            f"[bold]分标的[/bold]：{detail or '-'}  |  "
            f"[bold]失败[/bold]：{len(errs)}"
            + ("\n[yellow]错误：[/yellow]" + "；".join(f"{k}({v})" for k, v in errs.items()) if errs else ""),
            title="[bold green]ETF 公司行为同步完成[/bold green]",
            border_style="green" if not errs else "yellow",
        )
    )


@watchlist_app.command("backfill-pit-proxy")
def watchlist_backfill_pit_proxy(
    start_date: str = typer.Option("2015-01-01", "--start", help="起始日期 YYYY-MM-DD"),
    end_date: Optional[str] = typer.Option(None, "--end", help="结束日期 YYYY-MM-DD（默认不限）"),
    base_universe: str = typer.Option("csi800", "--base", help="基础 PIT 快照池名"),
    target_universe: str = typer.Option("csi800_liq1000", "--target", help="目标写入池名"),
    liq_top_n: int = typer.Option(1000, "--top-n", help="按历史 ADV 补充的非基池流动性前 N 只"),
    adv_window: int = typer.Option(20, "--adv-window", help="历史日均成交额窗口（交易日）"),
) -> None:
    """基于本地历史日线因果回填 csi800_liq1000 历史 PIT 代理快照（P1-3）。"""
    service = _get_service()
    with console.status("[bold cyan]正在基于本地日线因果构建 csi800_liq1000 PIT 代理快照...[/bold cyan]"):
        res = service.backfill_csi800_liq1000_pit_proxy(
            start_date=start_date,
            end_date=end_date,
            base_universe=base_universe,
            target_universe=target_universe,
            liq_top_n=liq_top_n,
            adv_window=adv_window,
        )
    dr = res.get("date_range") or []
    dr_str = f"{dr[0]} ~ {dr[-1]}" if len(dr) >= 2 else "-"
    console.print(
        Panel(
            f"[bold]基础池 → 目标池[/bold]：{res['base_universe']} → {res['target_universe']}\n"
            f"[bold]写入快照日数[/bold]：{res['snapshot_count']}  |  "
            f"[bold]总写入条数[/bold]：{res['total_rows']:,}  |  "
            f"[bold]平均每期标的数[/bold]：{res.get('avg_members_per_date', 0.0)}\n"
            f"[bold]日期区间[/bold]：{dr_str}",
            title="[bold green]PIT 代理快照回填完成[/bold green]",
            border_style="green",
        )
    )
