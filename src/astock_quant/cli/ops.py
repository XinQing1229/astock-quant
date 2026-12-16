"""CLI 数据质量巡检、备份恢复、数据库维护与日常运维自检命令。"""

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

from astock_quant.cli.app import console, data_app, ops_app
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
    accounts: Optional[str] = typer.Option(None, "--accounts", help="逗号分隔模拟盘账本，留空默认全部活跃模拟盘"),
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


@ops_app.command("sync-etf-ca")
def ops_sync_etf_ca(
    codes: Optional[str] = typer.Option(None, "--codes", help="逗号分隔 ETF 代码（留空默认活跃持仓与 ETF 池）"),
    prune_noisy_inferred: bool = typer.Option(False, "--prune-noisy-inferred", help="清理低置信度(<0.5%)或与官方冲突的 ETF inferred 伪分红"),
    dry_run: bool = typer.Option(False, "--dry-run", help="仅预检打印将被清理的噪声记录，不修改数据库"),
) -> None:
    """同步 ETF 官方除权除息并可选清理 inferred 伪分红噪声。"""
    from astock_quant.data.corporate_actions import sync_etf_corporate_actions_to_db
    from astock_quant.data.symbol import detect_asset_type, normalize_code
    from astock_quant.models import AssetType

    service = _get_service()
    if codes:
        target_codes = [normalize_code(c.strip()) for c in codes.split(",") if c.strip()]
    else:
        held = list(service.db.list_all_held_codes())
        wl = [it.code for it in service.db.list_watchlist()]
        target_codes = sorted({c for c in [*held, *wl] if detect_asset_type(c) == AssetType.ETF})

    synced = 0 if dry_run else sync_etf_corporate_actions_to_db(service.db, target_codes)
    pruned = 0
    if prune_noisy_inferred and target_codes:
        with service.db._read_conn() as conn:
            placeholders = ",".join("?" for _ in target_codes)
            rows = conn.execute(
                f"""
                SELECT ca.code, ca.ex_date, ca.cash_dividend_per_share,
                       (SELECT raw_close FROM daily_bars b
                        WHERE b.code = ca.code AND b.trade_date < ca.ex_date
                        ORDER BY b.trade_date DESC LIMIT 1) AS prev_close
                FROM corporate_actions ca
                WHERE ca.source = 'inferred' AND ca.bonus_shares_ratio <= 0.0
                  AND ca.code IN ({placeholders})
                """,
                target_codes,
            ).fetchall()
        noisy = [
            (str(r["code"]), str(r["ex_date"]))
            for r in rows
            if r["prev_close"] and float(r["prev_close"]) > 0
            and float(r["cash_dividend_per_share"]) / float(r["prev_close"]) < 0.005
        ]
        if dry_run:
            console.print(f"[yellow]Dry-Run 预检：发现 {len(noisy)} 条 ETF 低置信度 inferred 噪声记录[/yellow]")
        elif noisy:
            with service.db.transaction() as conn:
                conn.executemany(
                    "DELETE FROM corporate_actions WHERE code = ? AND ex_date = ? AND source = 'inferred'",
                    noisy,
                )
            pruned = len(noisy)
    console.print(f"ETF 除权同步完成：目标 {len(target_codes)} 只，写入 {synced} 条官方记录，清理噪声 {pruned} 条。")


@ops_app.command("import-etf-premium")
def ops_import_etf_premium(
    csv_path: str = typer.Option(..., "--csv", help="CSV 文件路径，需含 code,trade_date,premium_rate（可选 close_price,iopv,quote_time）"),
) -> None:
    """导入历史 ETF 折溢价率 CSV 到永久表 daily_etf_premium（source='nav_backfill'）。"""
    import csv
    from pathlib import Path
    from astock_quant.data.symbol import normalize_code

    path = Path(csv_path)
    if not path.is_file():
        console.print(f"[red]文件不存在：{path}[/red]")
        raise typer.Exit(code=1)

    service = _get_service()
    rows: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        for rec in csv.DictReader(f):
            code = normalize_code(str(rec.get("code") or "").strip())
            td = str(rec.get("trade_date") or "").strip()[:10]
            prem_raw = rec.get("premium_rate")
            if not code or not td or prem_raw in (None, ""):
                continue
            rows.append(
                {
                    "code": code,
                    "trade_date": td,
                    "close_price": float(rec["close_price"]) if rec.get("close_price") not in (None, "") else None,
                    "iopv": float(rec["iopv"]) if rec.get("iopv") not in (None, "") else None,
                    "premium_rate": float(prem_raw),
                    "quote_time": str(rec.get("quote_time") or "15:00:00"),
                    "source": "nav_backfill",
                }
            )
    written = service.db.upsert_daily_etf_premium(rows)
    console.print(f"历史 ETF 溢价导入完成：共写入 {written} 条至 daily_etf_premium。")


@ops_app.command("sync-etf-orthogonal")
def ops_sync_etf_orthogonal(
    codes: str = typer.Option(
        "",
        "--codes",
        help="逗号分隔 ETF 代码（留空自动读取 config/etf_strategy.yaml 全部池内标的）",
    ),
    nav_premium: bool = typer.Option(True, "--nav-premium/--no-nav-premium", help="同步历史官方 NAV 反推折溢价率至 daily_etf_premium"),
    shares: bool = typer.Option(True, "--shares/--no-shares", help="同步交易所 ETF 每日份额与净申赎流至 daily_etf_shares"),
    qvix: bool = typer.Option(True, "--qvix/--no-qvix", help="同步 ETF/指数期权隐含波动率 QVIX 至 daily_etf_iv"),
    share_days: int = typer.Option(1, "--share-days", min=1, max=30, help="上交所份额向前拉取最近 N 个交易日（深交所接口仅返回最新快照）"),
) -> None:
    """一键同步 ETF 非 OHLCV 正交研究数据（历史 NAV 折溢价 / 每日份额净申赎 / 期权 QVIX）。"""
    from astock_quant.data.etf_orthogonal import sync_etf_orthogonal_data
    from astock_quant.data.symbol import normalize_code
    from etf_quant.config import load_etf_config
    from etf_quant.data import collect_all_pool_codes

    service = _get_service()
    if codes.strip():
        target_codes = [normalize_code(c.strip()) for c in codes.split(",") if c.strip()]
    else:
        etf_cfg = load_etf_config()
        target_codes = collect_all_pool_codes(etf_cfg)

    latest_td: str | None = None
    share_date_list: list[str] | None = None
    with service.db._read_conn() as conn:
        td_rows = conn.execute(
            "SELECT DISTINCT trade_date FROM daily_bars ORDER BY trade_date DESC LIMIT ?",
            (int(share_days),),
        ).fetchall()
    if td_rows:
        latest_td = str(td_rows[0]["trade_date"])
        if share_days > 1:
            share_date_list = [str(r["trade_date"]) for r in reversed(td_rows)]

    summary = sync_etf_orthogonal_data(
        service.db,
        target_codes,
        sync_nav_premium=nav_premium,
        sync_shares=shares,
        sync_qvix=qvix,
        share_dates=share_date_list,
        latest_trade_date=latest_td,
    )
    console.print(
        f"ETF 正交数据同步完成（标的 {len(target_codes)} 只）："
        f"NAV折溢价={summary.nav_premium_written} 条，"
        f"每日份额={summary.shares_written} 条，"
        f"期权QVIX={summary.iv_written} 条。"
    )
    if summary.errors:
        console.print(f"[yellow]部分采集告警（{len(summary.errors)} 条）：[/yellow]")
        for err in summary.errors[:10]:
            console.print(f"  - {err}")
