"""CLI 双账本管理、持仓校准、除权处理与成交流水命令。"""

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

from astock_quant.cli.app import account_app, console, trade_app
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



@account_app.command("status")
def account_status(
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
) -> None:
    """查看指定账本的资产概况、持仓明细及费率配置。"""
    service = _get_service()
    try:
        summary = service.get_account_summary(account)
        fees = service.get_account_fees(account)
    except Exception as exc:
        console.print(f"[bold red]查询账本失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    pnl_color = "red" if summary.total_pnl >= 0 else "green"
    lines = [
        f"[bold]账本[/bold]：{summary.label} ([cyan]{summary.account}[/cyan])",
        f"[bold]初始本金[/bold]：¥{_fmt_money(summary.initial_capital)}   "
        f"[bold]累计净出入金[/bold]：¥{_fmt_money(summary.net_cash_flow, signed=True)}   "
        f"[bold]总资产[/bold]：[bold]¥{_fmt_money(summary.total_equity)}[/bold]   "
        f"[bold]累计盈亏[/bold]：[{pnl_color}]{_fmt_money(summary.total_pnl, signed=True)} "
        f"({_fmt_pct(summary.total_pnl_pct, signed=True)})[/{pnl_color}]",
        f"[bold]总份额[/bold]：{summary.total_shares:,.2f}   "
        f"[bold]单位净值 (unit_nav)[/bold]：{summary.unit_nav:.4f}",
        f"[bold]持仓市值[/bold]：¥{_fmt_money(summary.market_value)}   "
        f"[bold]可用现金[/bold]：¥{_fmt_money(summary.cash)}   "
        f"[bold]当前仓位[/bold]：{_fmt_pct(summary.position_ratio)}",
        f"[bold]费率配置[/bold]：股票佣金 {fees.stock_commission_rate*10000:.2f}‱ (最低¥{fees.stock_min_commission:.1f}) / "
        f"印花税 {fees.stock_stamp_duty_rate*1000:.2f}‰  |  "
        f"ETF佣金 {fees.etf_commission_rate*10000:.2f}‱ ({'免5' if fees.etf_exempt_min5 else f'最低¥{fees.etf_min_commission:.1f}'})",
    ]
    console.print(Panel("\n".join(lines), title="[bold cyan]账本状态[/bold cyan]", border_style="cyan"))

    if not summary.positions:
        console.print("[dim]当前无持仓。[/dim]")
        return

    table = Table(title="当前持仓明细", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("代码", style="cyan")
    table.add_column("名称")
    table.add_column("类型", justify="center")
    table.add_column("总股数", justify="right")
    table.add_column("T+1可卖", justify="right")
    table.add_column("成本价", justify="right")
    table.add_column("现价", justify="right")
    table.add_column("市值", justify="right")
    table.add_column("浮盈亏", justify="right")
    table.add_column("入场日", justify="center")

    for pos in summary.positions:
        c = "red" if pos.unrealized_pnl >= 0 else "green"
        table.add_row(
            pos.code,
            pos.name,
            pos.asset_type.value,
            str(pos.total_shares),
            str(pos.available_shares),
            _fmt_price(pos.avg_cost),
            _fmt_price(pos.last_price),
            f"¥{_fmt_money(pos.market_value)}",
            f"[{c}]{_fmt_money(pos.unrealized_pnl, signed=True)} ({_fmt_pct(pos.unrealized_pnl_pct, signed=True)})[/{c}]",
            pos.entry_date,
        )
    console.print(table)


@account_app.command("import-pos")
def account_import_pos(
    account: str = typer.Option(..., "--account", "-a", help="目标账本 (paper / live)"),
    code: str = typer.Option(..., "--code", "-c", help="证券代码"),
    shares: int = typer.Option(..., "--shares", "-s", help="当前持股数量"),
    cost: float = typer.Option(..., "--cost", help="持仓成本价（元）"),
    trade_date: Optional[str] = typer.Option(None, "--date", help="建仓日期 YYYY-MM-DD（默认今日）"),
    cash: Optional[float] = typer.Option(None, "--cash", help="同步校准账本可用现金（可选）"),
    name: str = typer.Option("", "--name", help="标的名称（留空自动识别）"),
) -> None:
    """导入同花顺/券商已有持仓，并可选同步可用现金。"""
    service = _get_service()
    try:
        norm = normalize_code(code)
        wl = service.db.get_watchlist_item(norm)
        atype = wl.asset_type if wl else detect_asset_type(norm)
        resolved_name = name.strip() or (wl.name if wl else "")
        if not resolved_name:
            try:
                fetched = service.market_data.provider.lookup_symbol_name(norm)
                resolved_name = fetched or norm
            except Exception:
                resolved_name = norm

        entry_atr = 0.0
        bars = service.get_symbol_bars(norm, include_indicators=True)
        if not bars.empty and "atr_raw" in bars.columns:
            last_atr = bars.iloc[-1]["atr_raw"]
            if last_atr == last_atr and float(last_atr) > 0:
                entry_atr = float(last_atr)

        entry_dt = trade_date or date.today().isoformat()
        pos = service.import_position(
            account=account,
            code=norm,
            name=resolved_name,
            asset_type=atype,
            shares=shares,
            avg_cost=cost,
            entry_date=entry_dt,
            set_cash=cash,
            entry_atr=entry_atr,
        )
    except Exception as exc:
        console.print(f"[bold red]导入持仓失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    msg = (
        f"[green]已导入持仓至 {account}：[/green]{pos.name} ({pos.code}) | "
        f"{pos.total_shares}股 @ 成本 {_fmt_price(pos.avg_cost)} | 入场日 {pos.entry_date}"
    )
    if cash is not None:
        msg += f" | 现金已同步为 ¥{_fmt_money(cash)}"
    console.print(msg)


@account_app.command("adjust-cash")
def account_adjust_cash(
    account: str = typer.Option(..., "--account", "-a", help="账本名称 (paper / live)"),
    cash: float = typer.Option(..., "--cash", help="校准后的可用现金（元）"),
    initial: Optional[float] = typer.Option(None, "--initial", help="同时更新初始本金（可选）"),
) -> None:
    """校准账本可用现金及可选初始本金。"""
    service = _get_service()
    try:
        service.adjust_cash(account=account, new_cash=cash, new_initial_capital=initial)
    except Exception as exc:
        console.print(f"[bold red]调整现金失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    extra = f"，初始本金已更新为 ¥{_fmt_money(initial)}" if initial is not None else ""
    console.print(f"[green]账本 {account} 可用现金已校准为 ¥{_fmt_money(cash)}{extra}。[/green]")


@account_app.command("cashflow")
def account_cashflow(
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
    amount: float = typer.Option(..., "--amount", help="出入金金额（正数为入金，负数为出金，单位元）"),
    flow_date: Optional[str] = typer.Option(None, "--date", help="出入金日期 YYYY-MM-DD（默认今日）"),
    note: str = typer.Option("", "--note", help="出入金备注"),
) -> None:
    """登记账本出入金流水，按当前单位净值申购或赎回份额（保持 unit_nav 不变）。"""
    service = _get_service()
    dt = flow_date or date.today().isoformat()
    try:
        rec = service.record_cash_flow(
            account=account,
            flow_date=dt,
            amount=amount,
            note=note,
        )
        summary = service.get_account_summary(account)
    except Exception as exc:
        console.print(f"[bold red]出入金登记失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    kind = "入金" if rec.amount > 0 else "出金"
    color = "green" if rec.amount > 0 else "yellow"
    console.print(
        Panel(
            f"[bold]账本[/bold]：{summary.label} ([cyan]{account}[/cyan])  |  "
            f"[bold]日期[/bold]：{rec.flow_date}  |  "
            f"[bold]类型[/bold]：[{color}]{kind}[/{color}]\n"
            f"[bold]出入金金额[/bold]：¥{_fmt_money(rec.amount, signed=True)}  |  "
            f"[bold]单位净值 (unit_nav)[/bold]：{rec.unit_nav:.4f}\n"
            f"[bold]份额变动 (shares_delta)[/bold]：{rec.shares_delta:+,.2f}  |  "
            f"[bold]最新总份额 (total_shares)[/bold]：{summary.total_shares:,.2f}\n"
            f"[bold]最新可用现金 (cash)[/bold]：¥{_fmt_money(summary.cash)}  |  "
            f"[bold]总资产[/bold]：¥{_fmt_money(summary.total_equity)}"
            + (f"\n[bold]备注[/bold]：{rec.note}" if rec.note else ""),
            title=f"[bold {color}]出入金登记成功 ({account} · #{rec.id or '-'})[/bold {color}]",
            border_style=color,
        )
    )


@account_app.command("corporate-action")
def account_corporate_action(
    account: str = typer.Option(..., "--account", "-a", help="账本名称 (paper / live)"),
    code: str = typer.Option(..., "--code", "-c", help="证券代码"),
    dividend: float = typer.Option(0.0, "--dividend", help="每股现金分红（元，如 10派5元 填 0.5）"),
    bonus: float = typer.Option(0.0, "--bonus", help="每股送转股比例（如 10送转3股 填 0.3）"),
    trade_date: str = typer.Option("", "--date", help="除权除息日期 YYYY-MM-DD（可选）"),
) -> None:
    """对持仓执行分红派息 / 送转股除权校准。"""
    service = _get_service()
    try:
        updated = service.apply_manual_corporate_action(
            account=account,
            code=code,
            cash_dividend_per_share=dividend,
            bonus_shares_ratio=bonus,
            trade_date=trade_date,
        )
    except Exception as exc:
        console.print(f"[bold red]除权校准失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if updated is None:
        console.print(f"[yellow]账本 {account} 当前未持有 {code}，未执行校准。[/yellow]")
        return

    console.print(
        f"[green]除权校准完成：[/green]{updated.name} ({updated.code}) | "
        f"最新股数={updated.total_shares} | 调整后成本={_fmt_price(updated.avg_cost)} | "
        f"峰值价={_fmt_price(updated.peak_price)}"
    )


@account_app.command("apply-ca")
def account_apply_pending_ca(
    account: str = typer.Option(..., "--account", "-a", help="账本名称 (paper / live)"),
    code: str = typer.Option(..., "--code", "-c", help="证券代码"),
    trade_date: str = typer.Option(..., "--date", help="除权除息日期 YYYY-MM-DD"),
) -> None:
    """将系统自动识别的除权除息事件一键同步到指定账本并标记已处理。"""
    service = _get_service()
    try:
        updated = service.apply_pending_corporate_action(account=account, code=code, ex_date=trade_date)
    except Exception as exc:
        console.print(f"[bold red]同步除权失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    if updated is None:
        console.print(f"[yellow]账本 {account} 当前未持有 {code}，已标记跳过。[/yellow]")
        return

    console.print(
        f"[green]除权同步完成：[/green]{updated.name} ({updated.code}) | "
        f"最新股数={updated.total_shares} | 调整后成本={_fmt_price(updated.avg_cost)} | "
        f"峰值价={_fmt_price(updated.peak_price)}"
    )


@account_app.command("reset")
def account_reset(
    account: str = typer.Option(..., "--account", "-a", help="账本名称 (paper / live)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="重置后的初始资金（留空使用默认 20万/10万）"),
) -> None:
    """清空指定账本的持仓、流水与净值历史并重置初始本金。"""
    service = _get_service()
    try:
        service.reset_account(account=account, initial_capital=capital)
        summary = service.get_account_summary(account)
    except Exception as exc:
        console.print(f"[bold red]重置账本失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(
        f"[green]账本 {account} 已重置：[/green]初始资金 = ¥{_fmt_money(summary.initial_capital)}，"
        f"可用现金 = ¥{_fmt_money(summary.cash)}"
    )


@account_app.command("slippage")
def account_slippage(
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 YYYY-MM-DD"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 YYYY-MM-DD"),
    mode: str = typer.Option("preclose", "--mode", help="对比信号模式：preclose 或 review"),
) -> None:
    """对比 14:30 建议单与实际成交流水，统计执行缺口（Implementation Shortfall，P0-3）。"""
    service = _get_service()
    rep = service.compute_execution_shortfall(
        account=account,
        start_date=start,
        end_date=end,
        mode=mode,
    )
    console.print(
        Panel(
            f"[bold]账本[/bold]：{rep.account}  |  [bold]区间[/bold]：{rep.start_date or '-'} ~ {rep.end_date or '-'}\n"
            f"[bold]建议单[/bold]：{rep.signal_order_count}（已成交 {rep.matched_count} / 部分成交 {rep.partial_count} / 漏单 {rep.missed_count} / 计划外 {rep.unplanned_count} / 成交率 {rep.fill_rate * 100:.1f}%）\n"
            f"[bold]加权滑点[/bold]：{rep.weighted_slippage_bps:+.2f} bps  |  "
            f"[bold]总成本(含费)[/bold]：{rep.weighted_total_cost_bps:+.2f} bps\n"
            f"[bold]成交总额[/bold]：¥{rep.total_filled_notional:,.2f}  |  "
            f"[bold]显性费用[/bold]：¥{rep.total_explicit_fees:,.2f}",
            title="[bold cyan]执行缺口（Implementation Shortfall）报告[/bold cyan]",
            border_style="cyan",
        )
    )
    if rep.items:
        tbl = Table(title=f"明细（共 {len(rep.items)} 条，展示最近 30 条）", show_lines=False)
        tbl.add_column("日期")
        tbl.add_column("代码")
        tbl.add_column("方向")
        tbl.add_column("状态")
        tbl.add_column("建议价", justify="right")
        tbl.add_column("成交价", justify="right")
        tbl.add_column("建议/实成股数", justify="right")
        tbl.add_column("滑点(bps)", justify="right")
        tbl.add_column("费用", justify="right")
        for it in rep.items[-30:]:
            tbl.add_row(
                it.trade_date,
                it.code,
                it.side,
                it.status,
                f"{it.ref_price:.3f}" if it.ref_price > 0 else "-",
                f"{it.avg_fill_price:.3f}" if it.avg_fill_price > 0 else "-",
                f"{it.suggested_shares}/{it.filled_shares}",
                f"{it.slippage_bps:+.1f}" if it.slippage_bps is not None else "-",
                f"¥{it.explicit_fee:.2f}",
            )
        console.print(tbl)


@account_app.command("import-csv")
def account_import_csv(
    csv_path: str = typer.Argument(..., help="券商导出交割单 CSV 文件路径（支持 UTF-8 / GBK）"),
    account: str = typer.Option("live", "--account", "-a", help="目标账本名称 (live / paper)"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预览解析结果，不写入账本"),
    override_t1: bool = typer.Option(False, "--override-t1", help="补录历史交割单时跳过 T+1 校验"),
) -> None:
    """从主流券商交割单 CSV 批量导入成交记录并自动幂等去重（P2-2）。"""
    service = _get_service()
    try:
        res = service.import_broker_trades_csv(
            account=account,
            csv_path=csv_path,
            dry_run=dry_run,
            override_t1=override_t1,
        )
    except Exception as exc:
        console.print(f"[bold red]导入交割单失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    tag = "（预演模式，未落库）" if res.dry_run else ""
    lines = [
        f"[bold]账本[/bold]：{res.account}  |  [bold]文件[/bold]：{res.csv_path} {tag}",
        f"[bold]总行数[/bold]：{res.total_rows}  |  [bold]导入[/bold]：{res.imported_count}  |  "
        f"[bold]去重跳过[/bold]：{res.skipped_duplicate_count}  |  [bold]无效/非买卖跳过[/bold]：{res.skipped_invalid_count}",
    ]
    if res.errors:
        lines.append("[yellow]错误明细（前 10 条）：[/yellow]\n" + "\n".join(res.errors[:10]))
    console.print(
        Panel(
            "\n".join(lines),
            title="[bold green]券商交割单导入完成[/bold green]",
            border_style="green" if not res.errors else "yellow",
        )
    )


# ============================================================
# Subcommand group: trade
# ============================================================


@trade_app.command("record")
def trade_record(
    account: str = typer.Option(..., "--account", "-a", help="账本名称 (paper / live)"),
    side: str = typer.Option(..., "--side", help="成交方向：BUY 或 SELL"),
    code: str = typer.Option(..., "--code", "-c", help="证券代码"),
    shares: int = typer.Option(..., "--shares", "-s", help="成交股数"),
    price: float = typer.Option(..., "--price", "-p", help="成交均价（元）"),
    trade_date: Optional[str] = typer.Option(None, "--date", help="成交日期 YYYY-MM-DD（默认今日）"),
    fee: Optional[float] = typer.Option(None, "--fee", help="券商实收总费用（留空按账本费率自动计算）"),
    note: str = typer.Option("", "--note", help="成交备注"),
    override_t1: bool = typer.Option(False, "--override-t1", help="强制跳过 T+1 可卖校验（慎用）"),
) -> None:
    """录入一笔已成交的买入或卖出记录，自动更新账本现金、持仓与费用。"""
    side_upper = side.strip().upper()
    if side_upper not in ("BUY", "SELL"):
        console.print("[bold red]--side 必须为 BUY 或 SELL[/bold red]")
        raise typer.Exit(code=1)

    service = _get_service()
    dt = trade_date or date.today().isoformat()
    try:
        rec = service.record_trade(
            account=account,
            trade_date=dt,
            code=code,
            side=OrderSide(side_upper),
            shares=shares,
            price=price,
            custom_fee=fee,
            note=note,
            override_t1=override_t1,
        )
    except Exception as exc:
        console.print(f"[bold red]录入成交失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    side_style = "bold red" if rec.side == OrderSide.BUY else "bold green"
    side_cn = "买入" if rec.side == OrderSide.BUY else "卖出"
    console.print(
        Panel(
            f"[{side_style}]{side_cn}[/{side_style}] {rec.name} ([cyan]{rec.code}[/cyan]) "
            f"{rec.shares} 股 @ {_fmt_price(rec.price)}\n"
            f"成交额：¥{_fmt_money(rec.gross_amount)} | 费用：¥{rec.total_fee:.2f} "
            f"(佣金 ¥{rec.commission:.2f} / 印花税 ¥{rec.stamp_duty:.2f} / 过户费 ¥{rec.transfer_fee:.2f})\n"
            f"资金变动：¥{_fmt_money(rec.net_cash_flow, signed=True)} | 成交日期：{rec.trade_date}",
            title=f"[bold green]成交已录入 ({account} · #{rec.id})[/bold green]",
            border_style="green",
        )
    )


@trade_app.command("list")
def trade_list(
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
    limit: int = typer.Option(30, "--limit", "-n", help="最多展示条数"),
) -> None:
    """查看账本历史成交记录。"""
    service = _get_service()
    trades = service.db.list_trades(account, limit=limit)
    if not trades:
        console.print(f"[dim]账本 {account} 暂无成交记录。[/dim]")
        return

    table = Table(title=f"成交流水 ({account} · 最近 {len(trades)} 笔)", box=box.ROUNDED, header_style="bold cyan")
    table.add_column("ID", justify="right", style="dim")
    table.add_column("日期", no_wrap=True)
    table.add_column("方向", justify="center", no_wrap=True)
    table.add_column("代码", style="cyan", no_wrap=True)
    table.add_column("名称", no_wrap=True)
    table.add_column("股数", justify="right")
    table.add_column("成交价", justify="right")
    table.add_column("成交额", justify="right")
    table.add_column("总费用", justify="right")
    table.add_column("资金变动", justify="right")
    table.add_column("备注", overflow="fold")

    for t in trades:
        side_txt = (
            Text("买入", style="bold red") if t.side == OrderSide.BUY else Text("卖出", style="bold green")
        )
        table.add_row(
            str(t.id or "-"),
            t.trade_date,
            side_txt,
            t.code,
            t.name,
            str(t.shares),
            _fmt_price(t.price),
            f"¥{_fmt_money(t.gross_amount)}",
            f"¥{t.total_fee:.2f}",
            f"¥{_fmt_money(t.net_cash_flow, signed=True)}",
            t.note or "-",
        )
    console.print(table)


@trade_app.command("confirm")
def trade_confirm(
    account: str = typer.Option("live", "--account", "-a", help="账本名称 (live / paper)"),
    trade_date: Optional[str] = typer.Option(None, "--date", help="对应 14:30 建议单日期 YYYY-MM-DD（默认最新）"),
    confirm_all: bool = typer.Option(False, "--all", help="一键按建议限价/参考价与股数全量确认入账"),
    skip_all: bool = typer.Option(False, "--skip-all", help="将当日未确认建议单全部标记为跳过"),
) -> None:
    """极简成交确认：按当日 14:30 建议单（先卖后买）一键确认或微调成交价/股数入账。"""
    service = _get_service()
    rep_date, pending = service.get_unconfirmed_preclose_orders(account=account, trade_date=trade_date)
    if not pending:
        console.print(f"[green]账本 {account} ({rep_date or '最近'}) 暂无待确认的 14:30 建议单。[/green]")
        return

    table = Table(
        title=f"待确认 14:30 建议单 ({account} · {rep_date})",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    table.add_column("#", justify="right", style="dim")
    table.add_column("方向", justify="center")
    table.add_column("代码", style="cyan")
    table.add_column("名称")
    table.add_column("建议股数", justify="right")
    table.add_column("建议限价", justify="right")
    table.add_column("参考价", justify="right")
    for idx, o in enumerate(pending, start=1):
        side_txt = Text("卖出", style="bold green") if o.side == OrderSide.SELL else Text("买入", style="bold red")
        lim_px = o.suggested_limit_price or o.ref_price
        table.add_row(
            str(idx),
            side_txt,
            o.code,
            o.name,
            str(abs(o.delta_shares)),
            _fmt_price(lim_px),
            _fmt_price(o.ref_price),
        )
    console.print(table)

    entries: list[dict[str, Any]] = []
    if confirm_all and skip_all:
        console.print("[bold red]--all 与 --skip-all 不能同时使用。[/bold red]")
        raise typer.Exit(code=1)

    if confirm_all:
        for o in pending:
            entries.append(
                {
                    "code": o.code,
                    "side": o.side,
                    "shares": abs(o.delta_shares),
                    "price": o.suggested_limit_price or o.ref_price,
                    "note": "CLI 一键确认 14:30 建议单",
                }
            )
    elif skip_all:
        for o in pending:
            entries.append({"code": o.code, "side": o.side, "skip": True})
    else:
        for o in pending:
            side_cn = "卖出" if o.side == OrderSide.SELL else "买入"
            def_shares = abs(o.delta_shares)
            def_px = o.suggested_limit_price or o.ref_price
            choice = typer.prompt(
                f"[{side_cn}] {o.code} {o.name} {def_shares}股 @ {_fmt_price(def_px)} "
                "(回车确认 / e=微调价格股数 / s=跳过)",
                default="y",
            ).strip().lower()
            if choice == "s":
                entries.append({"code": o.code, "side": o.side, "skip": True})
            elif choice == "e":
                new_shares = int(typer.prompt("实际成交股数", default=def_shares))
                new_px = float(typer.prompt("实际成交均价", default=def_px))
                entries.append(
                    {
                        "code": o.code,
                        "side": o.side,
                        "shares": new_shares,
                        "price": new_px,
                        "note": "CLI 微调确认 14:30 建议单",
                    }
                )
            else:
                entries.append(
                    {
                        "code": o.code,
                        "side": o.side,
                        "shares": def_shares,
                        "price": def_px,
                        "note": "CLI 确认 14:30 建议单",
                    }
                )

    res = service.confirm_preclose_orders(account=account, entries=entries, trade_date=rep_date)
    console.print(
        Panel(
            f"[bold]已入账[/bold]：{len(res['recorded'])} 笔   "
            f"[bold]已跳过[/bold]：{len(res['skipped'])} 笔   "
            f"[bold]失败[/bold]：{len(res['errors'])} 笔"
            + ("\n[red]" + "；".join(res["errors"]) + "[/red]" if res["errors"] else ""),
            title=f"[bold green]成交确认完成 ({account} · {rep_date})[/bold green]",
            border_style="green" if not res["errors"] else "yellow",
        )
    )
