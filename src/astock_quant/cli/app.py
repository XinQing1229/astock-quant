"""CLI 根入口：创建 Typer 应用与子命令组，并挂载各领域命令模块。"""

from __future__ import annotations

import typer
from rich.console import Console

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


def _get_service(
    use_draft: bool = False,
    strategy_key: str | None = None,
) -> QuantService:
    from astock_quant.config import load_infra_config
    from astock_quant.storage.db import QuantDB
    from astock_quant.storage.releases import ReleaseRepository

    infra = load_infra_config()
    db = QuantDB(
        infra.resolve_db_path(),
        busy_timeout_ms=infra.database.busy_timeout_ms,
        synchronous=infra.database.synchronous,
    )
    eff_sk: str | None = None
    if strategy_key and ReleaseRepository(db).has_strategy(strategy_key):
        eff_sk = strategy_key
    if use_draft:
        return QuantService.for_draft(db=db, infra_config=infra, strategy_key=eff_sk)
    return QuantService.for_release(db=db, infra_config=infra, strategy_key=eff_sk)


# Register domain command modules onto the Typer apps above.
from astock_quant.cli import (  # noqa: E402, F401
    decision as _decision_cmds,
    ledger as _ledger_cmds,
    ops as _ops_cmds,
    research as _research_cmds,
    watchlist as _watchlist_cmds,
)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
