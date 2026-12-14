"""CLI 回测、分层归因、L3 鲁棒性审计、Walk-Forward、因子实验室与 L5 发布门禁命令。"""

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


def _get_service(use_draft: bool = False, strategy_key: str | None = None) -> QuantService:
    import sys

    cli_root = sys.modules['astock_quant.cli.app']

    if strategy_key:
        try:
            return cli_root._get_service(use_draft=use_draft, strategy_key=strategy_key)
        except TypeError:
            pass
    if use_draft:
        return cli_root._get_service(use_draft=True)
    return cli_root._get_service()


@app.command("backtest")
def cmd_backtest(
    start: Optional[str] = typer.Option(None, "--start", help="回测起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="回测结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    fill: str = typer.Option("next_open", "--fill", help="撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    account_fees: str = typer.Option("paper", "--account-fees", help="费率模板所属模拟盘账本（默认 paper）"),
    scoring_mode: str = typer.Option(
        "alpha_static_pit",
        "--scoring-mode",
        help="Alpha 引擎：alpha_static_pit / alpha_ml（加载各自独立策略配置）/ compare（以当前生产策略配置横向对比）",
    ),
    compare_fills: bool = typer.Option(False, "--compare-fills", help="并排对比 next_open 与 next_vwap（含盘中止损路径近似）执行差距"),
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
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)

    service = _get_service(use_draft=draft, strategy_key=(None if scoring_mode == 'compare' else scoring_mode))
    valid_modes = [*service.list_alpha_models()[0], "compare"]
    if scoring_mode not in valid_modes:
        console.print(f"[bold red]--scoring-mode 仅支持 {' / '.join(valid_modes)}[/bold red]")
        raise typer.Exit(code=1)
    primary_res: BacktestResult | None = None
    try:
        if scoring_mode == "compare":
            with console.status("[bold cyan]正在运行 alpha_static_pit vs alpha_ml 对比回测...[/bold cyan]"):
                res_pit, res_ml = service.compare_scoring_modes(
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
                [("PIT基本面静态 (alpha_static_pit)", res_pit), ("机器学习 (alpha_ml)", res_ml)]
            )
            _render_regime_breakdown("alpha_static_pit", res_pit)
            _render_stress_scenarios("alpha_static_pit", res_pit.stress_scenarios)
            _render_regime_breakdown("alpha_ml", res_ml)
            _render_stress_scenarios("alpha_ml", res_ml.stress_scenarios)
            _render_risk_attribution(res_pit, "alpha_static_pit")
            _render_risk_attribution(res_ml, "alpha_ml")
            _render_is_oos(res_pit)
            primary_res = res_pit
            base_capital = res_pit.initial_capital
            sens_scoring = "alpha_static_pit"
        elif compare_fills:
            with console.status("[bold cyan]正在运行 next_open & next_vwap 4 变体执行差距对照...[/bold cyan]"):
                gap: ExecutionGapComparison = service.compare_execution_modes(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=scoring_mode,
                    use_pit_snapshots=pit,
                )
                res_open = gap.next_open_result or service.run_backtest(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode="next_open",
                    profile_name=profile,
                    account_for_fees=account_fees,
                    scoring_mode=scoring_mode,
                    enable_intraday_stop=False,
                    use_pit_snapshots=pit,
                )
                res_vwap = gap.next_vwap_result or service.run_backtest(
                    start_date=start,
                    end_date=end,
                    initial_capital=capital,
                    fill_mode="next_vwap",
                    profile_name=profile,
                    account_for_fees=account_for_fees,
                    scoring_mode=scoring_mode,
                    enable_intraday_stop=False,
                    use_pit_snapshots=pit,
                )
            _render_backtest_metrics(
                [("次日开盘 (next_open)", res_open), ("次日均价 (next_vwap)", res_vwap)]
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
            _render_regime_breakdown("next_open", res_open)
            _render_stress_scenarios("next_open", res_open.stress_scenarios)
            _render_risk_attribution(res_open, "next_open")
            _render_risk_attribution(res_vwap, "next_vwap")
            _render_is_oos(res_open)
            _render_is_oos(res_vwap)
            primary_res = res_open
            base_capital = res_open.initial_capital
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
            label = f"{'次日均价' if fill == 'next_vwap' else '次日开盘'} ({scoring_mode})"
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
    fill: str = typer.Option("next_open", "--fill", help="成交模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring: Optional[str] = typer.Option(None, "--scoring", "--scoring-mode", help="打分模型：alpha_static_pit / alpha_ml"),
    account_fees: str = typer.Option("paper", "--fee-account", help="沿用哪个账本的费率配置"),
    intraday_stop: Optional[bool] = typer.Option(None, "--intraday-stop/--no-intraday-stop", help="是否在 L3 层开启盘中止损路径近似"),
    use_pit: bool = typer.Option(True, "--pit/--no-pit", help="是否启用历史 PIT 成分快照"),
    strict_l1_l2: bool = typer.Option(False, "--strict-l1-l2", help="L1-L2 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行三层归因回测"),
) -> None:
    """运行信号 → 风控 → 执行净值三层分层归因回测与 L1-L2 门禁审计。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft, strategy_key=scoring)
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
    fill: str = typer.Option("next_open", "--fill", help="主压力测试撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring: Optional[str] = typer.Option(None, "--scoring", "--scoring-mode", help="打分模型：alpha_static_pit / alpha_ml"),
    account_fees: str = typer.Option("paper", "--fee-account", help="沿用哪个账本的费率配置"),
    use_pit: bool = typer.Option(True, "--pit/--no-pit", help="是否启用历史 PIT 成分快照"),
    strict_l3: bool = typer.Option(False, "--strict-l3", help="L3 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行 L3 鲁棒性审计"),
) -> None:
    """运行 L3 撮合鲁棒性、滑点压力曲线、参数高原与极端压力切片门禁审计。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)

    service = _get_service(use_draft=draft, strategy_key=scoring)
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
    fill: str = typer.Option("next_open", "--fill", help="撮合模式：next_open / next_vwap"),
    intraday_stop: Optional[bool] = typer.Option(None, "--intraday-stop/--no-intraday-stop", help="开启盘中止损路径近似"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风险档位"),
    scoring_mode: Optional[str] = typer.Option(None, "--scoring-mode", help="Alpha 引擎 (alpha_static_pit / alpha_ml)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="按历史 universe_snapshots 快照执行 PIT 验证"),
    save_exp: bool = typer.Option(False, "--save-exp", help="将拼接 OOS 结果写入 research_experiments 并计算 DSR"),
    exp_tag: Optional[str] = typer.Option(None, "--exp-tag", help="实验标签（默认 wf_<scoring>_<fill>）"),
    strict_l4: bool = typer.Option(False, "--strict-l4", help="L4 严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行 Walk-Forward 验证"),
) -> None:
    """运行 Walk-Forward 滚动/扩展样本外验证，输出拼接 OOS 绩效、DSR、Bootstrap 显著性与 L4 门禁。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft, strategy_key=scoring_mode)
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
        "alpha_static_pit",
        "--scoring-mode",
        help="Alpha 引擎：alpha_static_pit / alpha_ml（加载各自独立策略配置）/ compare（以当前生产策略配置横向对比）",
    ),
    zoo: bool = typer.Option(False, "--zoo", help="全量扫描经典因子储备库 (Qlib158/WQ101/GTJA191/BarraCNE5)"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="按历史 universe_snapshots 快照执行 PIT 无幸存者偏差因子检验"),
    strict_l0: bool = typer.Option(False, "--strict-l0", help="L0 严格门禁模式：未通过 L0 检验时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用未发布的策略草稿配置运行因子检验"),
) -> None:
    """运行因子研究实验室：计算 5/10/20 日 RankIC、纯多头头部超额、L0 准入门禁及可选经典因子库体检。"""
    service = _get_service(use_draft=draft, strategy_key=(None if scoring_mode == 'compare' else scoring_mode))
    valid_fl_modes = [*service.list_alpha_models(factor_lab_only=True)[0], "compare"]
    if scoring_mode not in valid_fl_modes:
        console.print(f"[bold red]--scoring-mode 仅支持 {' / '.join(valid_fl_modes)}[/bold red]")
        raise typer.Exit(code=1)
    l0_failed_modes: list[str] = []
    try:
        modes = service.list_alpha_models(factor_lab_only=True)[0] if scoring_mode == "compare" else [scoring_mode]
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


@app.command("eval-pbo")
def cmd_eval_pbo(
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="初始资金（元）"),
    fill: str = typer.Option("next_open", "--fill", help="撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring_mode: Optional[str] = typer.Option(None, "--scoring-mode", help="Alpha 引擎 (alpha_static_pit / alpha_ml)"),
    splits: int = typer.Option(8, "--splits", help="CSCV 对称分块数（偶数，默认 8）"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="启用 PIT 成分快照"),
    strict: bool = typer.Option(False, "--strict", help="严格门禁模式：未通过时以非零状态码退出"),
    draft: bool = typer.Option(False, "--draft", help="使用草稿配置运行检验"),
) -> None:
    """阶段一·1：运行 CSCV / PBO（组合对称交叉验证与回测过拟合概率）评估。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft, strategy_key=scoring_mode)
    try:
        with console.status(f"[bold cyan]正在运行 CSCV/PBO 过拟合概率评估 ({fill} | S={splits})...[/bold cyan]"):
            res = service.run_cscv_pbo(
                start_date=start,
                end_date=end,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                scoring_mode=scoring_mode,
                use_pit_snapshots=pit,
                n_splits=splits,
            )
    except Exception as exc:
        console.print(f"[bold red]CSCV/PBO 评估失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    style = "bold green" if res.tier in ("EXCELLENT", "PASS") else ("bold yellow" if res.tier == "INSUFFICIENT_DATA" else "bold red")
    border = "green" if res.passed else ("yellow" if res.tier == "INSUFFICIENT_DATA" else "red")
    lines = [
        f"[{style}]{res.summary}[/{style}]",
        f"[bold]区间[/bold]：{res.start_date} ~ {res.end_date} ({res.n_obs} 交易日)  |  "
        f"[bold]配置数 × 子块[/bold]：{res.n_trials} × {res.n_splits} ({res.n_combinations} 种对称划分)",
        f"[bold]Logit 分布[/bold]：均值 {res.logit_mean:+.3f}  |  中位 {res.logit_median:+.3f}  |  P10/P90 [{res.logit_p10:+.3f}, {res.logit_p90:+.3f}]",
    ]
    for ck in res.checks:
        flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
        lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
    console.print(Panel("\n".join(lines), title=f"[{style}]CSCV / PBO 回测过拟合概率 ({res.tier})[/{style}]", border_style=border))

    if res.trials:
        tt = Table(title="参与 CSCV 矩阵的候选参数配置", box=box.ROUNDED, header_style="bold cyan")
        tt.add_column("编号", style="bold")
        tt.add_column("参数扰动")
        tt.add_column("总收益", justify="right")
        tt.add_column("年化收益", justify="right")
        tt.add_column("夏普", justify="right")
        tt.add_column("最大回撤", justify="right")
        tt.add_column("成交数", justify="right")
        for tr in res.trials:
            tt.add_row(
                tr.trial_id,
                tr.label,
                _fmt_pct(tr.total_return, signed=True),
                _fmt_pct(tr.annual_return, signed=True),
                f"{tr.sharpe_ratio:.2f}",
                _fmt_pct(tr.max_drawdown),
                str(tr.trade_count),
            )
        console.print(tt)

    if strict and not res.passed:
        raise typer.Exit(code=1)


@app.command("eval-capacity")
def cmd_eval_capacity(
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="基准回测资金（元）"),
    fill: str = typer.Option("next_open", "--fill", help="撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    scoring_mode: Optional[str] = typer.Option(None, "--scoring-mode", help="Alpha 引擎"),
    impact_coeff: float = typer.Option(0.5, "--impact-coeff", help="平方根冲击系数 Y（默认 0.5）"),
    adv_limit: float = typer.Option(0.10, "--adv-limit", help="单笔成交占 ADV20 上限（默认 0.10）"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="启用 PIT 成分快照"),
    draft: bool = typer.Option(False, "--draft", help="使用草稿配置运行估算"),
) -> None:
    """阶段一·2：运行平方根冲击成本与策略资金容量上限估算。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft, strategy_key=scoring_mode)
    try:
        with console.status(f"[bold cyan]正在估算策略冲击成本与容量上限 ({fill})...[/bold cyan]"):
            res = service.run_capacity_estimation(
                start_date=start,
                end_date=end,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                scoring_mode=scoring_mode,
                use_pit_snapshots=pit,
                impact_coeff=impact_coeff,
                max_adv_participation_limit=adv_limit,
            )
    except Exception as exc:
        console.print(f"[bold red]容量估算失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(Panel(res.summary, title=f"[bold cyan]策略容量与冲击成本估算 ({res.scoring_mode} | {res.fill_mode})[/bold cyan]", border_style="cyan"))

    ct = Table(title="不同资金规模下的冲击拖累与净绩效", box=box.ROUNDED, header_style="bold cyan")
    ct.add_column("资金规模", justify="right", style="bold")
    ct.add_column("均值ADV占比", justify="right")
    ct.add_column("峰值ADV占比", justify="right")
    ct.add_column("超限订单比", justify="right")
    ct.add_column("单边冲击(bps)", justify="right")
    ct.add_column("年化冲击拖累", justify="right")
    ct.add_column("净年化收益", justify="right")
    ct.add_column("净夏普", justify="right")
    ct.add_column("净超额", justify="right")
    ct.add_column("安全边界", justify="center")
    for pt in res.tiers:
        ct.add_row(
            f"{pt.capital_wan:,.0f}万",
            f"{pt.avg_adv_participation:.2%}",
            f"{pt.max_adv_participation:.2%}",
            f"{pt.pct_trades_over_cap:.1%}",
            f"{pt.avg_impact_bps:.1f}",
            f"{pt.annual_impact_drag:.2%}",
            _fmt_pct(pt.net_annual_return, signed=True),
            f"{pt.net_sharpe:.2f}",
            _fmt_pct(pt.net_excess_return, signed=True),
            "[green]OK[/green]" if pt.within_safe_bounds else "[red]超限[/red]",
        )
    console.print(ct)

    if res.bottleneck_symbols:
        bt = Table(title="流动性瓶颈标的 Top 8", box=box.ROUNDED, header_style="bold yellow")
        bt.add_column("代码", style="bold")
        bt.add_column("名称")
        bt.add_column("成交笔数", justify="right")
        bt.add_column("均ADV20(万)", justify="right")
        bt.add_column("参考规模峰值占比", justify="right")
        bt.add_column("参考规模均冲击(bps)", justify="right")
        for b in res.bottleneck_symbols:
            bt.add_row(
                b.code,
                b.name or "-",
                str(b.trade_count),
                f"{b.avg_adv20 / 10000.0:,.1f}",
                f"{b.max_participation_at_ref:.2%}",
                f"{b.avg_impact_bps_at_ref:.1f}",
            )
        console.print(bt)


@app.command("eval-portfolio")
def cmd_eval_portfolio(
    strategies: Optional[str] = typer.Option(None, "--strategies", help="逗号分隔的策略列表（默认评估全部已注册策略）"),
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    capital: Optional[float] = typer.Option(None, "--capital", help="单策略初始资金（元）"),
    fill: str = typer.Option("next_open", "--fill", help="撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="风控档位"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="启用 PIT 成分快照"),
    draft: bool = typer.Option(False, "--draft", help="使用草稿配置运行评估"),
) -> None:
    """阶段二·1：运行多策略相关性、尾部压力相关性、边际 Alpha 与组合权重建议评估。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft)
    key_list = [s.strip() for s in strategies.split(",") if s.strip()] if strategies else None
    try:
        with console.status(f"[bold cyan]正在运行多策略相关性与边际 Alpha 分析 ({fill})...[/bold cyan]"):
            res = service.run_multi_strategy_evaluation(
                strategy_keys=key_list,
                start_date=start,
                end_date=end,
                initial_capital=capital,
                fill_mode=fill,
                profile_name=profile,
                use_pit_snapshots=pit,
            )
    except Exception as exc:
        console.print(f"[bold red]多策略评估失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    console.print(Panel(res.summary, title=f"[bold cyan]多策略协同与边际 Alpha ({res.start_date} ~ {res.end_date})[/bold cyan]", border_style="cyan"))

    if res.strategies:
        st = Table(title="各策略独立绩效与边际贡献", box=box.ROUNDED, header_style="bold cyan")
        st.add_column("策略", style="bold")
        st.add_column("年化收益", justify="right")
        st.add_column("夏普", justify="right")
        st.add_column("最大回撤", justify="right")
        st.add_column("均相关性", justify="right")
        st.add_column("压力相关性", justify="right")
        st.add_column("边际Alpha", justify="right")
        st.add_column("t-stat", justify="right")
        st.add_column("ΔSharpe", justify="right")
        st.add_column("协同结论", justify="center")
        for r in res.strategies:
            v_style = "green" if r.synergy_verdict == "ADDITIVE" else ("red" if r.synergy_verdict == "REDUNDANT" else "yellow")
            st.add_row(
                r.strategy_key,
                _fmt_pct(r.annual_return, signed=True),
                f"{r.sharpe_ratio:.2f}",
                _fmt_pct(r.max_drawdown),
                f"{r.avg_pairwise_corr:+.3f}",
                f"{r.avg_stress_corr:+.3f}",
                _fmt_pct(r.marginal_alpha_annual, signed=True),
                f"{r.marginal_alpha_t_stat:+.2f}",
                f"{r.marginal_sharpe_delta:+.3f}",
                f"[{v_style}]{r.synergy_verdict}[/{v_style}]",
            )
        console.print(st)

    if res.allocations:
        at = Table(title="组合权重配置建议", box=box.ROUNDED, header_style="bold green")
        at.add_column("配置方案", style="bold")
        at.add_column("权重分配")
        at.add_column("年化收益", justify="right")
        at.add_column("年化波动", justify="right")
        at.add_column("组合夏普", justify="right")
        at.add_column("最大回撤", justify="right")
        at.add_column("分散化比率", justify="right")
        for a in res.allocations:
            w_str = ", ".join(f"{k}:{v:.1%}" for k, v in a.weights.items())
            at.add_row(
                a.label,
                w_str,
                _fmt_pct(a.annual_return, signed=True),
                _fmt_pct(a.annual_volatility),
                f"{a.sharpe_ratio:.2f}",
                _fmt_pct(a.max_drawdown),
                f"{a.diversification_ratio:.2f}x",
            )
        console.print(at)


@app.command("eval-drift")
def cmd_eval_drift(
    account: str = typer.Option("paper", "--account", "-a", help="模拟盘账本名称"),
    start: Optional[str] = typer.Option(None, "--start", help="起始日期 (YYYY-MM-DD)"),
    end: Optional[str] = typer.Option(None, "--end", help="结束日期 (YYYY-MM-DD)"),
    fill: str = typer.Option("next_open", "--fill", help="影子回测撮合模式：next_open / next_vwap"),
    profile: Optional[str] = typer.Option(None, "--profile", "-p", help="覆盖风控档位"),
    scoring_mode: Optional[str] = typer.Option(None, "--scoring-mode", help="覆盖策略引擎"),
    pit: bool = typer.Option(True, "--pit/--no-pit", help="启用 PIT 成分快照"),
    draft: bool = typer.Option(False, "--draft", help="使用草稿配置运行影子回测"),
) -> None:
    """阶段二·2：运行模拟盘 vs 影子回测的漂移监控、滑点偏差与滚动 Alpha 衰减诊断。"""
    if fill not in ("next_open", "next_vwap"):
        console.print("[bold red]--fill 仅支持 next_open 或 next_vwap[/bold red]")
        raise typer.Exit(code=1)
    service = _get_service(use_draft=draft, strategy_key=scoring_mode)
    try:
        with console.status(f"[bold cyan]正在比对模拟盘 {account} 与同期影子回测 ({fill})...[/bold cyan]"):
            res = service.run_paper_drift_monitor(
                account=account,
                start_date=start,
                end_date=end,
                fill_mode=fill,
                profile_name=profile,
                scoring_mode=scoring_mode,
                use_pit_snapshots=pit,
            )
    except Exception as exc:
        console.print(f"[bold red]漂移监控失败：{exc}[/bold red]")
        raise typer.Exit(code=1) from exc

    st_style = "bold green" if res.status == "HEALTHY" else ("bold yellow" if res.status in ("WATCH", "INSUFFICIENT_DATA") else "bold red")
    border = "green" if res.status == "HEALTHY" else ("yellow" if res.status in ("WATCH", "INSUFFICIENT_DATA") else "red")
    lines = [
        f"[{st_style}]{res.summary}[/{st_style}]",
        f"[bold]年化漂移[/bold]：{_fmt_pct(res.annualized_drift, signed=True)}  |  "
        f"[bold]跟踪误差[/bold]：{_fmt_pct(res.tracking_error_annual)}  |  "
        f"[bold]漂移 IR[/bold]：{res.drift_information_ratio:+.2f}",
        f"[bold]最大回撤[/bold]：模拟盘 {_fmt_pct(res.paper_max_drawdown)} vs 回测 {_fmt_pct(res.backtest_max_drawdown)}  |  "
        f"[bold]实测滑点[/bold]：{res.weighted_slippage_bps:+.2f} bps (偏差 {res.slippage_deviation_bps:+.2f} bps)",
        f"[bold]最新滚动夏普[/bold]：20d={f'{res.rolling_20d_sharpe_latest:.2f}' if res.rolling_20d_sharpe_latest is not None else '-'}  |  "
        f"60d={f'{res.rolling_60d_sharpe_latest:.2f}' if res.rolling_60d_sharpe_latest is not None else '-'}  |  "
        f"[bold]月度衰减斜率[/bold]：{res.decay_slope_per_month:+.3f}/月",
    ]
    for ck in res.checks:
        flag = "[green]PASS[/green]" if ck.passed else "[red]FAIL[/red]"
        lines.append(f"• {flag} [bold]{ck.name}[/bold]：{ck.actual}  （门槛：{ck.threshold}）")
    console.print(Panel("\n".join(lines), title=f"[{st_style}]模拟盘漂移与 Alpha 衰减监控 ({res.status})[/{st_style}]", border_style=border))
