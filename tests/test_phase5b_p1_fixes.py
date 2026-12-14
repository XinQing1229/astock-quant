from __future__ import annotations

import ast
import logging
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
import pytest
from pydantic import ValidationError

from astock_quant.backtest.metrics import compute_backtest_metrics, compute_risk_attribution
from astock_quant.config import AppConfig, NotifyConfig, load_config, save_user_config
from astock_quant.data.universe import audit_pit_snapshot_coverage
from astock_quant.core.logging_config import resolve_log_level, setup_logging
from astock_quant.models import (
    AccountSummary,
    AssetType,
    CorporateAction,
    DailyBar,
    FactorBreakdown,
    MarketRegime,
    OrderSide,
    Position,
    RealtimeQuote,
    RegimeStatus,
    RiskEvaluation,
    RiskEventRecord,
    SecurityStatusRecord,
    SignalAction,
    SignalResult,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.notify.webhook import build_webhook_payload, send_webhook
from astock_quant.portfolio.allocator import _position_pnl_pct
from astock_quant.portfolio.conditional_orders import (
    build_conditional_orders,
    export_conditional_orders_markdown,
)
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.portfolio.risk_model import evaluate_drawdown_guard
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.strategy.bootstrap import bootstrap_strategies
from astock_quant.core.limit_price import (
    compute_suggested_limit_price,
    is_closing_call_auction_window,
)
from astock_quant.strategy.pipeline import DecisionPipeline
from astock_quant.core.time_utils import CN_TZ, now_cn, now_cn_iso, today_cn_str

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars(code: str, dates: list[str], closes: list[float]) -> list[DailyBar]:
    bars: list[DailyBar] = []
    for d, c in zip(dates, closes):
        o = round(c * 0.995, 4)
        h = round(c * 1.01, 4)
        lo = round(c * 0.99, 4)
        cl = round(c, 4)
        bars.append(
            DailyBar(
                code=code,
                trade_date=d,
                raw_open=o,
                raw_high=h,
                raw_low=lo,
                raw_close=cl,
                adj_open=o,
                adj_high=h,
                adj_low=lo,
                adj_close=cl,
                adj_factor=1.0,
                volume=1_000_000.0,
                amount=round(c * 1_000_000.0, 2),
                turnover_rate=1.2,
                pct_chg=0.5,
            )
        )
    return bars


# ============================================================
# [R1-1] 数据层 PIT 最小闭环与全收益基准口径
# ============================================================


def test_r1_1_schema_v7_security_status_float_mv_and_tr_benchmark_gap(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "r1_1.db")
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION
    assert LATEST_SCHEMA_VERSION >= 7

    # 1. security_status_history CRUD & point-in-time query
    db.upsert_security_status_history(
        [
            SecurityStatusRecord(
                code="SH600001",
                status_type="ST",
                effective_from="2024-05-01",
                effective_to="2024-09-01",
                source="akshare",
                detail="披星戴帽",
            ),
            SecurityStatusRecord(
                code="SH600001",
                status_type="NORMAL",
                effective_from="2024-09-02",
                source="akshare",
                detail="摘帽",
            ),
        ]
    )
    st_mid = db.get_security_status_as_of("SH600001", "2024-06-15")
    assert st_mid is not None and st_mid.status_type == "ST"
    st_after = db.get_security_status_as_of("SH600001", "2024-10-01")
    assert st_after is not None and st_after.status_type == "NORMAL"
    assert "security_status_history" in db.get_table_stats()

    # 2. universe_snapshots float_mv_status distinguishes data_missing
    db.upsert_universe_snapshots(
        [
            UniverseSnapshotRow(
                as_of_date="2025-01-02",
                universe_name="CSI300",
                code="SH600519",
                name="贵州茅台",
                float_mv=2_000_000_000_000.0,
                float_mv_status="ok",
            ),
            UniverseSnapshotRow(
                as_of_date="2025-01-02",
                universe_name="CSI300",
                code="SZ000001",
                name="平安银行",
                float_mv=0.0,
                float_mv_status="data_missing",
            ),
        ]
    )
    cov = audit_pit_snapshot_coverage(db, start_date="2025-01-01", end_date="2025-02-01")
    assert cov["total_float_mv_missing_rows"] == 1
    assert cov["float_mv_missing_ratio"] == pytest.approx(0.5)

    # 3. BacktestMetrics explicitly discloses price_return vs estimated total_return gap
    dates = _biz_dates(date(2024, 1, 2), 252)
    eq_curve = [
        {
            "trade_date": d,
            "equity": 100_000.0 * (1.0 + 0.12 * i / 251.0),
            "position_ratio": 0.8,
        }
        for i, d in enumerate(dates)
    ]
    m = compute_backtest_metrics(
        eq_curve,
        [],
        initial_capital=100_000.0,
        benchmark_return=0.08,
        benchmark_return_type="price_return",
        estimated_annual_dividend_yield=0.025,
    )
    assert m.benchmark_return_type == "price_return"
    assert m.price_excess_return == pytest.approx(m.excess_return)
    assert m.estimated_dividend_gap > 0.015
    assert m.estimated_tr_excess_return < m.price_excess_return


# ============================================================
# [R1-2] 组合与回测风控细节修复
# ============================================================


def test_r1_2_drawdown_guard_halted_to_downgraded_preserves_probation() -> None:
    cfg = load_config()
    cfg.strategy.enable_drawdown_guard = True
    cfg.strategy.drawdown_warn_pct = 0.08
    cfg.strategy.drawdown_halt_pct = 0.15
    cfg.strategy.drawdown_recover_pct = 0.05

    # Previously HALTED (dd was 16%), now recovered to 10% (still >= drawdown_recover_pct 5%)
    st = evaluate_drawdown_guard(
        current_equity=90_000.0,
        peak_equity=100_000.0,
        base_profile_name="aggressive",
        prev_level="HALTED",
        config=cfg,
        halted_days=10,
        probation_anchor_drawdown=0.16,
    )
    assert st.active_level == "DOWNGRADED"
    assert st.effective_profile == "defensive"
    assert st.probation_anchor_drawdown is not None
    assert st.probation_anchor_drawdown >= 0.10


def test_r1_2_allocator_position_pnl_uses_realtime_ref_price() -> None:
    pos = Position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        total_shares=100,
        available_shares=100,
        avg_cost=100.0,
        last_price=105.0,
        entry_date="2025-01-02",
        unrealized_pnl_pct=0.05,  # stale snapshot value
    )
    # Real-time ref_price jumped to 120.0 -> +20% instead of stale +5%
    assert _position_pnl_pct(pos, 120.0) == pytest.approx(0.20)
    # Real-time ref_price dropped to 90.0 -> -10%
    assert _position_pnl_pct(pos, 90.0) == pytest.approx(-0.10)


