from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Optional

import typer
from rich import box
from rich.console import Console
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
from astock_quant.core.logging_config import setup_logging
from astock_quant.service import QuantService

console = Console()

app = typer.Typer(
    help="AStock Quant — A股自选股/ETF 量化决策与双账本工具",
    no_args_is_help=True,
)
watchlist_app = typer.Typer(help="管理自选股/ETF观察池", no_args_is_help=True)
account_app = typer.Typer(help="管理模拟盘/实盘双账本与持仓校准", no_args_is_help=True)
trade_app = typer.Typer(help="录入与查询成交流水", no_args_is_help=True)
data_app = typer.Typer(help="数据质量巡检、回填、在线热备与导出", no_args_is_help=True)
ops_app = typer.Typer(help="日常运维自检与未成交提醒（fail-closed）", no_args_is_help=True)

app.add_typer(watchlist_app, name="watchlist")
app.add_typer(account_app, name="account")
app.add_typer(trade_app, name="trade")
app.add_typer(data_app, name="data")
app.add_typer(ops_app, name="ops")


@app.callback()
def _cli_callback(
    verbose: bool = typer.Option(
        False,
        "--verbose",
        "-v",
        help="启用详细调试日志 (DEBUG 级别)",
    ),
) -> None:
    setup_logging(verbose=verbose)


_REGIME_STYLE: dict[MarketRegime, tuple[str, str]] = {
    MarketRegime.BULL: ("多头顺势 (BULL)", "bold green"),
    MarketRegime.NEUTRAL: ("震荡均衡 (NEUTRAL)", "bold yellow"),
    MarketRegime.BEAR: ("弱势防守 (BEAR)", "bold red"),
    MarketRegime.CRASH: ("极端下跌 (CRASH)", "bold white on red"),
}

_ACTION_STYLE: dict[SignalAction, tuple[str, str]] = {
    SignalAction.BUY: ("买", "bold red"),
    SignalAction.SELL: ("卖", "bold green"),
    SignalAction.HOLD: ("持有", "yellow"),
    SignalAction.WAIT: ("观望", "dim"),
}


def _get_service(use_draft: bool = False) -> QuantService:
    from astock_quant.config import load_infra_config
    from astock_quant.storage.db import QuantDB

    infra = load_infra_config()
    db = QuantDB(
        infra.resolve_db_path(),
        busy_timeout_ms=infra.database.busy_timeout_ms,
        synchronous=infra.database.synchronous,
    )
    if use_draft:
        return QuantService.for_draft(db=db, infra_config=infra)
    return QuantService.for_release(db=db, infra_config=infra)


def _fmt_price(val: float | None) -> str:
    if val is None or val <= 0:
        return "-"
    return f"{val:.3f}" if val < 10 else f"{val:.2f}"


def _fmt_money(val: float, signed: bool = False) -> str:
    return f"{val:+,.2f}" if signed else f"{val:,.2f}"


def _fmt_pct(val: float, signed: bool = False) -> str:
    return f"{val:+.2%}" if signed else f"{val:.1%}"


def _fmt_ratio(val: float | None, win_rate: float = 0.0) -> str:
    if val is None:
        return "∞ (全胜)" if win_rate > 0 else "-"
    return f"{val:.2f}"


def _action_text(action: SignalAction, executable: bool) -> Text:
    label, style = _ACTION_STYLE.get(action, (action.value, ""))
    if action in (SignalAction.BUY, SignalAction.SELL) and not executable:
        label = f"{label}(受限)"
    return Text(label, style=style)


def _format_stops(order: OrderPlan) -> str:
    parts: list[str] = []
    if order.hard_stop_price is not None:
        parts.append(f"止损 {_fmt_price(order.hard_stop_price)}")
    if order.trailing_stop_price is not None:
        parts.append(f"止盈 {_fmt_price(order.trailing_stop_price)}")
    return "\n".join(parts) if parts else "-"


def _format_triggers(order: OrderPlan) -> str:
    parts: list[str] = []
    if order.next_buy_trigger_price is not None:
        parts.append(f"买 {_fmt_price(order.next_buy_trigger_price)}")
    if order.next_sell_trigger_price is not None:
        parts.append(f"卖 {_fmt_price(order.next_sell_trigger_price)}")
    return "\n".join(parts) if parts else "-"


def _render_decision_report(report: DecisionReport) -> None:
    mode_label = "14:30 尾盘实时确认" if report.mode == "preclose" else "盘后复盘"

    if report.is_intraday_preview:
        console.print(
            Panel(
                "[bold yellow]⚠ 当前处于 14:30 前盘中预览时段[/bold yellow]\n"
                "成交量已按 A 股日内 U 型曲线折算，当前信号仅供提前观察；\n"
                "请于 [bold]14:30 ~ 14:55[/bold] 再次执行 [cyan]astock preclose[/cyan] 确认最终可执行指令。",
                title="[bold yellow]盘中预览提醒[/bold yellow]",
                border_style="yellow",
                box=box.DOUBLE,
            )
        )

    regime_label, regime_style = _REGIME_STYLE.get(
        report.regime.regime, (report.regime.regime.value, "bold")
    )
    pnl_color = "red" if report.summary.total_pnl >= 0 else "green"

    style_tags: list[str] = []
    for bm_code, st_reg in report.style_regimes.items():
        style_tags.append(f"{bm_code}:{st_reg.regime.value}({st_reg.ret_20d:+.1%})")
    style_line = (
        f"[bold]风格基准[/bold]：{'  |  '.join(style_tags)}"
        if style_tags
        else ""
    )

    summary_lines = [
        f"[bold]账户[/bold]：{report.summary.label} ([cyan]{report.account}[/cyan])   "
        f"[bold]模式[/bold]：{mode_label}   [bold]基准日[/bold]：{report.as_of_date}",
        f"[bold]大盘环境[/bold]：[{regime_style}]{regime_label}[/{regime_style}]  "
        f"主基准={_fmt_price(report.regime.close)} (MA20={_fmt_price(report.regime.ma20)} / MA60={_fmt_price(report.regime.ma60)})  "
        f"总仓位上限=[bold]{_fmt_pct(report.regime.max_total_exposure)}[/bold]  "
        f"买入阈值=[bold]{report.regime.buy_threshold:.1f}分[/bold]",
        *([style_line] if style_line else []),
        f"[bold]大盘结论[/bold]：{report.regime.summary}",
        f"[bold]资产概览[/bold]：总资产 [bold]¥{_fmt_money(report.summary.total_equity)}[/bold]  |  "
        f"持仓市值 ¥{_fmt_money(report.summary.market_value)}  |  "
        f"可用现金 ¥{_fmt_money(report.summary.cash)}  |  "
        f"仓位 [bold]{_fmt_pct(report.summary.position_ratio)}[/bold]  |  "
        f"累计盈亏 [{pnl_color}]{_fmt_money(report.summary.total_pnl, signed=True)} "
        f"({_fmt_pct(report.summary.total_pnl_pct, signed=True)})[/{pnl_color}]",
    ]
    console.print(
        Panel(
            "\n".join(summary_lines),
            title=f"[bold cyan]AStock Quant · {mode_label}[/bold cyan]",
            border_style="cyan",
        )
    )

    if report.drawdown_guard is not None and report.drawdown_guard.active_level != "NORMAL":
        dg = report.drawdown_guard
        border = "red" if dg.active_level == "HALTED" else "yellow"
        console.print(
            Panel(
                f"[bold]{dg.message}[/bold]\n"
                f"历史峰值：¥{_fmt_money(dg.peak_equity)} | 当前回撤：{_fmt_pct(dg.current_drawdown)} | "
                f"原档位：{dg.base_profile} -> 生效档位：{dg.effective_profile}",
                title=f"[bold {border}]账户回撤熔断保护 ({dg.active_level})[/bold {border}]",
                border_style=border,
            )
        )

    if report.pending_corporate_actions:
        ca_lines = [
            f"• {a.code} ({a.ex_date})：每股分红 ¥{a.cash_dividend_per_share:.4f}，"
            f"送转比例 {a.bonus_shares_ratio:.4f} -> 可执行 "
            f"[cyan]astock account apply-ca -a {report.account} -c {a.code} --date {a.ex_date}[/cyan]"
            for a in report.pending_corporate_actions
        ]
        console.print(
            Panel(
                "\n".join(ca_lines),
                title="[bold yellow]检测到持仓待同步除权除息事件[/bold yellow]",
                border_style="yellow",
            )
        )

    if report.portfolio_risk is not None:
        pr = report.portfolio_risk
        risk_lines = [
            f"[bold]持仓集中度[/bold]：持仓 {pr.position_count} 只  |  "
            f"HHI={pr.hhi:.3f}  |  Effective N={pr.effective_n:.2f}  |  "
            f"Top1={_fmt_pct(pr.top1_weight)} / Top3={_fmt_pct(pr.top3_weight)}",
            f"[bold]波动率与缩容[/bold]：预期年化波动={_fmt_pct(pr.expected_annual_vol)}  |  "
            f"目标波动={_fmt_pct(pr.target_annual_vol)}  |  "
            f"vol_scale_factor={pr.vol_scale_factor:.2f}",
            f"[bold]95% 1日 VaR / CVaR[/bold]：VaR={pr.var_95_1d_pct:.2%} (¥{_fmt_money(pr.var_95_1d_amount)})  |  "
            f"CVaR={pr.cvar_95_1d_pct:.2%} (¥{_fmt_money(pr.cvar_95_1d_amount)})",
            f"[bold]基准 -5% 压力测试[/bold]：预计组合盈亏 {pr.stress_bench_drop_5pct_pnl_pct:+.2%} "
            f"(¥{_fmt_money(pr.stress_bench_drop_5pct_amount, signed=True)})",
        ]
        if pr.style_exposure:
            st_str = "  |  ".join(f"{k}:{v:.1%}" for k, v in pr.style_exposure.items())
            risk_lines.append(f"[bold]风格暴露[/bold]：{st_str}")
        if pr.industry_exposure:
            ind_str = "  |  ".join(f"{k}:{v:.1%}" for k, v in pr.industry_exposure.items())
            risk_lines.append(f"[bold]行业暴露[/bold]：{ind_str}")
        if pr.warnings:
            risk_lines.append("[bold yellow]风险预警[/bold yellow]：" + "；".join(pr.warnings))
        console.print(
            Panel(
                "\n".join(risk_lines),
                title="[bold magenta]组合风险画像 & 压力测试[/bold magenta]",
                border_style="yellow" if pr.warnings else "magenta",
            )
        )

    if report.active_cooldowns:
        cd_table = Table(
            title="活跃硬止损冷却期",
            box=box.ROUNDED,
            header_style="bold red",
        )
        cd_table.add_column("代码", style="cyan", no_wrap=True)
        cd_table.add_column("触发日期", justify="center", no_wrap=True)
        cd_table.add_column("冷却截至", justify="center", no_wrap=True)
        cd_table.add_column("原因", overflow="fold")
        for cd in report.active_cooldowns:
            cd_table.add_row(
                cd.code,
                cd.trigger_date,
                cd.cooldown_until,
                cd.reason or "硬止损冷却期禁买",
            )
        console.print(cd_table)

    sig_map = {s.code: s for s in report.signals}

    table = Table(
        title="每日个股 / ETF 决策清单",
        box=box.ROUNDED,
        show_lines=True,
        header_style="bold cyan",
    )
    table.add_column("代码", style="cyan", no_wrap=True)
    table.add_column("名称", no_wrap=True)
    table.add_column("动作", justify="center", no_wrap=True)
    table.add_column("评分", justify="right", no_wrap=True)
    table.add_column("现价 / 涨跌", justify="right", no_wrap=True)
    table.add_column("持仓 -> 目标", justify="right", no_wrap=True)
    table.add_column("建议买卖", justify="right", no_wrap=True)
    table.add_column("预计费用", justify="right", no_wrap=True)
    table.add_column("止损 / 移动止盈", justify="right", no_wrap=True)
    table.add_column("明日临界价", justify="right", no_wrap=True)
    table.add_column("核心理由 / 风险提示", overflow="fold")

    if not report.orders:
        console.print("[yellow]当前自选池为空或尚无行情数据，请先运行 astock sync 同步日线。[/yellow]")
    else:
        for order in report.orders:
            sig = sig_map.get(order.code)
            chg_str = f" ({sig.change_pct:+.2%})" if sig is not None else ""
            price_cell = f"{_fmt_price(order.ref_price)}{chg_str}"
            if order.suggested_limit_price is not None and order.suggested_limit_price > 0:
                sp_part = f" · {order.spread_bps:.0f}bps" if order.spread_bps is not None else ""
                price_cell += f"\n限价 {_fmt_price(order.suggested_limit_price)}{sp_part}"

            pos_cell = f"{order.current_shares} -> {order.target_shares}"
            if order.delta_shares > 0:
                delta_cell = Text(f"+{order.delta_shares}", style="bold red")
            elif order.delta_shares < 0:
                delta_cell = Text(f"{order.delta_shares}", style="bold green")
            else:
                delta_cell = Text("0", style="dim")

            fee_cell = f"¥{order.est_fee:.2f}" if order.est_fee > 0 else "-"

            reason_parts = list(order.reasons[:2])
            if sig is not None and sig.etf_premium_rate is not None:
                reason_parts.append(f"ETF实时折溢价 {sig.etf_premium_rate:+.2%}")
            if order.warnings:
                reason_parts.append("⚠ " + "；".join(order.warnings[:2]))
            reason_cell = "\n".join(reason_parts) if reason_parts else "-"

            table.add_row(
                order.code,
                order.name,
                _action_text(order.action, order.executable),
                f"{order.score:.1f}",
                price_cell,
                pos_cell,
                delta_cell,
                fee_cell,
                _format_stops(order),
                _format_triggers(order),
                reason_cell,
            )
        console.print(table)

    if report.notes:
        note_text = "\n".join(f"• {n}" for n in report.notes)
        console.print(Panel(note_text, title="补充说明", border_style="dim"))

    if report.mode == "review" and report.daily_pnl is not None:
        dp = report.daily_pnl
        dp_color = "red" if dp.total_daily_pnl >= 0 else "green"
        ex_color = "red" if dp.excess_vs_benchmark >= 0 else "green"
        console.print(
            Panel(
                f"当日盈亏：[{dp_color}]{_fmt_money(dp.total_daily_pnl, signed=True)} "
                f"({_fmt_pct(dp.total_daily_return, signed=True)})[/{dp_color}]  |  "
                f"基准({dp.benchmark_code})：{_fmt_pct(dp.benchmark_return, signed=True)}  |  "
                f"基准超额：[{ex_color}]{_fmt_pct(dp.excess_vs_benchmark, signed=True)}[/{ex_color}]  |  "
                f"手续费：¥{dp.total_fees_today:.2f}  |  对账残差：¥{dp.residual_pnl:+.2f}",
                title="[bold red]当日盈亏拆解与基准超额[/bold red]",
                border_style="red" if dp.total_daily_pnl >= 0 else "green",
            )
        )
        if dp.positions:
            dp_tbl = Table(title="单标盈亏贡献明细", box=box.ROUNDED, header_style="bold green")
            dp_tbl.add_column("代码", style="cyan")
            dp_tbl.add_column("名称")
            dp_tbl.add_column("前->今股数", justify="right")
            dp_tbl.add_column("持有盈亏", justify="right")
            dp_tbl.add_column("盘中交易", justify="right")
            dp_tbl.add_column("手续费", justify="right")
            dp_tbl.add_column("净盈亏", justify="right")
            dp_tbl.add_column("贡献(bps)", justify="right")
            for pp in dp.positions[:15]:
                dp_tbl.add_row(
                    pp.code,
                    pp.name,
                    f"{pp.prev_shares} -> {pp.curr_shares}",
                    _fmt_money(pp.holding_pnl, signed=True),
                    _fmt_money(pp.intraday_trade_pnl, signed=True),
                    f"¥{pp.fees:.2f}",
                    _fmt_money(pp.net_pnl, signed=True),
                    f"{pp.contribution_bps:+.1f}",
                )
            console.print(dp_tbl)

    if report.mode == "review" and report.review_delta is not None:
        rd = report.review_delta
        if rd.new_top_candidates or rd.action_transitions or rd.trigger_reviews:
            rd_lines: list[str] = []
            for item in rd.new_top_candidates[:5]:
                rd_lines.append(
                    f"• [新进Top] {item.code} {item.name}：第{item.curr_rank}名（Δ名次 {item.delta_rank:+d}，分 {item.curr_score:.1f}）"
                )
            for item in rd.action_transitions[:5]:
                rd_lines.append(
                    f"• [动作切换] {item.code} {item.name}：{item.prev_action} -> {item.curr_action}（分 {item.curr_score:.1f}）"
                )
            for tr in rd.trigger_reviews[:8]:
                if tr.buy_triggered or tr.sell_triggered:
                    rd_lines.append(f"• [昨日观察位] {tr.code} {tr.name}：{tr.status_note}")
            if rd_lines:
                console.print(
                    Panel(
                        "\n".join(rd_lines),
                        title=f"[bold cyan]盘后 Delta 变化与观察位回顾 (vs {rd.prev_report_date or '上日'})[/bold cyan]",
                        border_style="cyan",
                    )
                )


