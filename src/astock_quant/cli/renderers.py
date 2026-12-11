"""CLI Rich 表格与决策/回测/因子实验渲染辅助函数。"""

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

from astock_quant.cli.app import console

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