def test_r1_2_daily_pnl_breakdown_accounts_for_dividend_cash(tmp_path: Path) -> None:
    cfg = load_config()
    db = QuantDB(tmp_path / "div_pnl.db")
    ledger = LedgerManager(db, cfg)
    dates = _biz_dates(date(2025, 1, 2), 5)
    # Buy 1000 shares at 10.0 on day 0
    ledger.record_trade(
        "paper", dates[0], "SH600519", "贵州茅台", AssetType.STOCK, OrderSide.BUY, 1000, 10.0
    )
    # Apply 1.0 RMB/share cash dividend on day 2 (adds 1000.0 cash)
    ca = CorporateAction(
        code="SH600519",
        ex_date=dates[2],
        cash_dividend_per_share=1.0,
        source="manual",
    )
    db.upsert_corporate_actions([ca])
    ledger.apply_corporate_action(
        "paper", "SH600519", cash_dividend_per_share=1.0, trade_date=dates[2]
    )

    # Record prev NAV on day 1 before ex-date
    prev_summary = ledger.get_account_summary("paper", {"SH600519": 10.0})
    db.upsert_nav(
        account="paper",
        trade_date=dates[1],
        cash=prev_summary.cash - 1000.0,
        market_value=prev_summary.market_value,
        total_equity=prev_summary.total_equity - 1000.0,
        shares=prev_summary.total_shares,
        unit_nav=1.0,
    )
    dp = ledger.compute_daily_pnl_breakdown(
        "paper",
        dates[2],
        latest_prices={"SH600519": 9.0},
        prev_prices={"SH600519": 10.0},
        benchmark_return=0.0,
        benchmark_code="SH000300",
    )
    assert dp.dividend_cash_today == pytest.approx(1000.0)
    assert abs(dp.residual_pnl) < 1e-3