def _render_backtest_metrics(
    results: list[tuple[str, BacktestResult]],
) -> None:
    table = Table(
        title="回测绩效总览",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    table.add_column("指标", style="bold")
    for label, _ in results:
        table.add_column(label, justify="right")

    rows: list[tuple[str, Any]] = [
        ("回测区间", lambda r: f"{r.start_date} ~ {r.end_date}"),
        ("打分引擎", lambda r: r.scoring_mode),
        ("风险档位", lambda r: r.profile_name),
        ("初始资金", lambda r: f"¥{_fmt_money(r.initial_capital)}"),
        ("期末资产", lambda r: f"¥{_fmt_money(r.metrics.final_equity)}"),
        ("总收益率", lambda r: _fmt_pct(r.metrics.total_return, signed=True)),
        ("年化收益率", lambda r: _fmt_pct(r.metrics.annual_return, signed=True)),
        ("年化波动率", lambda r: _fmt_pct(r.metrics.annual_volatility)),
        ("最大回撤", lambda r: _fmt_pct(r.metrics.max_drawdown)),
        ("最长回撤恢复期", lambda r: f"{r.metrics.max_drawdown_recovery_days} 交易日"),
        ("夏普比率", lambda r: f"{r.metrics.sharpe_ratio:.2f}"),
        ("索提诺比率 (Sortino)", lambda r: f"{r.metrics.sortino_ratio:.2f}"),
        ("卡玛比率 (Calmar)", lambda r: f"{r.metrics.calmar_ratio:.2f}"),
        ("信息比率 (IR)", lambda r: f"{r.metrics.information_ratio:.2f}"),
        ("Alpha / Beta", lambda r: f"{r.metrics.alpha:+.2%} / {r.metrics.beta:.2f}"),
        ("胜率", lambda r: _fmt_pct(r.metrics.win_rate)),
        ("盈亏比", lambda r: _fmt_ratio(r.metrics.profit_loss_ratio, r.metrics.win_rate)),
        ("盈利因子 (PF)", lambda r: _fmt_ratio(r.metrics.profit_factor, r.metrics.win_rate)),
        ("最大连续亏损", lambda r: f"{r.metrics.max_consecutive_losses} 笔"),
        ("平均持仓天数", lambda r: f"{r.metrics.avg_holding_days:.1f} 天"),
        ("年化换手率", lambda r: _fmt_pct(r.metrics.annual_turnover)),
        ("交易次数", lambda r: f"{r.metrics.trade_count} 笔"),
        ("总手续费", lambda r: f"¥{_fmt_money(r.metrics.total_fees)}"),
        ("手续费损耗占比", lambda r: _fmt_pct(r.metrics.fee_drag_pct)),
        ("沪深300基准收益", lambda r: _fmt_pct(r.metrics.benchmark_return, signed=True)),
        ("超额收益 (vs 沪深300)", lambda r: _fmt_pct(r.metrics.excess_return, signed=True)),
        ("自选等权死拿收益", lambda r: _fmt_pct(r.metrics.buy_and_hold_return, signed=True)),
        ("MA20 极简基线收益", lambda r: _fmt_pct(r.metrics.ma20_baseline_return, signed=True)),
    ]

    for name, getter in rows:
        table.add_row(name, *[str(getter(res)) for _, res in results])

    console.print(table)


def _render_regime_breakdown(label: str, res: BacktestResult) -> None:
    if not res.regime_breakdown:
        return
    t = Table(
        title=f"分市场状态绩效拆解 [{label}]",
        box=box.ROUNDED,
        header_style="bold blue",
    )
    t.add_column("市场状态", style="bold")
    t.add_column("交易日数", justify="right")
    t.add_column("区间累计收益", justify="right")
    t.add_column("年化收益", justify="right")
    t.add_column("状态内最大回撤", justify="right")
    t.add_column("平均仓位", justify="right")
    for reg_key in ("BULL", "NEUTRAL", "BEAR", "CRASH"):
        perf = res.regime_breakdown.get(reg_key)
        if perf is None or perf.days == 0:
            continue
        t.add_row(
            reg_key,
            str(perf.days),
            _fmt_pct(perf.total_return, signed=True),
            _fmt_pct(perf.annual_return, signed=True),
            _fmt_pct(perf.max_drawdown),
            _fmt_pct(perf.avg_position_ratio),
        )
    console.print(t)


def _render_stress_scenarios(label: str, scenarios: list[Any]) -> None:
    if not scenarios:
        return
    t = Table(
        title=f"A股典型极端压力情景压测 [{label}]",
        box=box.ROUNDED,
        header_style="bold red",
    )
    t.add_column("压力情景", style="bold")
    t.add_column("区间", no_wrap=True)
    t.add_column("交易日", justify="right")
    t.add_column("策略收益", justify="right")
    t.add_column("基准收益", justify="right")
    t.add_column("超额收益", justify="right")
    t.add_column("区间最大回撤", justify="right")
    t.add_column("夏普", justify="right")
    t.add_column("平均仓位", justify="right")
    for sc in scenarios:
        t.add_row(
            sc.name,
            f"{sc.start_date}~{sc.end_date}",
            str(sc.trading_days),
            _fmt_pct(sc.total_return, signed=True),
            _fmt_pct(sc.benchmark_return, signed=True),
            _fmt_pct(sc.excess_return, signed=True),
            _fmt_pct(sc.max_drawdown),
            f"{sc.sharpe_ratio:.2f}",
            _fmt_pct(sc.avg_position_ratio),
        )
    console.print(t)


def _render_factor_lab_result(res: FactorLabResult) -> None:
    console.print(
        Panel(
            f"[bold]打分引擎[/bold]：{res.scoring_mode}  |  "
            f"[bold]区间[/bold]：{res.start_date} ~ {res.end_date}  |  "
            f"[bold]标的数[/bold]：{res.symbol_count}  |  [bold]样本交易日[/bold]：{res.sample_days}",
            title="[bold cyan]Factor Lab 因子有效性检验[/bold cyan]",
            border_style="cyan",
        )
    )
    ic_table = Table(title="因子 RankIC / Newey-West HAC 显著性汇总", box=box.ROUNDED, header_style="bold cyan")
    ic_table.add_column("因子", style="bold")
    ic_table.add_column("前瞻期", justify="right")
    ic_table.add_column("RankIC均值", justify="right")
    ic_table.add_column("ICIR_NW", justify="right")
    ic_table.add_column("t_stat_NW", justify="right")
    ic_table.add_column("中性化纯净IC", justify="right")
    ic_table.add_column("纯净t_NW", justify="right")
    ic_table.add_column("IC胜率", justify="right")
    ic_table.add_column("有效截面日", justify="right")
    for row in res.factor_metrics:
        neut_ic_str = f"{row.neutralized_mean_rank_ic:+.4f}" if row.neutralized_mean_rank_ic is not None else "-"
        neut_t_str = f"{row.neutralized_t_stat_nw:+.2f}" if row.neutralized_t_stat_nw is not None else "-"
        ic_table.add_row(
            row.factor,
            f"{row.horizon}D",
            f"{row.mean_rank_ic:+.4f}",
            f"{row.icir_nw:+.3f}",
            f"{row.t_stat_nw:+.2f}",
            neut_ic_str,
            neut_t_str,
            f"{row.ic_positive_rate:.1%}",
            str(row.valid_cross_section_days or row.sample_days),
        )
    console.print(ic_table)

    if res.factor_correlation:
        cols = list(res.factor_correlation.keys())
        corr_t = Table(title="4大因子 Spearman 相关性矩阵", box=box.ROUNDED, header_style="bold magenta")
        corr_t.add_column("因子", style="bold")
        for c in cols:
            corr_t.add_column(c, justify="right")
        for r in cols:
            corr_t.add_row(r, *[f"{res.factor_correlation[r].get(c, 0.0):+.3f}" for c in cols])
        console.print(corr_t)

    if res.quantile_returns:
        q_t = Table(title="总分分层前瞻收益（收盘毛收益 vs 次日开盘可交易扣费净收益）", box=box.ROUNDED, header_style="bold green")
        q_t.add_column("前瞻期", justify="right")
        q_t.add_column("毛Q1", justify="right")
        q_t.add_column("毛Q3", justify="right")
        q_t.add_column("毛多空", justify="right")
        q_t.add_column("净Q1", justify="right")
        q_t.add_column("净Q3", justify="right")
        q_t.add_column("净多空(Q3-Q1)", justify="right")
        q_t.add_column("Top10%净收益", justify="right")
        q_t.add_column("Top-K净收益", justify="right")
        q_t.add_column("可交易率", justify="right")
        for h, qmap in sorted(res.quantile_returns.items()):
            tq = res.tradable_quantile_returns.get(h, {})
            q_t.add_row(
                f"{h}D",
                _fmt_pct(qmap.get("Q1_low", 0.0), signed=True),
                _fmt_pct(qmap.get("Q3_high", 0.0), signed=True),
                _fmt_pct(qmap.get("spread_high_minus_low", 0.0), signed=True),
                _fmt_pct(tq.get("Q1_low_net", 0.0), signed=True),
                _fmt_pct(tq.get("Q3_high_net", 0.0), signed=True),
                _fmt_pct(tq.get("spread_net", 0.0), signed=True),
                _fmt_pct(tq.get("top_10pct_net", 0.0), signed=True),
                _fmt_pct(tq.get("top_k_net", 0.0), signed=True),
                f"{tq.get('tradable_ratio', 0.0):.1%}",
            )
        console.print(q_t)

    if res.ic_decay:
        lags = sorted({lag for m in res.ic_decay.values() for lag in m.keys()})
        decay_t = Table(title="IC Decay 衰减曲线与因子换手估算", box=box.ROUNDED, header_style="bold blue")
        decay_t.add_column("因子", style="bold")
        for lg in lags:
            decay_t.add_column(f"{lg}D", justify="right")
        decay_t.add_column("排名1D自相关", justify="right")
        decay_t.add_column("Top-K日换手", justify="right")
        decay_t.add_column("年化换手", justify="right")
        for factor, dmap in res.ic_decay.items():
            to = res.factor_turnover.get(factor, {})
            decay_t.add_row(
                factor,
                *[f"{dmap.get(lg, 0.0):+.4f}" for lg in lags],
                f"{to.get('rank_autocorr_1d', 0.0):.3f}",
                f"{to.get('top_k_daily_turnover', 0.0):.1%}",
                f"{to.get('est_annual_turnover', 0.0):.1f}x",
            )
        console.print(decay_t)

    if res.barra_exposures:
        bt = Table(title="组合 Top-K Barra CNE5 风格暴露 (截面 Z-Score)", box=box.ROUNDED, header_style="bold yellow")
        bt.add_column("风格因子", style="bold")
        bt.add_column("暴露 (Z-Score)", justify="right")
        for b_k, b_v in res.barra_exposures.items():
            bt.add_row(b_k, f"{b_v:+.3f}")
        console.print(bt)

    if res.zoo_metrics:
        zt = Table(title=f"经典因子储备库体检 ({len(res.zoo_metrics)} 个因子 | 10D 中性化 RankIC & BH FDR)", box=box.ROUNDED, header_style="bold cyan")
        zt.add_column("因子名称", style="bold")
        zt.add_column("来源", justify="center")
        zt.add_column("家族")
        zt.add_column("状态", justify="center")
        zt.add_column("中性化IC", justify="right")
        zt.add_column("纯净t_NW", justify="right")
        zt.add_column("FDR q值", justify="right")
        zt.add_column("TopK超额年化", justify="right")
        zt.add_column("周留存", justify="right")
        for r in res.zoo_metrics:
            zt.add_row(
                r.factor,
                r.source,
                r.family,
                r.status,
                f"{r.neutralized_mean_rank_ic:+.4f}",
                f"{r.neutralized_t_stat_nw:+.2f}",
                f"{r.fdr_q_value:.4f}",
                f"{r.top_k_excess_ann:+.1%}",
                f"{r.weekly_retention:.2f}",
            )
        console.print(zt)

    if res.long_only_head:
        head_labels = {"top_1pct": "Top 1%", "top_2pct": "Top 2%", "top_k": "Top-K"}
        h_t = Table(
            title="纯多头头部组超额（vs 等权可交易池 · 次日开盘扣费净超额）",
            box=box.ROUNDED,
            header_style="bold green",
        )
        h_t.add_column("前瞻期", justify="right")
        h_t.add_column("头部切片", style="bold")
        h_t.add_column("日均标的数", justify="right")
        h_t.add_column("等权池毛收益", justify="right")
        h_t.add_column("头部扣费净收益", justify="right")
        h_t.add_column("扣费净超额", justify="right")
        h_t.add_column("年化净超额", justify="right")
        h_t.add_column("t_stat_NW", justify="right")
        h_t.add_column("超额胜率", justify="right")
        h_t.add_column("样本日", justify="right")
        for b in res.long_only_head:
            h_t.add_row(
                f"{b.horizon}D",
                head_labels.get(b.bucket, b.bucket),
                f"{b.avg_count:.1f}",
                _fmt_pct(b.pool_ew_gross, signed=True),
                _fmt_pct(b.head_net, signed=True),
                _fmt_pct(b.excess_net, signed=True),
                _fmt_pct(b.excess_ann, signed=True),
                f"{b.t_stat_nw:+.2f}",
                f"{b.excess_win_rate:.1%}",
                str(b.sample_days),
            )
        console.print(h_t)

    if res.l0_gate is not None:
        g = res.l0_gate
        g_style = "bold green" if g.tier in ("EXCELLENT", "PASS") else ("bold yellow" if g.tier == "INSUFFICIENT_DATA" else "bold red")
        border = "green" if g.passed else ("yellow" if g.tier == "INSUFFICIENT_DATA" else "red")
        g_lines = [f"[{g_style}]{g.summary}[/{g_style}]"]
        for ck in g.checks:
            flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
            g_lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
        console.print(
            Panel(
                "\n".join(g_lines),
                title=f"[{g_style}]L0 数据与纯多头头部 Alpha 门禁 ({g.tier})[/{g_style}]",
                border_style=border,
            )
        )

    if res.verdict:
        console.print(
            Panel(
                res.verdict + ("\n" + "\n".join(f"• {n}" for n in res.notes) if res.notes else ""),
                title="[bold yellow]统计体检结论[/bold yellow]",
                border_style="yellow",
            )
        )


def _render_is_oos(res: BacktestResult) -> None:
    if res.in_sample_metrics is None or res.out_of_sample_metrics is None:
        return
    is_m: BacktestMetrics = res.in_sample_metrics
    oos_m: BacktestMetrics = res.out_of_sample_metrics
    t = Table(
        title=f"样本内 (IS) vs 样本外 (OOS) 稳健性对比 [{res.fill_mode}]",
        box=box.ROUNDED,
        header_style="bold magenta",
    )
    t.add_column("指标", style="bold")
    t.add_column("样本内 (In-Sample)", justify="right")
    t.add_column("样本外 (Out-of-Sample)", justify="right")
    pairs = [
        ("总收益率", _fmt_pct(is_m.total_return, signed=True), _fmt_pct(oos_m.total_return, signed=True)),
        ("年化收益率", _fmt_pct(is_m.annual_return, signed=True), _fmt_pct(oos_m.annual_return, signed=True)),
        ("最大回撤", _fmt_pct(is_m.max_drawdown), _fmt_pct(oos_m.max_drawdown)),
        ("夏普比率", f"{is_m.sharpe_ratio:.2f}", f"{oos_m.sharpe_ratio:.2f}"),
        ("胜率", _fmt_pct(is_m.win_rate), _fmt_pct(oos_m.win_rate)),
        ("交易次数", f"{is_m.trade_count} 笔", f"{oos_m.trade_count} 笔"),
    ]
    for label, v1, v2 in pairs:
        t.add_row(label, v1, v2)
    console.print(t)


def _render_risk_attribution(res: BacktestResult, label: str = "") -> None:
    attr = res.risk_attribution
    if attr is None or not attr.rules:
        return
    suffix = f" [{label}]" if label else ""
    t = Table(
        title=f"风控规则归因分析 (前瞻 {attr.horizon_days} 交易日){suffix}",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    t.add_column("风控规则", style="bold", no_wrap=True)
    t.add_column("触发次数", justify="right", no_wrap=True)
    t.add_column("涉及金额", justify="right", no_wrap=True)
    t.add_column("可评估数", justify="right", no_wrap=True)
    t.add_column("挽回损失", justify="right", no_wrap=True)
    t.add_column("踏空收益", justify="right", no_wrap=True)
    t.add_column("净贡献", justify="right", no_wrap=True)
    t.add_column("规则胜率", justify="right", no_wrap=True)

    for r in attr.rules:
        net_style = "green" if r.net_value_added >= 0 else "red"
        t.add_row(
            r.rule_name,
            str(r.trigger_count),
            f"¥{_fmt_money(r.total_notional)}",
            str(r.evaluated_count),
            f"¥{_fmt_money(r.avoided_loss_amount)}",
            f"¥{_fmt_money(r.missed_gain_amount)}",
            f"[{net_style}]¥{_fmt_money(r.net_value_added, signed=True)}[/{net_style}]",
            _fmt_pct(r.win_rate),
        )

    total_style = "bold green" if attr.net_value_added >= 0 else "bold red"
    t.add_section()
    t.add_row(
        "合计",
        str(attr.total_events),
        "-",
        "-",
        f"¥{_fmt_money(attr.total_avoided_loss)}",
        f"¥{_fmt_money(attr.total_missed_gain)}",
        f"[{total_style}]¥{_fmt_money(attr.net_value_added, signed=True)}[/{total_style}]",
        "-",
    )
    console.print(t)


def _render_sensitivity_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        console.print("[yellow]参数敏感性检查未返回结果。[/yellow]")
        return
    col_labels = {
        "name": "测试组",
        "label": "测试组",
        "param": "参数",
        "value": "取值",
        "buy_offset": "买入阈值偏移",
        "buy_threshold_shift": "买入阈值偏移",
        "stop_pct": "硬止损比例",
        "hard_stop_pct": "硬止损比例",
        "total_return": "总收益",
        "annual_return": "年化收益",
        "max_drawdown": "最大回撤",
        "sharpe_ratio": "夏普比率",
        "win_rate": "胜率",
        "trade_count": "交易次数",
    }
    pct_keys = {"total_return", "annual_return", "max_drawdown", "win_rate", "stop_pct", "hard_stop_pct", "fee_drag_pct"}
    keys = list(rows[0].keys())
    t = Table(title="参数敏感性与稳定性检查", box=box.ROUNDED, header_style="bold cyan")
    for k in keys:
        t.add_column(col_labels.get(k, k), justify="right" if k not in ("name", "label", "param") else "left")

    for row in rows:
        vals: list[str] = []
        for k in keys:
            v = row.get(k)
            if isinstance(v, float):
                if k in pct_keys:
                    vals.append(f"{v:+.2%}" if k in ("total_return", "annual_return") else f"{v:.2%}")
                elif k in ("buy_offset", "buy_threshold_shift"):
                    vals.append(f"{v:+.1f}")
                else:
                    vals.append(f"{v:.2f}")
            else:
                vals.append("-" if v is None else str(v))
        t.add_row(*vals)
    console.print(t)


# ============================================================
# Top-level commands
# ============================================================


@app.command("init")
def cmd_init(
    no_seed: bool = typer.Option(False, "--no-seed", help="不写入默认自选池，仅初始化数据库与双账本"),
) -> None:
    """初始化本地 SQLite 数据库、双账本（模拟盘 20万 / 实盘 10万）、默认自选池及初始生产发布 v1。"""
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

    acct_table = Table(title="双账本初始状态", box=box.ROUNDED, header_style="bold cyan")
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
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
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
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位 (aggressive / balanced / defensive)"),
    notify: bool = typer.Option(False, "--notify", help="同时推送决策简报到已配置的 Webhook"),
    save_md: Optional[Path] = typer.Option(None, "--save-md", help="将决策简报保存为 Markdown 文件"),
    dual: bool = typer.Option(False, "--dual", help="单次拉取实时行情并同时生成 paper 与 live 双账本决策"),
) -> None:
    """14:30 尾盘实时确认：拼接盘中实时行情生成带 L1 限价建议的可执行买卖清单。"""
    if not dual:
        _run_decision_cmd(mode="preclose", account=account, profile=profile, notify=notify, save_md=save_md)
        return

    service = _get_service()
    try:
        with console.status("[bold cyan]正在单次拉取盘口快照并生成双账本尾盘决策...[/bold cyan]"):
            reports = service.generate_dual_decisions(
                accounts=["paper", "live"],
                mode="preclose",
                profile_name=profile,
                notify=False,
            )
    except Exception as exc:
        console.print(f"[bold red]生成双账本决策失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    for acct_name, rep in reports.items():
        console.rule(f"[bold cyan]账本：{acct_name}[/bold cyan]")
        _render_decision_report(rep)

    md = format_dual_decision_markdown(reports, slot="preclose")
    if notify:
        from astock_quant.notify.webhook import send_webhook

        rep_date = next(iter(reports.values())).as_of_date if reports else date.today().isoformat()
        ok, msg = send_webhook(service.config.notify, f"AStock Quant 尾盘确认 (paper+live | {rep_date})", md)
        console.print(f"[{'green' if ok else 'yellow'}]Webhook 推送：{'成功' if ok else '未完成'} ({msg})[/{'green' if ok else 'yellow'}]")
    if save_md is not None:
        save_md.parent.mkdir(parents=True, exist_ok=True)
        save_md.write_text(md, encoding="utf-8")
        console.print(f"[green]已导出双账本 Markdown 简报至：{save_md}[/green]")


@app.command("daily")
def cmd_daily(
    slot: str = typer.Option(..., "--slot", help="每日工作流时段：preclose (14:30) 或 review (15:35)"),
    account: str = typer.Option("paper,live", "--account", "-a", help="目标账本（逗号分隔，默认 paper,live）"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    run_date: Optional[str] = typer.Option(None, "--date", help="指定运行日期 YYYY-MM-DD（默认今日）"),
    no_notify: bool = typer.Option(False, "--no-notify", help="仅生成并持久化报告，不触发 Webhook 推送"),
    force: bool = typer.Option(False, "--force", help="强制执行（跳过非交易日门禁与同日防重锁）"),
) -> None:
    """每日自动化工作流入口（交易日门禁 + 日线/分红同步 + 双账本生成 + 推送）。"""
    service = _get_service()
    accounts = [a.strip() for a in account.split(",") if a.strip()] or ["paper", "live"]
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


@app.command("backtest")
def cmd_backtest(
    start: Optional[str] = typer.Option(None, "--start", help="回测起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="回测结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    fill: str = typer.Option("close", "--fill", help="撮合模式：close 或 next_open"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    account_fees: str = typer.Option("paper", "--account-fees", help="费率模板所属账本 (paper / live)"),
    scoring_mode: str = typer.Option(
        "alpha_static",
        "--scoring-mode",
        help="Alpha 引擎：alpha_static_pit / alpha_static / alpha_ml / compare",
    ),
    compare_fills: bool = typer.Option(False, "--compare-fills", help="并排对比 close 与 next_open（含盘中止损路径近似）执行差距"),
    intraday_stop: Optional[bool] = typer.Option(
        None,
        "--intraday-stop/--no-intraday-stop",
        help="是否在日频回测中开启盘中止损路径近似（默认读取配置）",
    ),
    sensitivity: bool = typer.Option(False, "--sensitivity", help="附加运行参数敏感性与稳定性检查"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="按历史 universe_snapshots 快照执行 PIT 无幸存者偏差回测（库内存在快照时生效）"),
    save_exp: bool = typer.Option(False, "--save-exp", help="将主回测结果写入 research_experiments 并计算 DSR"),
    exp_tag: str = typer.Option("", "--exp-tag", help="实验标签（如 baseline / iter1）"),
    split_type: str = typer.Option("full", "--split-type", help="区间类型：in_sample / out_of_sample / full"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行研究回测"),
) -> None:
    """运行多标的组合历史回测，支持PIT静态/基础静态/ML超额收益对比、撮合对比、盘中止损路径近似、PIT 快照及实验追踪。"""
    if fill not in ("close", "next_open"):
        console.print("[bold red]--fill 仅支持 close 或 next_open[/bold red]")
        raise typer.Exit(code=1)

    service = _get_service(use_draft=draft)
    valid_modes = [*service.list_alpha_models()[0], "compare"]
    if scoring_mode not in valid_modes:
        console.print(f"[bold red]--scoring-mode 仅支持 {' / '.join(valid_modes)}[/bold red]")
        raise typer.Exit(code=1)
    primary_res: BacktestResult | None = None
    try:
        if scoring_mode == "compare":
            with console.status("[bold cyan]正在运行 alpha_static_pit vs alpha_static 对比回测...[/bold cyan]"):
                res_pit, res_static = service.compare_scoring_modes(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode=fill,
                    profile_name=profile,
                    account_for_fees=account_fees,
                    enable_intraday_stop=intraday_stop,
                    use_pit_snapshots=pit,
                )
            _render_backtest_metrics(
                [("PIT基本面静态 (alpha_static_pit)", res_pit), ("先验静态 (alpha_static)", res_static)]
            )
            _render_regime_breakdown("alpha_static_pit", res_pit)
            _render_stress_scenarios("alpha_static_pit", res_pit.stress_scenarios)
            _render_regime_breakdown("alpha_static", res_static)
            _render_stress_scenarios("alpha_static", res_static.stress_scenarios)
            _render_risk_attribution(res_pit, "alpha_static_pit")
            _render_risk_attribution(res_static, "alpha_static")
            _render_is_oos(res_pit)
            primary_res = res_pit
            base_capital = res_pit.initial_capital
            sens_scoring = "alpha_static_pit"
        elif compare_fills:
            with console.status("[bold cyan]正在运行 close & next_open 4 变体执行差距对照...[/bold cyan]"):
                gap: ExecutionGapComparison = service.compare_execution_modes(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=scoring_mode,
                    use_pit_snapshots=pit,
                )
                res_close = gap.close_result or service.run_backtest(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode="close",
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=scoring_mode,
                    enable_intraday_stop=False,
                    use_pit_snapshots=pit,
                )
                res_open = gap.next_open_result or service.run_backtest(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode="next_open",
                    profile_name=profile,
                    account_for_fees=account_for_fees,
                    scoring_mode=scoring_mode,
                    enable_intraday_stop=False,
                    use_pit_snapshots=pit,
                )
            _render_backtest_metrics(
                [("收盘成交 (close)", res_close), ("次日开盘 (next_open)", res_open)]
            )
            gap_tbl = Table(title="执行差距与盘中止损路径对照", box=box.ROUNDED, header_style="bold yellow")
            gap_tbl.add_column("执行假设", style="bold")
            gap_tbl.add_column("总收益", justify="right")
            gap_tbl.add_column("年化收益", justify="right")
            gap_tbl.add_column("夏普", justify="right")
            gap_tbl.add_column("最大回撤", justify="right")
            gap_tbl.add_column("基准超额", justify="right")
            gap_tbl.add_column("交易笔数", justify="right")
            gap_tbl.add_column("总费用", justify="right")
            for row in gap.rows:
                gap_tbl.add_row(
                    row.variant,
                    _fmt_pct(row.total_return, signed=True),
                    _fmt_pct(row.annual_return, signed=True),
                    f"{row.sharpe_ratio:.2f}",
                    _fmt_pct(row.max_drawdown),
                    _fmt_pct(row.excess_return, signed=True),
                    str(row.trade_count),
                    f"¥{_fmt_money(row.total_fees)}",
                )
            console.print(gap_tbl)
            console.print(Panel(gap.summary, title="[bold yellow]执行稳健性结论[/bold yellow]", border_style="yellow"))
            _render_regime_breakdown("close", res_close)
            _render_stress_scenarios("close", res_close.stress_scenarios)
            _render_risk_attribution(res_close, "close")
            _render_risk_attribution(res_open, "next_open")
            _render_is_oos(res_close)
            _render_is_oos(res_open)
            primary_res = res_close
            base_capital = res_close.initial_capital
            sens_scoring = scoring_mode
        else:
            with console.status(f"[bold cyan]正在运行历史回测 ({fill} | {scoring_mode})...[/bold cyan]"):
                res = service.run_backtest(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode=fill,
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=scoring_mode,
                    enable_intraday_stop=intraday_stop,
                    use_pit_snapshots=pit,
                )
            label = f"{'收盘成交' if fill == 'close' else '次日开盘'} ({scoring_mode})"
            _render_backtest_metrics([(label, res)])
            _render_regime_breakdown(label, res)
            _render_stress_scenarios(label, res.stress_scenarios)
            _render_risk_attribution(res, label)
            _render_is_oos(res)
            primary_res = res
            base_capital = res.initial_capital
            sens_scoring = scoring_mode

        if save_exp and primary_res is not None:
            saved = service.save_experiment(primary_res, tag=exp_tag, split_type=split_type)
            console.print(
                f"[bold green]已保存实验 #{saved.id}[/bold green] "
                f"(tag={saved.tag or '-'}, split={saved.split_type}, trials={saved.trial_count}, DSR={saved.dsr})"
            )

        if sensitivity:
            with console.status("[bold cyan]正在运行参数敏感性检查...[/bold cyan]"):
                sens_rows = service.run_sensitivity_check(
                    start_date=start,
                    end_date=end,
                    initial_capital=base_capital,
                    fill_mode=fill,
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=sens_scoring,
                )
            _render_sensitivity_table(sens_rows)
    except Exception as exc:
        console.print(f"[bold red]回测运行失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc


@app.command("backtest-layered")
def cmd_backtest_layered(
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    fill: str = typer.Option("close", "--fill", help="成交模式：close 或 next_open"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring: Optional[str] = typer.Option(None, "--scoring", "--scoring-mode", help="打分模型：alpha_static_pit / alpha_static / alpha_ml"),
    account_fees: str = typer.Option("paper", "--fee-account", help="沿用哪个账本的费率配置"),
    intraday_stop: Optional[bool] = typer.Option(None, "--intraday-stop/--no-intraday-stop", help="是否在 L3 层开启盘中止损路径近似"),
    use_pit: bool = typer.Option(True, "--pit/--no-pit", help="是否启用历史 PIT 成分快照"),
    strict_l1_l2: bool = typer.Option(False, "--strict-l1-l2", help="L1-L2 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行三层归因回测"),
) -> None:
    """运行信号 → 风控 → 执行净值三层分层归因回测与 L1-L2 门禁审计。"""
    service = _get_service(use_draft=draft)
    try:
        with console.status("[bold cyan]正在运行三层分层归因回测 (L1→L2→L3) 与 L1-L2 门禁审计...[/bold cyan]"):
            res = service.run_layered_attribution_backtest(
                start_date=start,
                end_date=end,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                account_for_fees=account_fees,
                scoring_mode=scoring,
                enable_intraday_stop=intraday_stop,
                use_pit_snapshots=use_pit,
            )
    except Exception as exc:
        console.print(f"[bold red]三层归因回测失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    tbl = Table(title=f"三层分层归因回测 ({res.start_date} ~ {res.end_date} | {res.scoring_mode} | {res.fill_mode})", show_lines=True)
    tbl.add_column("层级", style="bold cyan")
    tbl.add_column("说明", style="white")
    tbl.add_column("年化收益", justify="right")
    tbl.add_column("Sharpe", justify="right")
    tbl.add_column("Calmar", justify="right")
    tbl.add_column("最大回撤", justify="right")
    tbl.add_column("换手率", justify="right")
    tbl.add_column("交易笔数", justify="right")
    tbl.add_column("总费用", justify="right")
    for layer in res.layers:
        tbl.add_row(
            layer.layer_id,
            layer.label,
            f"{layer.annual_return * 100:+.2f}%",
            f"{layer.sharpe_ratio:.2f}",
            f"{layer.calmar_ratio:.2f}",
            f"{layer.max_drawdown * 100:.2f}%",
            f"{layer.annual_turnover:.2f}x",
            str(layer.trade_count),
            f"¥{layer.total_fees:,.0f}",
        )
    console.print(tbl)

    if res.risk_attribution is not None and res.risk_attribution.rules:
        attr = res.risk_attribution
        rt = Table(
            title=f"L3 风控规则归因审计 (前瞻 {attr.horizon_days} 交易日)",
            box=box.ROUNDED,
            header_style="bold cyan",
        )
        rt.add_column("风控规则", style="bold", no_wrap=True)
        rt.add_column("触发次数", justify="right", no_wrap=True)
        rt.add_column("涉及金额", justify="right", no_wrap=True)
        rt.add_column("可评估数", justify="right", no_wrap=True)
        rt.add_column("挽回损失", justify="right", no_wrap=True)
        rt.add_column("踏空收益", justify="right", no_wrap=True)
        rt.add_column("净贡献", justify="right", no_wrap=True)
        rt.add_column("规则胜率", justify="right", no_wrap=True)
        for r in attr.rules:
            net_style = "green" if r.net_value_added >= 0 else "red"
            rt.add_row(
                r.rule_name,
                str(r.trigger_count),
                f"¥{_fmt_money(r.total_notional)}",
                str(r.evaluated_count),
                f"¥{_fmt_money(r.avoided_loss_amount)}",
                f"¥{_fmt_money(r.missed_gain_amount)}",
                f"[{net_style}]¥{_fmt_money(r.net_value_added, signed=True)}[/{net_style}]",
                _fmt_pct(r.win_rate),
            )
        total_style = "bold green" if attr.net_value_added >= 0 else "bold red"
        rt.add_section()
        rt.add_row(
            "合计",
            str(attr.total_events),
            "-",
            "-",
            f"¥{_fmt_money(attr.total_avoided_loss)}",
            f"¥{_fmt_money(attr.total_missed_gain)}",
            f"[{total_style}]¥{_fmt_money(attr.net_value_added, signed=True)}[/{total_style}]",
            "-",
        )
        console.print(rt)

    if res.l1_l2_gate is not None:
        g = res.l1_l2_gate
        g_style = "bold green" if g.tier in ("EXCELLENT", "PASS") else ("bold yellow" if g.tier == "INSUFFICIENT_DATA" else "bold red")
        border = "green" if g.passed else ("yellow" if g.tier == "INSUFFICIENT_DATA" else "red")
        g_lines = [f"[{g_style}]{g.summary}[/{g_style}]"]
        for ck in g.checks:
            flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
            g_lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
        console.print(
            Panel(
                "\n".join(g_lines),
                title=f"[{g_style}]L1-L2 三层归因与风控净增值门禁 ({g.tier})[/{g_style}]",
                border_style=border,
            )
        )

    console.print(
        Panel(
            f"[bold]风控层贡献 (L2 - L1)[/bold]：总收益 {res.risk_overlay_return_delta * 100:+.2f}%  |  "
            f"MaxDD 变化 {res.risk_overlay_mdd_delta * 100:+.2f}%\n"
            f"[bold]执行摩擦拖累 (L3 - L2)[/bold]：总收益 {res.execution_drag_return * 100:+.2f}%"
            + (f"\n{res.summary}" if res.summary else ""),
            title="[bold green]归因拆解摘要[/bold green]",
            border_style="green",
        )
    )
    if strict_l1_l2 and (res.l1_l2_gate is None or not res.l1_l2_gate.passed):
        console.print("[bold red]L1-L2 严格门禁失败：三层归因或风控规则净增值未达标。[/bold red]")
        raise typer.Exit(code=1)


@app.command("backtest-l3")
def cmd_backtest_l3(
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    fill: str = typer.Option("next_open", "--fill", help="主压力测试撮合模式：next_open 或 close"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring: Optional[str] = typer.Option(None, "--scoring", "--scoring-mode", help="打分模型：alpha_static_pit / alpha_static / alpha_ml"),
    account_fees: str = typer.Option("paper", "--fee-account", help="沿用哪个账本的费率配置"),
    use_pit: bool = typer.Option(True, "--pit/--no-pit", help="是否启用历史 PIT 成分快照"),
    strict_l3: bool = typer.Option(False, "--strict-l3", help="L3 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行 L3 鲁棒性审计"),
) -> None:
    """运行 L3 撮合鲁棒性、滑点压力曲线、参数高原与极端压力切片门禁审计。"""
    if fill not in ("close", "next_open"):
        console.print("[bold red]--fill 仅支持 close 或 next_open[/bold red]")
        raise typer.Exit(code=1)

    service = _get_service(use_draft=draft)
    try:
        with console.status(f"[bold cyan]正在运行 L3 鲁棒性审计 (4变体撮合 + 滑点压力曲线 + 3x2参数高原 | {fill})...[/bold cyan]"):
            res = service.run_l3_robustness_audit(
                start_date=start,
                end_date=end,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                account_for_fees=account_fees,
                scoring_mode=scoring,
                use_pit_snapshots=use_pit,
            )
    except Exception as exc:
        console.print(f"[bold red]L3 鲁棒性审计失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    # 1. 4-variant Execution Gap Table
    gap = res.execution_gap
    gap_tbl = Table(
        title=f"1. 撮合一致性与盘中止损路径对照 ({res.start_date} ~ {res.end_date} | {res.scoring_mode})",
        box=box.ROUNDED,
        header_style="bold yellow",
    )
    gap_tbl.add_column("执行假设", style="bold")
    gap_tbl.add_column("总收益", justify="right")
    gap_tbl.add_column("年化收益", justify="right")
    gap_tbl.add_column("夏普", justify="right")
    gap_tbl.add_column("最大回撤", justify="right")
    gap_tbl.add_column("基准超额", justify="right")
    gap_tbl.add_column("交易笔数", justify="right")
    gap_tbl.add_column("总费用", justify="right")
    for row in gap.rows:
        gap_tbl.add_row(
            row.variant,
            _fmt_pct(row.total_return, signed=True),
            _fmt_pct(row.annual_return, signed=True),
            f"{row.sharpe_ratio:.2f}",
            _fmt_pct(row.max_drawdown),
            _fmt_pct(row.excess_return, signed=True),
            str(row.trade_count),
            f"¥{_fmt_money(row.total_fees)}",
        )
    console.print(gap_tbl)

    # 2. Slippage Stress Curve Table
    be = res.breakeven_slippage_mult
    be_txt = (
        f">={be:.2f}x"
        if (be is not None and res.slippage_curve and all(p.excess_return > 0.0 for p in res.slippage_curve))
        else (f"{be:.2f}x" if be is not None else "-")
    )
    slip_tbl = Table(
        title=f"2. 滑点压力曲线 ({res.fill_mode} | 盈亏平衡倍数: {be_txt})",
        box=box.ROUNDED,
        header_style="bold cyan",
    )
    slip_tbl.add_column("滑点倍数", style="bold", justify="right")
    slip_tbl.add_column("总收益", justify="right")
    slip_tbl.add_column("年化收益", justify="right")
    slip_tbl.add_column("夏普", justify="right")
    slip_tbl.add_column("卡玛", justify="right")
    slip_tbl.add_column("最大回撤", justify="right")
    slip_tbl.add_column("基准超额", justify="right")
    slip_tbl.add_column("年化换手", justify="right")
    slip_tbl.add_column("总费用", justify="right")
    for pt in res.slippage_curve:
        slip_tbl.add_row(
            f"{pt.multiplier:.1f}x",
            _fmt_pct(pt.total_return, signed=True),
            _fmt_pct(pt.annual_return, signed=True),
            f"{pt.sharpe_ratio:.2f}",
            f"{pt.calmar_ratio:.2f}",
            _fmt_pct(pt.max_drawdown),
            _fmt_pct(pt.excess_return, signed=True),
            f"{pt.annual_turnover:.2f}x",
            f"¥{_fmt_money(pt.total_fees)}",
        )
    console.print(slip_tbl)

    # 3. Parameter Plateau 3x2 Sensitivity Table
    clean_sens = [
        {k: v for k, v in r.items() if k != "in_sample_warning"}
        for r in res.sensitivity_rows
    ]
    _render_sensitivity_table(clean_sens)

    # 4. Extreme Stress Scenarios
    if res.stress_scenarios:
        _render_stress_scenarios(f"L3 {res.scoring_mode} | {res.fill_mode}", res.stress_scenarios)

    # 5. L3 Fail-Closed Gate Panel
    g = res.l3_gate
    g_style = "bold green" if g.tier in ("EXCELLENT", "PASS") else ("bold yellow" if g.tier == "INSUFFICIENT_DATA" else "bold red")
    border = "green" if g.passed else ("yellow" if g.tier == "INSUFFICIENT_DATA" else "red")
    g_lines = [f"[{g_style}]{g.summary}[/{g_style}]"]
    for ck in g.checks:
        flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
        g_lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
    console.print(
        Panel(
            "\n".join(g_lines),
            title=f"[{g_style}]L3 撮合鲁棒性、滑点压力与参数高原门禁 ({g.tier})[/{g_style}]",
            border_style=border,
        )
    )

    if strict_l3 and not g.passed:
        console.print("[bold red]L3 严格门禁失败：撮合一致性、滑点压力、参数高原、极端切片或换手边界未达标。[/bold red]")
        raise typer.Exit(code=1)


@app.command("walk-forward")
def cmd_walk_forward(
    start: Optional[str] = typer.Option(None, "--start", help="总样本起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="总样本结束日期 (YYYY-MM-DD)"),
    train_days: int = typer.Option(252, "--train-days", help="训练窗口交易日数"),
    test_days: int = typer.Option(126, "--test-days", help="每次样本外测试交易日数"),
    step_days: int = typer.Option(126, "--step-days", help="窗口滚动步长交易日数"),
    mode: str = typer.Option("expanding", "--mode", help="窗口模式：expanding 或 rolling"),
    fill: str = typer.Option("close", "--fill", help="撮合模式：close 或 next_open"),
    intraday_stop: Optional[bool] = typer.Option(None, "--intraday-stop/--no-intraday-stop", help="开启盘中止损路径近似"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    scoring_mode: Optional[str] = typer.Option(None, "--scoring-mode", help="Alpha 引擎 (alpha_static_pit / alpha_static / alpha_ml)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="按历史 universe_snapshots 快照执行 PIT 验证"),
    save_exp: bool = typer.Option(False, "--save-exp", help="将拼接 OOS 结果写入 research_experiments 并计算 DSR"),
    exp_tag: Optional[str] = typer.Option(None, "--exp-tag", help="实验标签（默认 wf_<scoring>_<fill>）"),
    strict_l4: bool = typer.Option(False, "--strict-l4", help="L4 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行 Walk-Forward 验证"),
) -> None:
    """运行 Walk-Forward 滚动/扩展样本外验证，输出拼接 OOS 绩效、DSR、Bootstrap 显著性与 L4 门禁。"""
    service = _get_service(use_draft=draft)
    try:
        with console.status(f"[bold cyan]正在运行 Walk-Forward ({mode} | {fill})...[/bold cyan]"):
            wf: WalkForwardResult = service.run_walk_forward(
                start_date=start,
                end_date=end,
                train_days=train_days,
                test_days=test_days,
                step_days=step_days,
                window_mode=mode,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                scoring_mode=scoring_mode,
                enable_intraday_stop=intraday_stop,
                use_pit_snapshots=pit,
            )
    except Exception as exc:
        console.print(f"[bold red]Walk-Forward 验证失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    m = wf.stitched_metrics
    console.print(
        Panel(
            f"[bold]OOS 区间[/bold]：{wf.start_date} ~ {wf.end_date}  |  [bold]窗口数[/bold]：{len(wf.windows)} ({wf.window_mode})\n"
            f"[bold]拼接总收益[/bold]：{_fmt_pct(m.total_return, signed=True)}  |  "
            f"[bold]年化[/bold]：{_fmt_pct(m.annual_return, signed=True)}  |  "
            f"[bold]最大回撤[/bold]：{_fmt_pct(m.max_drawdown)}  |  "
            f"[bold]夏普[/bold]：{m.sharpe_ratio:.2f}  |  [bold]卡玛[/bold]：{m.calmar_ratio:.2f}\n"
            f"[bold]基准超额[/bold]：{_fmt_pct(m.excess_return, signed=True)}  |  "
            f"[bold]正收益窗口胜率[/bold]：{wf.oos_positive_window_rate:.1%}  |  "
            f"[bold]窗口中位夏普[/bold]：{wf.oos_median_sharpe:.2f}\n"
            f"[bold]DSR[/bold]：{f'{wf.dsr:.4f} (m={wf.trial_count})' if wf.dsr is not None else '-'}  |  "
            f"[bold]Bootstrap P(SR>0)[/bold]：{f'{wf.bootstrap_sharpe.prob_positive:.1%} (95%CI [{wf.bootstrap_sharpe.ci_low_95:+.2f}, {wf.bootstrap_sharpe.ci_high_95:+.2f}])' if wf.bootstrap_sharpe is not None else '-'}",
            title=f"[bold cyan]Walk-Forward 样本外验证汇总 ({wf.scoring_mode} | {wf.fill_mode})[/bold cyan]",
            border_style="cyan",
        )
    )

    if wf.windows:
        wt = Table(title="各滚动周期 OOS 表现", box=box.ROUNDED, header_style="bold cyan")
        wt.add_column("周期", justify="right")
        wt.add_column("样本外区间")
        wt.add_column("主导市况", justify="center")
        wt.add_column("区间收益", justify="right")
        wt.add_column("年化收益", justify="right")
        wt.add_column("夏普", justify="right")
        wt.add_column("卡玛", justify="right")
        wt.add_column("最大回撤", justify="right")
        wt.add_column("超额收益", justify="right")
        for w in wf.windows:
            wt.add_row(
                f"W{w.window_index}",
                f"{w.test_start}~{w.test_end}",
                w.dominant_regime or "-",
                _fmt_pct(w.total_return, signed=True),
                _fmt_pct(w.annual_return, signed=True),
                f"{w.sharpe_ratio:.2f}",
                f"{w.calmar_ratio:.2f}",
                _fmt_pct(w.max_drawdown),
                _fmt_pct(w.excess_return, signed=True),
            )
        console.print(wt)

    if wf.yearly_breakdown:
        yt = Table(title="分年份 OOS 绩效统计", box=box.ROUNDED, header_style="bold green")
        yt.add_column("年份", style="bold")
        yt.add_column("交易日", justify="right")
        yt.add_column("年度收益", justify="right")
        yt.add_column("最大回撤", justify="right")
        yt.add_column("夏普", justify="right")
        yt.add_column("卡玛", justify="right")
        yt.add_column("沪深300", justify="right")
        yt.add_column("超额收益", justify="right")
        for yr in wf.yearly_breakdown:
            yt.add_row(
                yr.year,
                str(yr.trading_days),
                _fmt_pct(yr.total_return, signed=True),
                _fmt_pct(yr.max_drawdown),
                f"{yr.sharpe_ratio:.2f}",
                f"{yr.calmar_ratio:.2f}",
                _fmt_pct(yr.benchmark_return, signed=True),
                _fmt_pct(yr.excess_return, signed=True),
            )
        console.print(yt)

    if wf.stress_scenarios:
        _render_stress_scenarios(f"WF-OOS {wf.scoring_mode}", wf.stress_scenarios)

    if wf.l4_gate is not None:
        g = wf.l4_gate
        g_style = "bold green" if g.tier in ("EXCELLENT", "PASS") else ("bold yellow" if g.tier == "INSUFFICIENT_DATA" else "bold red")
        border = "green" if g.passed else ("yellow" if g.tier == "INSUFFICIENT_DATA" else "red")
        g_lines = [f"[{g_style}]{g.summary}[/{g_style}]"]
        for ck in g.checks:
            flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
            g_lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
        console.print(
            Panel(
                "\n".join(g_lines),
                title=f"[{g_style}]L4 Walk-Forward 样本外与统计防过拟合门禁 ({g.tier})[/{g_style}]",
                border_style=border,
            )
        )

    if save_exp:
        tag = exp_tag or f"wf_{wf.scoring_mode}_{wf.fill_mode}"
        rec = service.save_walk_forward_experiment(wf, tag=tag)
        dsr_txt = f"{rec.dsr:.4f}" if rec.dsr is not None else "-"
        console.print(
            f"[green]已写入研究实验库：[/green]id={rec.id} tag={rec.tag} "
            f"split={rec.split_type} trials={rec.trial_count} DSR={dsr_txt}"
        )

    if strict_l4 and (wf.l4_gate is None or not wf.l4_gate.passed):
        console.print("[bold red]L4 严格门禁失败：样本外多窗口一致性、拼接质量、DSR、Bootstrap 显著性或 OOS/IS 衰减未达标。[/bold red]")
        raise typer.Exit(code=1)


@app.command("factor-lab")
def cmd_factor_lab(
    start: Optional[str] = typer.Option(None, "--start", help="研究起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="研究结束日期 (YYYY-MM-DD)"),
    scoring_mode: str = typer.Option(
        "alpha_static",
        "--scoring-mode",
        help="Alpha 引擎：alpha_static_pit / alpha_static / alpha_ml / compare",
    ),
    zoo: bool = typer.Option(False, "--zoo", help="全量扫描经典因子储备库 (Qlib158/WQ101/GTJA191/BarraCNE5)"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="按历史 universe_snapshots 快照执行 PIT 无幸存者偏差因子检验"),
    strict_l0: bool = typer.Option(False, "--strict-l0", help="L0 严格门禁模式：未通过 L0 检验时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行因子检验"),
) -> None:
    """运行因子研究实验室：计算 5/10/20 日 RankIC、纯多头头部超额、L0 准入门禁及可选经典因子库体检。"""
    service = _get_service(use_draft=draft)
    valid_fl_modes = [*service.list_alpha_models(factor_lab_only=True)[0], "compare"]
    if scoring_mode not in valid_fl_modes:
        console.print(f"[bold red]--scoring-mode 仅支持 {' / '.join(valid_fl_modes)}[/bold red]")
        raise typer.Exit(code=1)
    l0_failed_modes: list[str] = []
    try:
        modes = ["alpha_static_pit", "alpha_static"] if scoring_mode == "compare" else [scoring_mode]
        for idx, m in enumerate(modes):
            with console.status(f"[bold cyan]正在计算因子研究指标 ({m}{'|全量Zoo' if zoo else ''})...[/bold cyan]"):
                res = service.run_factor_lab(
                    start_date=start,
                    end_date=end,
                    scoring_mode=m,
                    include_zoo=zoo and (idx == 0),
                    use_pit_snapshots=pit,
                )
            _render_factor_lab_result(res)
            if res.l0_gate is None or not res.l0_gate.passed:
                l0_failed_modes.append(m)
    except Exception as exc:
        console.print(f"[bold red]因子检验失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc
    if strict_l0 and l0_failed_modes:
        console.print(
            f"[bold red]L0 严格门禁失败：{', '.join(l0_failed_modes)} 未通过 L0 检验。[/bold red]"
        )
        raise typer.Exit(code=1)


@app.command("experiments")
def cmd_experiments(
    limit: int = typer.Option(20, "--limit", "-n", help="显示最近实验条数"),
    split_type: Optional[str] = typer.Option(None, "--split-type", help="筛选区间类型 (in_sample / out_of_sample / full)"),
) -> None:
    """查看研究实验演进记录与 Deflated Sharpe Ratio (DSR) 防过拟合评估。"""
    service = _get_service()
    exps = service.list_experiments(limit=limit, split_type=split_type)
    if not exps:
        console.print("[dim]暂无实验记录，可运行 `astock backtest --save-exp --exp-tag baseline` 保存。[/dim]")
        return
    tbl = Table(title="研究实验演进与 DSR 追踪台", box=box.ROUNDED, header_style="bold cyan")
    tbl.add_column("ID", justify="right")
    tbl.add_column("时间")
    tbl.add_column("标签", style="bold")
    tbl.add_column("区间", justify="center")
    tbl.add_column("引擎")
    tbl.add_column("撮合", justify="center")
    tbl.add_column("日期范围")
    tbl.add_column("年化", justify="right")
    tbl.add_column("夏普", justify="right")
    tbl.add_column("回撤", justify="right")
    tbl.add_column("换手", justify="right")
    tbl.add_column("DSR(试验)", justify="right")
    for e in exps:
        m = e.metrics
        dsr_txt = f"{e.dsr:.3f} (m={e.trial_count})" if e.dsr is not None else "-"
        tbl.add_row(
            str(e.id),
            e.run_at[:16],
            e.tag or "-",
            e.split_type,
            e.scoring_mode,
            e.fill_mode,
            f"{e.start_date}~{e.end_date}",
            _fmt_pct(float(m.get("annual_return", 0.0)), signed=True),
            f"{float(m.get('sharpe_ratio', 0.0)):.2f}",
            _fmt_pct(float(m.get("max_drawdown", 0.0))),
            f"{float(m.get('annual_turnover', 0.0)):.1f}x",
            dsr_txt,
        )
    console.print(tbl)


@app.command("release-l5")
def cmd_release_l5(
    draft: bool = typer.Option(True, "--draft/--active", help="校验草稿配置（默认）或当前生产发布版本"),
    account: str = typer.Option("paper", "--account", "-a", help="用于浸泡检验的模拟盘账本名称"),
    exp_id: Optional[int] = typer.Option(None, "--exp-id", help="指定绑定的研究实验 ID（留空自动匹配当前数据集最新实验）"),
    start: Optional[str] = typer.Option(None, "--start", help="模拟盘浸泡统计起始日期 YYYY-MM-DD"),
    end: Optional[str] = typer.Option(None, "--end", help="模拟盘浸泡统计结束日期 YYYY-MM-DD"),
    min_soak_days: int = typer.Option(20, "--min-soak-days", help="最低浸泡交易日数门槛（默认 20 天）"),
    export_json: Optional[Path] = typer.Option(None, "--export-json", help="将只读研究证据包导出为 JSON 文件"),
    strict_l5: bool = typer.Option(False, "--strict-l5", help="L5 严格门禁模式：未通过时以非零状态码退出"),
) -> None:
    """生成只读研究证据包（Evidence Pack）并执行 L5 模拟盘浸泡发布门禁（Fail-Closed）。"""
    source = "draft" if draft else "release"
    service = _get_service(use_draft=draft)
    try:
        with console.status(f"[bold cyan]正在生成 L5 研究证据包并校验 {account} 浸泡指标...[/bold cyan]"):
            pack = service.build_release_evidence_pack(
                source=source,
                experiment_id=exp_id,
                account=account,
                start_date=start,
                end_date=end,
                min_soak_days=min_soak_days,
            )
    except Exception as exc:
        console.print(f"[bold red]L5 证据包生成失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    src_desc = (
        f"draft:{pack.draft_id}@r{pack.draft_revision}"
        if pack.source == "draft"
        else f"release:{pack.version_tag or f'#{pack.release_id}'}"
    )
    exp_desc = (
        f"#{pack.experiment_id} ({pack.experiment_tag or '-'} | {pack.experiment_split_type} | "
        f"DSR={f'{pack.experiment_dsr:.4f}' if pack.experiment_dsr is not None else '-'}, m={pack.experiment_trial_count})"
        if pack.experiment_id is not None
        else "[yellow]未匹配到有效实验记录[/yellow]"
    )
    console.print(
        Panel(
            f"[bold]校验对象[/bold]：{src_desc}  |  [bold]代码版本[/bold]：v{pack.code_version}  |  "
            f"[bold]模型 / 档位[/bold]：{pack.scoring_mode} / {pack.profile_name}\n"
            f"[bold]配置哈希 (content_hash)[/bold]：{pack.content_hash[:16]}…  |  "
            f"[bold]数据集哈希 (dataset_hash)[/bold]：{pack.dataset_hash[:16] or '-'}…\n"
            f"[bold]绑定实验[/bold]：{exp_desc}",
            title="[bold cyan]L5 只读研究证据包 (Release Evidence Pack)[/bold cyan]",
            border_style="cyan",
        )
    )

    soak = pack.paper_soak
    st = Table(title=f"模拟盘浸泡实测指标 ({soak.account} | {soak.start_date} ~ {soak.end_date})", box=box.ROUNDED, header_style="bold cyan")
    st.add_column("指标", style="bold")
    st.add_column("实测值", justify="right")
    st.add_column("说明")
    st.add_row("浸泡交易日数", f"{soak.soak_trading_days} 天", f"门槛 ≥ {min_soak_days} 天（优秀 ≥ 40 天）")
    st.add_row(
        "建议单 / 成交 / 漏单 / 计划外",
        f"{soak.signal_order_count} / {soak.matched_count + soak.partial_count} / {soak.missed_count} / {soak.unplanned_count}",
        f"成交率 {soak.fill_rate:.1%}",
    )
    st.add_row("人工跳过/漏单率", f"{soak.manual_skip_rate:.1%}", "门槛 ≤ 10%（优秀 ≤ 5%）")
    st.add_row(
        "加权滑点 vs 回测假设",
        f"{soak.weighted_slippage_bps:+.2f} bps vs {soak.assumed_slippage_bps:.1f} bps",
        f"偏差 {soak.slippage_deviation_bps:+.2f} bps（允许 ±10 bps）",
    )
    st.add_row("ETF 高溢价拒买次数", f"{soak.etf_premium_block_count} 次", "监控避险 ETF 溢价摩擦")
    st.add_row("账户回撤熔断触发天数", f"{soak.drawdown_guard_trigger_days} 天", "浸泡期风控事件记录")
    console.print(st)

    g = pack.l5_gate
    g_style = "bold green" if g.tier in ("EXCELLENT", "PASS") else ("bold yellow" if g.tier == "INSUFFICIENT_DATA" else "bold red")
    border = "green" if g.passed else ("yellow" if g.tier == "INSUFFICIENT_DATA" else "red")
    g_lines = [f"[{g_style}]{g.summary}[/{g_style}]"]
    for ck in g.checks:
        flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
        g_lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
    console.print(
        Panel(
            "\n".join(g_lines),
            title=f"[{g_style}]L5 模拟盘浸泡与研究证据包发布门禁 ({g.tier})[/{g_style}]",
            border_style=border,
        )
    )

    if export_json is not None:
        export_json.parent.mkdir(parents=True, exist_ok=True)
        export_json.write_text(pack.model_dump_json(indent=2) + "\n", encoding="utf-8")
        console.print(f"[green]已导出只读研究证据包至：{export_json}[/green]")

    if strict_l5 and not g.passed:
        console.print("[bold red]L5 严格门禁失败：证据包哈希校验、研究实验绑定、模拟盘浸泡时长、执行缺口或人工纪律未达标。[/bold red]")
        raise typer.Exit(code=1)


@app.command("conditional-orders")
def cmd_conditional_orders(
    account: str = typer.Option("paper", "--account", "-a", help="账本名称 (paper / live)"),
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


# ============================================================
# Subcommand group: watchlist
# ============================================================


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


# ============================================================
# Subcommand group: account
# ============================================================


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


# ============================================================
# Subcommand group: data
# ============================================================


@data_app.command("audit")
def data_audit(
    strict: bool = typer.Option(False, "--strict", help="严格模式：存在任意 ERROR 级异常时以非零状态码退出"),
) -> None:
    """运行数据库质量巡检，展示表行数、换手率/成交额缺失与告警项。"""
    service = _get_service()
    report = service.audit_data_quality()
    stats = service.db.get_table_stats()

    console.print(
        Panel(
            f"[bold]Schema 版本[/bold]：v{report.schema_version}  |  "
            f"[bold]标的数[/bold]：{report.total_symbols}  |  "
            f"[bold]日线总数[/bold]：{report.total_bars:,}  |  "
            f"[bold]最新交易日[/bold]：{report.latest_trade_date or '-'}\n"
            f"[bold]公司行动记录[/bold]：{report.corporate_actions_count}  |  "
            f"[bold]交易日历天数[/bold]：{report.calendar_days_count}  |  "
            f"[bold]换手率空值[/bold]：{report.null_turnover_count:,}  |  "
            f"[bold]零成交额[/bold]：{report.zero_amount_count:,}  |  "
            f"[bold]OHLC 异常[/bold]：{report.bad_ohlc_count}",
            title="[bold cyan]AStock Quant 数据质量巡检报告[/bold cyan]",
            border_style="cyan",
        )
    )

    stat_table = Table(title="各数据表行数概况", box=box.ROUNDED, header_style="bold cyan")
    stat_table.add_column("数据表", style="cyan")
    stat_table.add_column("记录数", justify="right")
    for tbl, cnt in stats.items():
        stat_table.add_row(tbl, f"{cnt:,}")
    console.print(stat_table)

    if not report.issues:
        console.print("[bold green]未检测到数据质量告警。[/bold green]")
        return

    issue_table = Table(title=f"巡检告警明细（共 {len(report.issues)} 项）", box=box.ROUNDED, header_style="bold yellow")
    issue_table.add_column("级别", justify="center", no_wrap=True)
    issue_table.add_column("标的", style="cyan", no_wrap=True)
    issue_table.add_column("类别", no_wrap=True)
    issue_table.add_column("说明", overflow="fold")
    issue_table.add_column("数量", justify="right")
    for iss in report.issues:
        sev_style = "bold red" if iss.severity == "ERROR" else ("yellow" if iss.severity == "WARN" else "dim")
        issue_table.add_row(
            Text(iss.severity, style=sev_style),
            iss.code or "-",
            iss.category,
            iss.message,
            str(iss.count),
        )
    console.print(issue_table)
    err_cnt = sum(1 for iss in report.issues if iss.severity == "ERROR")
    if strict and err_cnt > 0:
        console.print(f"[bold red]严格模式门禁失败：检测到 {err_cnt} 项 ERROR 级数据异常。[/bold red]")
        raise typer.Exit(code=1)


@data_app.command("backfill")
def data_backfill(
    fetch_provider: bool = typer.Option(False, "--fetch-provider", help="额外联网拉取官方交易日历与公司行动公告"),
) -> None:
    """回填存量日线对应的公司行动、证券元数据、同步状态及交易日历。"""
    service = _get_service()
    with console.status("[bold cyan]正在回填公司行动、元数据与交易日历...[/bold cyan]"):
        res = service.backfill_storage(fetch_provider_ca=fetch_provider)
    console.print(
        Panel(
            f"[bold]处理标的数[/bold]：{res['symbols']}  |  "
            f"[bold]公司行动[/bold]：{res['corporate_actions']}  |  "
            f"[bold]证券元数据[/bold]：{res['instruments']}  |  "
            f"[bold]同步状态[/bold]：{res['sync_states']}  |  "
            f"[bold]交易日历[/bold]：{res['calendar_days']} 天",
            title="[bold green]存储回填完成[/bold green]",
            border_style="green",
        )
    )


@data_app.command("backup")
def data_backup(
    dest: Optional[Path] = typer.Option(None, "--dest", "-o", help="自定义备份文件路径（留空则写入滚动备份目录）"),
) -> None:
    """使用 SQLite 在线热备 API 创建数据库一致性快照。"""
    service = _get_service()
    try:
        out_path = service.backup_database(dest_path=dest)
    except Exception as exc:
        console.print(f"[bold red]热备失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc
    console.print(f"[bold green]数据库在线热备成功：[/bold green]{out_path}")


@data_app.command("export")
def data_export(
    out_dir: Path = typer.Option(Path("data/exports"), "--dir", "-d", help="导出目录"),
    per_symbol: bool = typer.Option(False, "--per-symbol", help="按证券代码拆分导出独立文件"),
) -> None:
    """导出日线行情为 Parquet 列式文件（无 pyarrow 时降级为 CSV）。"""
    service = _get_service()
    written = service.export_bars_parquet(dest_dir=out_dir, per_symbol=per_symbol)
    if not written:
        console.print("[yellow]当前无日线数据可导出。[/yellow]")
        return
    sample_path = next(iter(written.values()))
    console.print(f"[bold green]已导出 {len(written)} 个文件[/bold green]（示例：{sample_path}）")


@data_app.command("snapshot")
def data_snapshot(
    out_dir: Path = typer.Option(Path("data/snapshots"), "--dir", "-d", help="快照输出目录"),
    as_of: Optional[str] = typer.Option(None, "--asof", help="截止交易日期 YYYY-MM-DD（留空为全量）"),
    per_symbol: bool = typer.Option(False, "--per-symbol", help="按证券代码拆分导出"),
) -> None:
    """导出带 manifest.json 与 dataset_hash 的可复现 Parquet 数据快照（D1-4）。"""
    service = _get_service()
    res = service.export_data_snapshot(dest_dir=out_dir, as_of_date=as_of, per_symbol=per_symbol)
    console.print(
        f"[bold green]数据快照已导出[/bold green]：hash={res['dataset_hash']} | "
        f"rows={res['exported_rows']:,} | manifest={res['manifest_path']}"
    )


@data_app.command("restore")
def data_restore(
    backup_file: Path = typer.Argument(..., help="待恢复的 SQLite 备份文件路径"),
) -> None:
    """校验备份完整性并原子恢复 SQLite 数据库（恢复前自动留存安全副本）。"""
    service = _get_service()
    try:
        res = service.restore_database(backup_file)
    except Exception as exc:
        console.print(f"[bold red]数据库恢复失败[/bold red]：{exc}")
        raise typer.Exit(code=1)
    console.print(
        f"[bold green]数据库恢复成功[/bold green]：目标={res['target_db']} | "
        f"安全副本={res['safety_backup'] or '-'} | quick_check={res['quick_check']}"
    )


@data_app.command("prune")
def data_prune(
    keep_signal_days: int = typer.Option(90, "--keep-signal-days", help="daily_signals 保留天数"),
    keep_intraday_days: int = typer.Option(30, "--keep-intraday-days", help="intraday_snapshots 保留天数"),
) -> None:
    """清理过期的每日决策报告缓存与盘中快照以控制数据库体积。"""
    service = _get_service()
    res = service.prune_database(
        keep_signal_days=keep_signal_days,
        keep_intraday_days=keep_intraday_days,
    )
    console.print(
        f"[bold green]历史数据清理完成[/bold green]："
        f"daily_signals 删除 {res['deleted_daily_signals']} 行 | "
        f"intraday_snapshots 删除 {res['deleted_intraday_snapshots']} 行"
    )


@data_app.command("vacuum")
def data_vacuum() -> None:
    """执行 WAL 截断检查点 + VACUUM + ANALYZE 回收数据库碎片空间。"""
    service = _get_service()
    res = service.vacuum_database()
    before_mb = res["size_before_bytes"] / (1024 * 1024)
    after_mb = res["size_after_bytes"] / (1024 * 1024)
    reclaimed_mb = res["reclaimed_bytes"] / (1024 * 1024)
    console.print(
        f"[bold green]数据库压缩完成[/bold green]："
        f"{before_mb:.2f} MB -> {after_mb:.2f} MB（回收 {reclaimed_mb:.2f} MB）"
    )


@data_app.command("health")
def data_health() -> None:
    """运行数据库健康体检（quick_check、Schema 版本、体积与核心表统计）。"""
    service = _get_service()
    res = service.check_database_health()
    status_str = "[bold green]OK[/bold green]" if res["quick_check_ok"] else f"[bold red]{res['quick_check']}[/bold red]"
    db_mb = res["db_size_bytes"] / (1024 * 1024)
    wal_mb = res["wal_size_bytes"] / (1024 * 1024)
    tbl = Table(title="AStock Quant 数据库健康体检", box=box.ROUNDED)
    tbl.add_column("检查项", style="cyan")
    tbl.add_column("状态 / 数值", style="white")
    tbl.add_row("数据库路径", res["db_path"])
    tbl.add_row("quick_check", status_str)
    tbl.add_row("Schema 版本", str(res["schema_version"]))
    tbl.add_row("主库 / WAL 体积", f"{db_mb:.2f} MB / {wal_mb:.2f} MB")
    tbl.add_row("最新交易日历", res["latest_trading_date"] or "-")
    stats = res.get("table_stats") or {}
    tbl.add_row("daily_bars / daily_signals", f"{stats.get('daily_bars', 0):,} / {stats.get('daily_signals', 0):,}")
    tbl.add_row("data_quarantine", str(stats.get("data_quarantine", 0)))
    console.print(tbl)
    if not res["quick_check_ok"]:
        raise typer.Exit(code=1)


# ============================================================
# Subcommand group: ops (P2-2 fail-closed scheduler checks)
# ============================================================


@ops_app.command("premarket-check")
def ops_premarket_check(
    run_date: Optional[str] = typer.Option(None, "--date", help="检查日期 YYYY-MM-DD（默认今日）"),
    notify: bool = typer.Option(False, "--notify", help="异常时推送 Webhook 告警"),
) -> None:
    """盘前数据与交易日历就绪自检（严格 fail-closed，P2-2）。"""
    service = _get_service()
    res = service.run_premarket_check(run_date=run_date, notify=notify)
    ok = bool(res.get("ok"))
    issues = res.get("issues") or []
    console.print(
        Panel(
            f"[bold]日期[/bold]：{res.get('date')}  |  [bold]状态[/bold]：{res.get('status')}\n"
            f"[bold]说明[/bold]：{res.get('message')}"
            + ("\n[red]问题明细：[/red]" + "；".join(issues) if issues else ""),
            title="[bold green]盘前自检通过[/bold green]" if ok else "[bold red]盘前自检拦截[/bold red]",
            border_style="green" if ok else "red",
        )
    )
    if not ok:
        raise typer.Exit(code=1)


@ops_app.command("unfilled-reminder")
def ops_unfilled_reminder(
    run_date: Optional[str] = typer.Option(None, "--date", help="检查日期 YYYY-MM-DD（默认今日）"),
    accounts: Optional[str] = typer.Option(None, "--accounts", help="逗号分隔账本，默认 paper,live"),
    notify: bool = typer.Option(False, "--notify", help="存在未确认建议单时推送 Webhook 提醒"),
) -> None:
    """14:30 后检查未确认入账的尾盘建议单并提醒（严格 fail-closed，P2-2）。"""
    service = _get_service()
    acct_list = [a.strip() for a in accounts.split(",") if a.strip()] if accounts else None
    res = service.run_unfilled_reminder(run_date=run_date, accounts=acct_list, notify=notify)
    ok = bool(res.get("ok"))
    console.print(
        Panel(
            f"[bold]日期[/bold]：{res.get('date')}  |  [bold]状态[/bold]：{res.get('status')}  |  "
            f"[bold]未确认笔数[/bold]：{res.get('total_unconfirmed', 0)}\n"
            f"[bold]说明[/bold]：{res.get('message')}",
            title="[bold cyan]未成交确认检查[/bold cyan]",
            border_style="green" if ok else "red",
        )
    )
    if not ok:
        raise typer.Exit(code=1)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
