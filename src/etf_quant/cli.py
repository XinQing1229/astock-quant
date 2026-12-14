"""独立 ETF 量化策略命令行入口 (`etf-quant`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.table import Table
import typer

from etf_quant.backtest import BacktestResult, evaluate_gates, run_backtest
from etf_quant.config import EtfStrategyConfig, load_etf_config
from etf_quant.data import load_etf_data_from_sqlite, splice_index_history
from etf_quant.experiments import (
    ExperimentRow,
    build_ablation_variants,
    build_stage0_variants,
    run_variants,
)
from etf_quant.paper import (
    apply_plan_fills,
    default_ledger_path,
    init_ledger,
    load_ledger,
    mark_to_market,
    plan_paper_rebalance,
    save_ledger,
    sync_corporate_actions,
)
from etf_quant.signal import LiveSignalPlan, generate_rebalance_plan

console = Console(width=145)
app = typer.Typer(
    help="ETF 轮动与大类资产配置独立量化策略 CLI (Core + Satellite)",
    no_args_is_help=True,
)
paper_app = typer.Typer(
    help="独立 ETF 模拟盘账本管理 (init / plan / fill / status / sync-dividends)",
    no_args_is_help=True,
)
app.add_typer(paper_app, name="paper")

# Default Caliber-B index splicing proxy map for pre-listing stress testing
DEFAULT_SPLICE_MAP: dict[str, str] = {
    "SH512100": "SH000852",  # 中证1000ETF <- 中证1000指数
    "SH511260": "SH511010",  # 十年国债ETF <- 国债ETF
}


def _all_pool_codes(cfg: EtfStrategyConfig) -> list[str]:
    codes = list(cfg.all_required_codes())
    for plist in cfg.pools.values():
        codes.extend(plist)
    codes.extend(
        [
            cfg.core.cn_hs300_code,
            cfg.core.cn_dividend_code,
            cfg.core.overseas_code,
            cfg.core.overseas_extra_code,
            cfg.core.gold_code,
            cfg.core.bond_code,
            cfg.satellite.bond_etf_code,
        ]
    )
    return list(dict.fromkeys(c for c in codes if c))


def _load_data(cfg: EtfStrategyConfig, use_splice: bool = False):
    data = load_etf_data_from_sqlite(
        cfg.meta.db_path,
        codes=_all_pool_codes(cfg),
        start_date=cfg.meta.start_date,
        end_date=cfg.meta.end_date,
    )
    if use_splice:
        data = splice_index_history(
            data,
            db_path=cfg.meta.db_path,
            splice_map=DEFAULT_SPLICE_MAP,
            annual_fee_drag=0.005,
        )
    return data


def _print_result_summary(res: BacktestResult, with_stress: bool = False, data=None) -> None:
    tbl = Table(title=f"回测绩效汇总 ({res.config.meta.name} {res.config.meta.version})")
    for col in ["区间", "起止日期", "年化收益", "年化波动", "Sharpe", "Sortino", "MaxDD", "Calmar", "单边换手", "胜率(年)", "最差年"]:
        tbl.add_column(col, justify="right" if col not in ("区间", "起止日期") else "left")

    for m in [res.full_metrics, res.is_metrics, res.oos_metrics, res.benchmark_metrics]:
        if m is None:
            continue
        tbl.add_row(
            m.label,
            f"{m.start_date} ~ {m.end_date}",
            f"{m.cagr:.2%}",
            f"{m.annual_vol:.2%}",
            f"{m.sharpe:.2f}",
            f"{m.sortino:.2f}",
            f"{m.max_drawdown:.2%}",
            f"{m.calmar:.2f}",
            f"{m.annual_turnover:.2f}x",
            f"{m.positive_year_ratio:.0%}",
            f"{m.worst_year_return:.2%}",
        )
    console.print(tbl)

    stress_res = None
    if with_stress and data is not None:
        stress_cfg = res.config.model_copy(deep=True)
        stress_cfg.execution.slippage_rate = max(0.0010, stress_cfg.execution.slippage_rate)
        stress_res = run_backtest(stress_cfg, data)

    gate = evaluate_gates(res, stress_result=stress_res)
    gt = Table(title=f"上线门禁检查 ({'PASS' if gate.passed else 'FAIL'})")
    gt.add_column("门禁项")
    gt.add_column("实测值", justify="right")
    gt.add_column("要求", justify="right")
    gt.add_column("状态", justify="center")
    for chk in gate.checks:
        gt.add_row(
            chk.name,
            chk.actual,
            chk.threshold,
            "[green]PASS[/green]" if chk.passed else "[red]FAIL[/red]",
        )
    console.print(gt)


def _print_experiment_rows(title: str, rows: list[ExperimentRow]) -> None:
    tbl = Table(title=title)
    for col in [
        "变体",
        "说明",
        "全期年化",
        "全期Sharpe",
        "全期MaxDD",
        "Calmar",
        "IS Sharpe",
        "OOS Sharpe",
        "OOS MaxDD",
        "换手",
        "门禁",
    ]:
        tbl.add_column(col, justify="left" if col in ("变体", "说明") else "right")

    for r in rows:
        fm = r.result.full_metrics
        ism = r.result.is_metrics
        oosm = r.result.oos_metrics
        tbl.add_row(
            r.variant_name,
            r.description,
            f"{fm.cagr:.2%}",
            f"{fm.sharpe:.2f}",
            f"{fm.max_drawdown:.2%}",
            f"{fm.calmar:.2f}",
            f"{ism.sharpe:.2f}" if ism else "-",
            f"{oosm.sharpe:.2f}" if oosm else "-",
            f"{oosm.max_drawdown:.2%}" if oosm else "-",
            f"{fm.annual_turnover:.1f}x",
            "[green]PASS[/green]" if r.gate.passed else "[yellow]FAIL[/yellow]",
        )
    console.print(tbl)


def _print_signal_plan(cfg: EtfStrategyConfig, plan: LiveSignalPlan) -> None:
    console.print(
        f"[bold]信号日:[/bold] {plan.signal_date} | [bold]总权益:[/bold] {plan.total_equity:,.2f} 元 | "
        f"[bold]配比:[/bold] Core {plan.core_alloc:.0%} / Sat {plan.satellite_alloc:.0%} | "
        f"[bold]波动缩放:[/bold] {plan.risk_scale:.2f}"
    )
    if plan.premium_events:
        for ev in plan.premium_events:
            console.print(f"[yellow]溢价风控:[/yellow] {ev}")

    tbl = Table(title="下一交易日净额调仓清单 (100 份整数手)")
    for col in ["代码", "名称", "方向", "当前股数", "变动股数", "目标股数", "参考价", "预估金额", "预估佣金", "目标权重", "溢价率", "说明"]:
        tbl.add_column(col, justify="left" if col in ("代码", "名称", "方向", "说明") else "right")

    for item in plan.orders:
        side_str = (
            "[red]SELL[/red]"
            if item.side == "SELL"
            else ("[green]BUY[/green]" if item.side == "BUY" else "[dim]HOLD[/dim]")
        )
        tbl.add_row(
            item.code,
            item.name,
            side_str,
            str(item.current_shares),
            f"{item.delta_shares:+d}",
            str(item.target_shares),
            f"{item.ref_price:.3f}",
            f"{item.est_amount:,.2f}",
            f"{item.est_commission:.2f}",
            f"{item.target_weight:.1%}",
            f"{item.premium_rate:.2%}" if item.premium_rate is not None else "-",
            item.note,
        )
    console.print(tbl)

    if plan.satellite_top_scores:
        st = Table(title=f"Satellite 综合打分榜 ({cfg.satellite.pool_name} / {cfg.satellite.score_method}+{cfg.satellite.volume_factor})")
        st.add_column("排名", justify="right")
        st.add_column("代码")
        st.add_column("名称")
        st.add_column("综合分", justify="right")
        for idx, (code, name, sc) in enumerate(plan.satellite_top_scores[:8], start=1):
            st.add_row(str(idx), code, name, f"{sc:.4f}")
        console.print(st)


@app.command()
def backtest(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    pool: Optional[str] = typer.Option(None, "--pool", help="覆盖 Satellite 池名"),
    freq: Optional[str] = typer.Option(None, "--freq", help="覆盖 Satellite 调仓频率"),
    exempt_min5: Optional[bool] = typer.Option(None, "--exempt-min5/--no-exempt-min5", help="是否免 5 元最低佣金"),
    splice: bool = typer.Option(False, "--splice", help="启用口径 B（上市前底层指数向后拼接压力测试）"),
    stress: bool = typer.Option(True, "--stress/--no-stress", help="是否同步跑 10bps 悲观滑点门禁"),
) -> None:
    """运行 aggressive 主线回测并输出全期 / IS / OOS 绩效与 8 项门禁结果。"""
    cfg = load_etf_config(config)
    if pool:
        cfg.satellite.pool_name = pool
    if freq:
        cfg.satellite.rebalance_freq = freq  # type: ignore[assignment]
    if exempt_min5 is not None:
        cfg.execution.exempt_min5 = exempt_min5

    data = _load_data(cfg, use_splice=splice)
    res = run_backtest(cfg, data)
    _print_result_summary(res, with_stress=stress, data=data)


@app.command()
def stage0(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
) -> None:
    """一键运行方案 Stage 0 基线对照 (Core / Satellite / Combined 50-50)。"""
    cfg = load_etf_config(config)
    data = _load_data(cfg, use_splice=False)
    rows = run_variants(cfg, data, build_stage0_variants(), with_stress_gate=True)
    _print_experiment_rows("Stage 0 三基线对照 (next_open + 万2.5不免5 + 4bps滑点)", rows)
    bm = rows[0].result.benchmark_metrics
    if bm:
        console.print(
            f"[dim]基准对照 {bm.label}: 年化 {bm.cagr:.2%} | Sharpe {bm.sharpe:.2f} | "
            f"MaxDD {bm.max_drawdown:.2%} | Calmar {bm.calmar:.2f}[/dim]"
        )


@app.command()
def experiment(
    exp_id: str = typer.Option(..., "--id", help="实验编号，如 E-06 / E-10 / E-12，或传 P0"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    stress: bool = typer.Option(False, "--stress", help="是否为每个变体加跑 10bps 滑点压力门禁"),
) -> None:
    """基于 aggressive 主线运行受控消融实验 (E-01 ~ E-12)。"""
    cfg = load_etf_config(config)
    data = _load_data(cfg, use_splice=False)
    ids = ["E-02", "E-04", "E-06", "E-07", "E-08"] if exp_id.upper() == "P0" else [exp_id.upper()]
    for eid in ids:
        variants = build_ablation_variants(eid)
        rows = run_variants(cfg, data, variants, with_stress_gate=stress)
        _print_experiment_rows(f"受控消融实验 {eid}", rows)


@app.command()
def signal(
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    positions_json: Optional[str] = typer.Option(None, "--positions", help='当前持仓 JSON，例如 \'{"SH510880": 4000}\''),
    cash: Optional[float] = typer.Option(None, "--cash", help="当前可用现金（默认读取配置初始资金）"),
    date: Optional[str] = typer.Option(None, "--date", help="指定信号计算日 YYYY-MM-DD（默认最新交易日）"),
) -> None:
    """基于最新收盘行情、1 亿流动性网关与 IOPV 溢价生成 aggressive 下一交易日调仓清单。"""
    cfg = load_etf_config(config)
    data = _load_data(cfg, use_splice=False)
    pos = json.loads(positions_json) if positions_json else {}
    plan = generate_rebalance_plan(cfg, data, current_positions=pos, cash=cash, signal_date=date)
    _print_signal_plan(cfg, plan)


# --- Independent Paper Ledger Subcommands (`etf-quant paper ...`) ---


@paper_app.command("init")
def paper_init(
    ledger: Path = typer.Option(default_ledger_path(), "--ledger", "-l", help="模拟盘账本 JSON 路径"),
    capital: float = typer.Option(100000.0, "--capital", help="初始本金（元）"),
    name: str = typer.Option("paper_etf_aggressive", "--name", help="模拟盘名称"),
    force: bool = typer.Option(False, "--force", help="若账本已存在则强制重置"),
) -> None:
    """初始化独立 aggressive ETF 模拟盘账本。"""
    ld = init_ledger(ledger, initial_capital=capital, account_name=name, overwrite=force)
    console.print(
        f"[green]已创建模拟盘账本[/green]: {ledger} | 名称={ld.account_name} | 策略={ld.strategy_name} | 初始本金={ld.initial_capital:,.2f} 元"
    )


@paper_app.command("plan")
def paper_plan(
    ledger: Path = typer.Option(default_ledger_path(), "--ledger", "-l", help="模拟盘账本 JSON 路径"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    date: Optional[str] = typer.Option(None, "--date", help="指定信号日 YYYY-MM-DD"),
    premium_json: Optional[str] = typer.Option(None, "--premium", help='手动传入实时溢价率覆盖 JSON，例如 \'{"SH513100": 0.085}\''),
) -> None:
    """读取模拟盘当前持仓，生成下一交易日净额调仓清单（自动先同步除权分红）。"""
    cfg = load_etf_config(config)
    ld = load_ledger(ledger)
    data = _load_data(cfg, use_splice=False)
    ca_ev = sync_corporate_actions(ld, data, up_to_date=date)
    for ev in ca_ev:
        console.print(f"[cyan]除权入账:[/cyan] {ev}")
    prem_ov = json.loads(premium_json) if premium_json else None
    plan = plan_paper_rebalance(ld, cfg, data, signal_date=date, premium_overrides=prem_ov)
    save_ledger(ld, ledger)
    _print_signal_plan(cfg, plan)


@paper_app.command("fill")
def paper_fill(
    ledger: Path = typer.Option(default_ledger_path(), "--ledger", "-l", help="模拟盘账本 JSON 路径"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    signal_date: Optional[str] = typer.Option(None, "--signal-date", help="信号计算日 YYYY-MM-DD"),
    fill_date: Optional[str] = typer.Option(None, "--fill-date", help="实际成交日 YYYY-MM-DD（默认下一交易日）"),
    prices_json: Optional[str] = typer.Option(None, "--prices", help='实际成交价 JSON，例如 \'{"SH510880": 3.415}\'；省略则按数据库 raw_open ± 滑点记账'),
    premium_json: Optional[str] = typer.Option(None, "--premium", help="信号日实时溢价率 JSON"),
) -> None:
    """执行调仓清单并记账至模拟盘，自动追踪佣金与滑点偏差 (bps)。"""
    cfg = load_etf_config(config)
    ld = load_ledger(ledger)
    data = _load_data(cfg, use_splice=False)
    sync_corporate_actions(ld, data, up_to_date=fill_date or signal_date)
    prem_ov = json.loads(premium_json) if premium_json else None
    plan = plan_paper_rebalance(ld, cfg, data, signal_date=signal_date, premium_overrides=prem_ov)
    px_map = json.loads(prices_json) if prices_json else None
    fills = apply_plan_fills(ld, cfg, plan, data, fill_date=fill_date, fill_prices=px_map)
    save_ledger(ld, ledger)

    if not fills:
        console.print("[dim]本次无须成交（所有标的均在死区/碎单门槛内）[/dim]")
        return

    tbl = Table(title=f"已记账成交明细 ({len(fills)} 笔)")
    for col in ["成交日", "代码", "名称", "方向", "股数", "参考价", "成交价", "成交额", "佣金", "滑点(bps)"]:
        tbl.add_column(col, justify="left" if col in ("成交日", "代码", "名称", "方向") else "right")
    for tr in fills:
        tbl.add_row(
            tr.trade_date,
            tr.code,
            tr.name,
            "[red]SELL[/red]" if tr.side == "SELL" else "[green]BUY[/green]",
            str(tr.shares),
            f"{tr.ref_price:.4f}",
            f"{tr.fill_price:.4f}",
            f"{tr.gross_amount:,.2f}",
            f"{tr.commission:.2f}",
            f"{tr.slippage_bps:+.1f}",
        )
    console.print(tbl)


@paper_app.command("status")
def paper_status(
    ledger: Path = typer.Option(default_ledger_path(), "--ledger", "-l", help="模拟盘账本 JSON 路径"),
    config: Optional[Path] = typer.Option(None, "--config", "-c", help="YAML 配置文件路径"),
    date: Optional[str] = typer.Option(None, "--date", help="估值日期 YYYY-MM-DD（默认最新交易日）"),
) -> None:
    """查看模拟盘最新持仓、市值、累计收益、最大回撤、总佣金与平均滑点偏差。"""
    cfg = load_etf_config(config)
    ld = load_ledger(ledger)
    data = _load_data(cfg, use_splice=False)
    ca_ev = sync_corporate_actions(ld, data, up_to_date=date)
    for ev in ca_ev:
        console.print(f"[cyan]除权入账:[/cyan] {ev}")
    pt = mark_to_market(ld, data, as_of_date=date)
    save_ledger(ld, ledger)

    max_dd = max((x.drawdown for x in ld.nav_history), default=0.0)
    console.print(
        f"[bold]{ld.account_name}[/bold] (策略={ld.strategy_name}) | 估值日={pt.trade_date} | "
        f"总权益={pt.total_equity:,.2f} 元 | 现金={pt.cash:,.2f} 元 ({pt.cash/pt.total_equity:.1%}) | "
        f"累计收益={pt.cum_return:+.2%} | 当前回撤={pt.drawdown:.2%} | 历史最大回撤={max_dd:.2%}"
    )
    console.print(
        f"[dim]累计成交={len(ld.trades)} 笔 | 累计佣金={ld.total_commission():.2f} 元 | "
        f"平均滑点偏差={ld.avg_slippage_bps():+.1f} bps[/dim]"
    )

    if ld.positions:
        idx = data.dates.index(pt.trade_date)
        tbl = Table(title="当前模拟盘持仓明细")
        for col in ["代码", "名称", "持仓股数", "成本价", "最新价", "市值", "权重", "浮动盈亏"]:
            tbl.add_column(col, justify="left" if col in ("代码", "名称") else "right")
        for code, sh in sorted(ld.positions.items()):
            ser = data.raw_close[code].iloc[: idx + 1].dropna()
            px = float(ser.iloc[-1]) if len(ser) else 0.0
            cost = ld.avg_cost.get(code, px)
            mv = sh * px
            pnl = (px / cost - 1.0) if cost > 0 else 0.0
            tbl.add_row(
                code,
                cfg.instrument_name(code),
                str(sh),
                f"{cost:.4f}",
                f"{px:.4f}",
                f"{mv:,.2f}",
                f"{mv/pt.total_equity:.1%}",
                f"{pnl:+.2%}",
            )
        console.print(tbl)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