def test_r1_2_conditional_orders_watch_buy_deducts_budget() -> None:
    cfg = load_config()
    profile = cfg.active_risk_profile
    summary = AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=100_000.0,
        cash=20_000.0,
        market_value=80_000.0,
        total_equity=100_000.0,
        position_ratio=0.80,
        total_pnl=0.0,
        total_pnl_pct=0.0,
    )
    regime = RegimeStatus(
        benchmark_code="SH000300",
        trade_date="2025-02-10",
        close=3600.0,
        ma20=3500.0,
        ma60=3400.0,
        ret_10d=0.02,
        ret_20d=0.05,
        regime=MarketRegime.BULL,
        max_total_exposure=0.90,
        buy_threshold=60.0,
        summary="多头顺势",
    )
    sigs = [
        SignalResult(
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            trade_date="2025-02-10",
            mode="review",
            price=10.0,
            prev_close=10.0,
            change_pct=0.0,
            score=80.0,
            action=SignalAction.WAIT,
            breakdown=FactorBreakdown(total_score=80.0),
            risk=RiskEvaluation(),
            atr_raw=0.25,
            next_buy_trigger_price=10.5,
        ),
        SignalResult(
            code="SZ000858",
            name="五粮液",
            asset_type=AssetType.STOCK,
            trade_date="2025-02-10",
            mode="review",
            price=10.0,
            prev_close=10.0,
            change_pct=0.0,
            score=79.0,
            action=SignalAction.WAIT,
            breakdown=FactorBreakdown(total_score=79.0),
            risk=RiskEvaluation(),
            atr_raw=0.25,
            next_buy_trigger_price=10.5,
        ),
    ]
    specs = build_conditional_orders(
        signals=sigs,
        summary=summary,
        orders=[],
        config=cfg,
        as_of_date="2025-02-10",
        regime=regime,
        profile=profile,
    )
    watch_buys = [s for s in specs if s.order_kind == "WATCH_BUY"]
    total_watch_notional = sum(s.shares * s.limit_price for s in watch_buys)
    # Remaining exposure budget is 100k * 0.90 - 80k = 10k, so total watch_buys must NOT exceed 10k!
    assert total_watch_notional <= 10_000.0 + 1e-6
    md = export_conditional_orders_markdown(specs, as_of_date="2025-02-10")
    assert "可用资金与目标仓位上限" in md


def test_r1_2_risk_attribution_excludes_short_tail_window() -> None:
    dates = _biz_dates(date(2025, 1, 2), 10)
    # Close is flat at 10.0, except last bar spikes to 20.0
    closes = [10.0] * 9 + [20.0]
    bars = {"SH600519": pd.DataFrame({"trade_date": dates, "adj_close": closes})}
    # Two trigger events: index 0 has full 5d horizon (0% return); index 8 has only 1d tail (+100% if wrongly included)
    events = [
        RiskEventRecord(
            trade_date=dates[0],
            code="SH600519",
            rule_name="hard_stop",
            action_taken="SELL",
            ref_price=10.0,
        ),
        RiskEventRecord(
            trade_date=dates[8],
            code="SH600519",
            rule_name="hard_stop",
            action_taken="SELL",
            ref_price=10.0,
        ),
    ]
    attr = compute_risk_attribution(events, bars, calendar=dates, horizon_days=5)
    assert attr.total_events == 2
    hs = next(r for r in attr.rules if r.rule_name == "hard_stop")
    # Only the first event has a full 5-day forward window; the tail event at index 8 must be excluded
    assert hs.evaluated_count == 1
    assert hs.missed_gain_amount == pytest.approx(0.0)


# ============================================================
# [R1-3] 策略层编排收敛、消环与工具去重
# ============================================================


