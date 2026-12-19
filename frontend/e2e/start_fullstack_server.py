"""Seed an isolated temporary SQLite DB and start the real FastAPI + SPA server for full-stack Playwright E2E."""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path

import uvicorn

from astock_quant.config import FeeConfig, load_infra_config
from astock_quant.core.time_utils import now_cn_iso
from astock_quant.jobs.worker import JobWorker
from astock_quant.models import (
    AssetType,
    DailyBar,
    DecisionReport,
    DrawdownGuardState,
    FactorBreakdown,
    MarketRegime,
    OrderPlan,
    OrderSide,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.releases import ReleaseRepository
from astock_quant.web_server.app import create_app


def _seed_fullstack_db(db_path: Path) -> None:
    infra = load_infra_config()
    db = QuantDB(db_path)

    # Seed 160 recent weekdays ending at the latest weekday <= today so the
    # front-desk freshness check treats the snapshot as up-to-date and never
    # triggers live external network preclose_refresh jobs during offline E2E.
    trading_days: list[str] = []
    cur = date.today()
    while len(trading_days) < 160:
        if cur.weekday() < 5:
            trading_days.append(cur.isoformat())
        cur -= timedelta(days=1)
    trading_days.reverse()
    db.upsert_trading_calendar(trading_days)
    last_date = trading_days[-1]

    symbols = [
        ("SH000300", "沪深300", AssetType.INDEX, 3600.0, 0.0004),
        ("SH601318", "中国平安", AssetType.STOCK, 48.0, 0.0005),
        ("SH600519", "贵州茅台", AssetType.STOCK, 1500.0, 0.0006),
        ("SH510300", "沪深300ETF", AssetType.ETF, 3.9, 0.0004),
    ]
    wl_items: list[WatchlistItem] = []
    last_prices: dict[str, float] = {}
    for code, name, atype, base_px, drift in symbols:
        bars: list[DailyBar] = []
        px = base_px
        for idx, td in enumerate(trading_days):
            osc = 0.006 * ((idx % 5) - 2) / 2.0
            o = round(px * (1.0 + osc * 0.25), 4)
            c = round(px * (1.0 + drift + osc), 4)
            h = round(max(o, c) * 1.01, 4)
            l = round(min(o, c) * 0.99, 4)
            bars.append(
                DailyBar(
                    code=code,
                    trade_date=td,
                    raw_open=o,
                    raw_high=h,
                    raw_low=l,
                    raw_close=c,
                    adj_open=o,
                    adj_high=h,
                    adj_low=l,
                    adj_close=c,
                    adj_factor=1.0,
                    volume=120000.0 + idx * 300.0,
                    amount=c * (120000.0 + idx * 300.0) * 100.0,
                    turnover_rate=1.4,
                    source="synthetic_e2e",
                )
            )
            px = c
        db.upsert_bars(bars)
        last_prices[code] = px
        if atype != AssetType.INDEX:
            item = WatchlistItem(
                code=code,
                name=name,
                asset_type=atype,
                limit_pct=0.10,
                use_market_regime=True,
                enabled=True,
            )
            db.upsert_watchlist(item)
            wl_items.append(item)

    fees = FeeConfig()
    db.ensure_account("paper", label="模拟盘", initial_capital=200000.0, fees=fees)

    repo = ReleaseRepository(db)
    repo.bootstrap_initial_release()
    draft = repo.get_draft()
    saved_draft = repo.save_draft(
        draft.model_copy(
            update={"resolved_universe_json": [it.model_dump(mode="json") for it in wl_items]}
        ),
        expected_revision=draft.revision,
    )
    active_rel = repo.publish_draft(note="E2E 初始基线", expected_revision=saved_draft.revision)

    # Create a real pending draft diff (max_positions + 1) so Admin Release Center can publish v2
    d2 = repo.get_draft()
    strat = dict(d2.strategy_json or {})
    strat["max_positions"] = int(strat.get("max_positions", 8)) + 1
    repo.save_draft(d2.model_copy(update={"strategy_json": strat}), expected_revision=d2.revision)

    # Seed real preclose DecisionReport + order_confirmations for paper account
    svc = QuantService.for_release(db, infra, release_id=active_rel.release_id)
    pingan_px = round(last_prices["SH601318"], 2)
    acct = "paper"
    summary = svc._compute_in_memory_summary(acct, last_date, last_prices)
    order = OrderPlan(
        code="SH601318",
        name="中国平安",
        asset_type=AssetType.STOCK,
        action=SignalAction.BUY,
        side=OrderSide.BUY,
        score=89.2,
        current_shares=0,
        available_shares=0,
        target_shares=300,
        delta_shares=300,
        ref_price=pingan_px,
        est_gross_amount=round(300 * pingan_px, 2),
        est_fee=5.0,
        est_net_cash=-round(300 * pingan_px + 5.0, 2),
        current_weight=0.0,
        target_weight=0.10,
        executable=True,
        reasons=["E2E 全栈测试买入信号"],
        suggested_limit_price=round(pingan_px + 0.05, 2),
        limit_price_note="盘口参考限价",
    )
    sig = SignalResult(
        code="SH601318",
        name="中国平安",
        asset_type=AssetType.STOCK,
        trade_date=last_date,
        mode="preclose",
        price=pingan_px,
        prev_close=round(pingan_px * 0.995, 2),
        change_pct=0.005,
        action=SignalAction.BUY,
        score=89.2,
        breakdown=FactorBreakdown(
            total_score=89.2,
            component_scores={"trend": 89.2},
            component_labels={"trend": "趋势质量"},
            raw_signal=1.5,
            reasons=["E2E 信号"],
            metrics={},
        ),
        risk=RiskEvaluation(
            pretrade_blocked=False,
            can_buy_today=True,
            can_sell_today=True,
            block_reasons=[],
            warnings=[],
        ),
        atr_raw=1.2,
        use_market_regime=True,
        benchmark_code="SH000300",
        scoring_mode="alpha_static_pit",
        is_intraday_preview=False,
    )
    rep = DecisionReport(
        account=acct,
        mode="preclose",
        profile_name="balanced",
        state_fingerprint=svc.compute_decision_fingerprint(acct, "balanced", as_of_date=last_date),
        release_id=active_rel.release_id,
        version_tag=active_rel.version_tag,
        content_hash=active_rel.content_hash,
        as_of_date=last_date,
        generated_at=now_cn_iso(),
        is_intraday_preview=False,
        regime=RegimeStatus(
            trade_date=last_date,
            benchmark_code="SH000300",
            regime=MarketRegime.BULL,
            close=round(last_prices["SH000300"], 2),
            ma20=round(last_prices["SH000300"] * 0.99, 2),
            ma60=round(last_prices["SH000300"] * 0.97, 2),
            ret_10d=0.02,
            ret_20d=0.04,
            max_total_exposure=0.90,
            buy_threshold=65.0,
            summary="BULL 偏多",
            is_rebalance_day=True,
        ),
        drawdown_guard=DrawdownGuardState(
            active_level="NORMAL",
            peak_equity=summary.total_equity,
            current_equity=summary.total_equity,
            current_drawdown=0.0,
            peak_unit_nav=1.0,
            current_unit_nav=1.0,
            base_profile="balanced",
            effective_profile="balanced",
            halt_new_buys=False,
        ),
        summary=summary,
        signals=[sig],
        orders=[order],
        is_rebalance_day=True,
        notes=["E2E 全栈测试预置决策快照"],
    )
    with db.transaction():
        db.save_signal_report(
            acct,
            last_date,
            "preclose",
            rep.model_dump(),
            profile_name="balanced",
            release_id=active_rel.release_id,
        )
        svc._sync_preclose_order_confirmations(
            account=acct,
            trade_date=last_date,
            release_id=active_rel.release_id,
            orders=[order],
        )
    db.close()


def main() -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="astock_fullstack_e2e_"))
    atexit.register(lambda: shutil.rmtree(tmp_dir, ignore_errors=True))

    db_path = tmp_dir / "quant.db"
    ops_db_path = tmp_dir / "ops.db"
    _seed_fullstack_db(db_path)

    worker = JobWorker(
        ops_db_path=ops_db_path,
        db_path=db_path,
        use_subprocess_for_cpu=False,
    )
    worker_thread = threading.Thread(
        target=worker.run_forever,
        kwargs={"poll_interval": 0.25},
        name="e2e-job-worker",
        daemon=True,
    )
    worker_thread.start()

    port = int(os.environ.get("ASTOCK_E2E_PORT", "18473"))
    project_root = Path(__file__).resolve().parents[2]
    app = create_app(
        db_path=db_path,
        ops_db_path=ops_db_path,
        frontend_dist_dir=project_root / "frontend" / "dist",
    )
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