def test_r1_3_config_no_strategy_import_and_zero_duplicate_utils() -> None:
    # 1. config.py must not import astock_quant.strategy
    cfg_src = (PROJECT_ROOT / "src/astock_quant/config.py").read_text(encoding="utf-8")
    tree = ast.parse(cfg_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("astock_quant.strategy"), f"Circular import: {node.module}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("astock_quant.strategy"), f"Circular import: {alias.name}"

    # 2. No local def _safe_float / _parse_iso_date / _round_to_tick in refactored modules
    target_files = [
        "src/astock_quant/backtest/engine.py",
        "src/astock_quant/data/providers.py",
        "src/astock_quant/strategy/regime.py",
        "src/astock_quant/strategy/scorer.py",
        "src/astock_quant/strategy/pretrade_gate.py",
        "src/astock_quant/portfolio/conditional_orders.py",
        "src/astock_quant/strategy/risk.py",
    ]
    forbidden_defs = {"_safe_float", "_parse_iso_date", "_round_to_tick"}
    for rel in target_files:
        mod_tree = ast.parse((PROJECT_ROOT / rel).read_text(encoding="utf-8"))
        local_funcs = {n.name for n in mod_tree.body if isinstance(n, ast.FunctionDef)}
        overlap = local_funcs & forbidden_defs
        assert not overlap, f"{rel} still defines duplicate helpers: {overlap}"

    # 3. FactorBreakdown single-track on component_scores (default neutral 50.0 when absent)
    bd = FactorBreakdown(component_scores={"trend_quality": 77.5, "pullback_control": 61.0}, total_score=70.0)
    assert bd.trend_quality_score == 77.5
    assert bd.pullback_score == 61.0
    assert bd.tail_stability_score == 50.0

    # 4. bootstrap_strategies, DecisionPipeline, strategy/execution
    loaded = bootstrap_strategies()
    assert "alpha_static_pit" in loaded
    assert hasattr(DecisionPipeline, "evaluate_regime")
    assert is_closing_call_auction_window("SH600519", "14:58:00") is True
    q = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2025-02-10",
        price=10.0,
        open=9.98,
        high=10.05,
        low=9.95,
        prev_close=10.0,
        limit_up=11.0,
        limit_down=9.0,
        volume=100_000.0,
        amount=1_000_000.0,
        bid1_price=9.99,
        ask1_price=10.01,
        quote_time="14:35:00",
    )
    lim, _, _ = compute_suggested_limit_price(OrderSide.BUY, q, 10.0, AssetType.STOCK, 0.10)
    assert lim is not None and lim >= 10.01


# ============================================================
# [R1-4] 全局日志基础设施与 Webhook 告警加固
# ============================================================


def test_r1_4_logging_and_webhook_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTOCK_LOG_LEVEL", "WARNING")
    assert resolve_log_level() == logging.WARNING
    assert resolve_log_level(verbose=True) == logging.DEBUG

    log_file = tmp_path / "logs" / "astock.log"
    setup_logging(log_file=log_file, force=True, level="INFO")
    logging.getLogger("astock_quant.test_r1_4").info("r1_4_log_probe")
    for h in logging.getLogger().handlers:
        h.flush()
    assert log_file.exists()
    assert "r1_4_log_probe" in log_file.read_text(encoding="utf-8")

    # WeCom UTF-8 4096-byte truncation
    long_cn = "量化决策测试内容" * 400  # > 9000 UTF-8 bytes
    wecom_payload = build_webhook_payload("wecom", "测试标题", long_cn)
    wecom_bytes = wecom_payload["markdown"]["content"].encode("utf-8")
    assert len(wecom_bytes) <= 4096
    assert "已截断" in wecom_payload["markdown"]["content"]

    # Feishu character truncation
    feishu_payload = build_webhook_payload("feishu", "测试标题", "A" * 20_000)
    assert len(feishu_payload["card"]["elements"][0]["content"]) <= 16_000

    # Exponential backoff retry: 502 -> 502 -> 200 succeeds
    calls = {"n": 0}

    def _fake_post(url: str, json: dict, timeout: float) -> httpx.Response:
        calls["n"] += 1
        req = httpx.Request("POST", url)
        if calls["n"] < 3:
            return httpx.Response(502, request=req, json={"errcode": 502})
        return httpx.Response(200, request=req, json={"errcode": 0, "errmsg": "ok"})

    cfg = NotifyConfig(enabled=True, provider="wecom", webhook_url="https://example.invalid/hook")
    with patch("astock_quant.notify.webhook.httpx.post", side_effect=_fake_post), patch(
        "astock_quant.notify.webhook.time.sleep"
    ) as mock_sleep:
        ok, msg = send_webhook(cfg, "测试", "内容", max_retries=3, backoff_base=0.01)
    assert ok is True
    assert "200" in msg
    assert calls["n"] == 3
    assert mock_sleep.call_count == 2


# ============================================================
# [R1-5] 配置安全、东八区时区统一与查询/导出缺陷修复
# ============================================================


def test_r1_5_config_env_atomic_validation_db_columns_and_cn_tz(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Env overrides
    monkeypatch.setenv("ASTOCK_NOTIFY_WEBHOOK_URL", "https://env.invalid/secret")
    monkeypatch.setenv("ASTOCK_NOTIFY_ENABLED", "true")
    monkeypatch.setenv("ASTOCK_ACTIVE_PROFILE", "defensive")
    monkeypatch.setenv("ASTOCK_CFG__STRATEGY__SCORING_MODE", "rolling_icir")
    cfg = load_config()
    assert cfg.notify.webhook_url == "https://env.invalid/secret"
    assert cfg.notify.enabled is True
    assert cfg.strategy.active_profile == "defensive"
    assert cfg.strategy.scoring_mode == "rolling_icir"

    # 2. Pydantic validation rejects invalid values
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"notify": {"provider": "unknown_provider"}})

    # 3. Atomic save_user_config
    user_cfg_path = tmp_path / "user.yaml"
    saved = save_user_config({"strategy": {"active_profile": "balanced"}}, user_path=user_cfg_path)
    assert saved.exists()
    assert "balanced" in saved.read_text(encoding="utf-8")

    # 4. db.get_tail_bars_df & batch columns pass-through + ca_checked_date on sync_state
    db = QuantDB(tmp_path / "r1_5.db")
    dates = _biz_dates(date(2025, 1, 2), 10)
    db.upsert_bars(_make_bars("SH600519", dates, [100.0 + i for i in range(10)]))
    sub = db.get_tail_bars_df("SH600519", limit=5, columns=["trade_date", "raw_close"])
    assert set(sub.columns) == {"code", "trade_date", "raw_close"}
    assert len(sub) == 5

    batch_sub = db.get_tail_bars_batch_df(["SH600519"], limit=5, columns=["trade_date", "adj_close"])
    assert set(batch_sub["SH600519"].columns) == {"code", "trade_date", "adj_close"}

    db.set_ca_checked_date("SH600519", "2025-02-10")
    assert db.get_ca_checked_date("SH600519") == "2025-02-10"

    # 5. Streaming parquet export & pyproject.toml pyarrow declaration
    pq_dir = tmp_path / "pq_out"
    exported = db.export_bars_to_parquet(pq_dir, chunksize=3)
    assert exported
    assert any(Path(p).exists() for p in exported.values())
    assert "pyarrow" in (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")

    # 6. Asia/Shanghai timezone utilities & launchd plists
    dt_cn = now_cn()
    assert dt_cn.tzinfo == CN_TZ
    assert len(today_cn_str()) == 10
    assert len(now_cn_iso()) == 19
    for plist_name in ("com.astock_quant.preclose.plist", "com.astock_quant.review.plist"):
        plist_text = (PROJECT_ROOT / "scripts/launchd" / plist_name).read_text(encoding="utf-8")
        assert "<key>TZ</key>" in plist_text
        assert "<string>Asia/Shanghai</string>" in plist_text


# ============================================================
# [R1-6] Web 看板重跑减负、批量读库与服务边界收口
# ============================================================


def test_r1_6_service_single_init_and_dashboard_clean_boundary(tmp_path: Path) -> None:
    # 1. QuantService.__init__ must be side-effect-free (no DB write via init_default_accounts)
    cfg = load_config()
    cfg.database.path = str(tmp_path / "r1_6.db")
    cfg.database.auto_backup_enabled = False
    with patch.object(
        LedgerManager,
        "init_default_accounts",
        wraps=LedgerManager.init_default_accounts,
        autospec=True,
    ) as spy_init:
        svc = QuantService(cfg)
    assert spy_init.call_count == 0

    # 2. Public service methods for dashboard (no private _* or strategy.* leakage)
    dates = _biz_dates(date(2025, 1, 2), 90)
    svc.db.upsert_bars(_make_bars("SH000300", dates, [3500.0 * (1.001**i) for i in range(90)]))
    svc.db.upsert_bars(_make_bars("SH600519", dates, [100.0 * (1.002**i) for i in range(90)]))
    svc.db.upsert_watchlist(
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10)
    )
    svc.record_trade("paper", dates[70], "SH600519", OrderSide.BUY, 200, 100.0)

    tracked = svc.list_tracked_items(account="paper")
    assert any(it.code == "SH600519" for it in tracked)
    assert svc.resolve_item_benchmark(tracked[0])

    names, labels = svc.list_alpha_models()
    assert "alpha_static_pit" in names and "alpha_static_pit" in labels

    df, sig, pos = svc.diagnose_symbol("SH600519", account="paper")
    assert not df.empty
    assert sig is not None and sig.code == "SH600519"
    assert pos is not None and pos.total_shares == 200

    summary = svc.get_account_summary("paper")
    stops = svc.compute_positions_hard_stops(summary.positions)
    assert "SH600519" in stops and stops["SH600519"] is not None

    # 3. Web API route modules must not import astock_quant.strategy.*
    for route_path in sorted((PROJECT_ROOT / "src" / "astock_quant" / "web_server").glob("*.py")):
        route_src = route_path.read_text(encoding="utf-8")
        route_tree = ast.parse(route_src)
        for node in ast.walk(route_tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("astock_quant.strategy"), (
                    f"{route_path.name} leaks strategy: {node.module}"
                )
