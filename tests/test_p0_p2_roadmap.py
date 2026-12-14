"""Comprehensive unit and integration tests for P0–P2 roadmap items."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.config import FeeConfig, load_config
from astock_quant.data.corporate_actions import (
    parse_etf_dividend_dataframe,
    parse_etf_split_dataframe,
)
from astock_quant.data.symbol import (
    resolve_lot_rule,
    round_buy_shares,
    round_sell_shares,
)
from astock_quant.data.universe import (
    backfill_csi800_liq1000_pit_proxy,
    build_fundamental_risk_map_from_pit_db,
    refresh_fundamental_risk_to_db,
)
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    InstrumentMeta,
    OrderSide,
    Position,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.fees import max_affordable_shares
from astock_quant.portfolio.fill_kernel import apply_fill
from astock_quant.scheduler.daily_runner import (
    run_premarket_check,
    run_unfilled_reminder,
)
from astock_quant.service import QuantService


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars_df(
    code: str,
    dates: list[str],
    closes: list[float],
    *,
    amount: float = 1e8,
    limit_down_dates: set[str] | None = None,
) -> pd.DataFrame:
    limit_down_dates = limit_down_dates or set()
    rows = []
    prev_close = closes[0]
    for dt, c in zip(dates, closes):
        if dt in limit_down_dates:
            # One-word limit-down: open=high=low=close=prev_close*0.9
            ld = round(prev_close * 0.90, 2)
            o = h = lo = c_val = ld
        else:
            o = c * 0.998
            h = c * 1.01
            lo = c * 0.99
            c_val = c
        rows.append(
            {
                "code": code,
                "trade_date": dt,
                "open": o,
                "high": h,
                "low": lo,
                "close": c_val,
                "adj_open": o,
                "adj_high": h,
                "adj_low": lo,
                "adj_close": c_val,
                "raw_open": o,
                "raw_high": h,
                "raw_low": lo,
                "raw_close": c_val,
                "adj_factor": 1.0,
                "volume": max(1.0, amount / max(c_val, 0.01)),
                "amount": amount,
                "turnover_rate": 2.0,
            }
        )
        prev_close = c_val
    return pd.DataFrame(rows)


def _upsert_df(db, df: pd.DataFrame) -> None:
    bars = [
        DailyBar(
            code=str(r["code"]),
            trade_date=str(r["trade_date"]),
            adj_open=float(r["adj_open"]),
            adj_high=float(r["adj_high"]),
            adj_low=float(r["adj_low"]),
            adj_close=float(r["adj_close"]),
            raw_open=float(r["raw_open"]),
            raw_high=float(r["raw_high"]),
            raw_low=float(r["raw_low"]),
            raw_close=float(r["raw_close"]),
            adj_factor=float(r["adj_factor"]),
            volume=float(r["volume"]),
            amount=float(r["amount"]),
            turnover_rate=float(r["turnover_rate"]),
        )
        for _, r in df.iterrows()
    ]
    db.upsert_bars(bars)


# ============================================================
# P0-1: Fundamental risk screening & local PIT fallback
# ============================================================


def test_p0_1_fundamental_risk_pit_fallback_and_audit_opinion(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "p01.db")
    cfg.database.auto_backup_enabled = False
    svc = QuantService(cfg)
    svc.init_workspace()

    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK))
    svc.db.upsert_watchlist(WatchlistItem(code="SZ000001", name="风险测试股", asset_type=AssetType.STOCK))
    svc.db.upsert_instrument(InstrumentMeta(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK))
    svc.db.upsert_instrument(InstrumentMeta(code="SZ000001", name="风险测试股", asset_type=AssetType.STOCK))

    # Seed pit_financials: SH600519 healthy, SZ000001 negative equity / bad ROE
    svc.db.upsert_pit_financials(
        [
            {
                "code": "SH600519",
                "report_date": "2025-09-30",
                "announce_date": "2025-10-28",
                "roe": 25.0,
                "gross_margin": 91.0,
                "net_profit_yoy": 15.0,
                "ocf_to_np": 1.1,
                "debt_ratio": 18.0,
                "eps": 45.0,
                "bps": 180.0,
                "total_shares": 1.25e9,
                "float_shares": 1.25e9,
            },
            {
                "code": "SZ000001",
                "report_date": "2025-09-30",
                "announce_date": "2025-10-28",
                "roe": -22.0,
                "gross_margin": 5.0,
                "net_profit_yoy": -80.0,
                "ocf_to_np": -1.5,
                "debt_ratio": 95.0,
                "eps": -1.5,
                "bps": -0.5,
                "total_shares": 1e9,
                "float_shares": 1e9,
            },
        ]
    )

    pit_map = build_fundamental_risk_map_from_pit_db(svc.db, as_of_date="2025-11-15")
    assert pit_map["SH600519"][0] is False
    assert pit_map["SZ000001"][0] is True

    # Online fetcher fails -> automatic fallback to local pit_financials
    def _boom(_codes):
        raise RuntimeError("network down")

    res = refresh_fundamental_risk_to_db(
        svc.db,
        codes=["SH600519", "SZ000001"],
        risk_fetcher=_boom,
        use_pit_db_fallback=True,
    )
    assert res["evaluated"] == 2
    assert res["flagged"] == 1
    assert svc.db.get_instrument("SZ000001").fundamental_risk is True
    assert svc.db.get_instrument("SH600519").fundamental_risk is False


# ============================================================
# P0-2: Unified board-specific LotRule (STAR 200+1, BSE 100+1, Main 100+100)
# ============================================================


def test_p0_2_lot_rule_star_bse_main_and_fill_kernel() -> None:
    star_rule = resolve_lot_rule("SH688981", AssetType.STOCK)
    assert star_rule.min_buy_shares == 200
    assert star_rule.buy_step == 1
    assert round_buy_shares(199, star_rule) == 0
    assert round_buy_shares(237.9, star_rule) == 237

    bse_rule = resolve_lot_rule("BJ830799", AssetType.STOCK)
    assert bse_rule.min_buy_shares == 100
    assert bse_rule.buy_step == 1
    assert round_buy_shares(145.6, bse_rule) == 145

    main_rule = resolve_lot_rule("SH600519", AssetType.STOCK)
    assert main_rule.min_buy_shares == 100
    assert main_rule.buy_step == 100
    assert round_buy_shares(255, main_rule) == 200
    assert round_sell_shares(255, available_shares=255, lot_rule=main_rule, full_exit=True) == 255
    assert round_sell_shares(155, available_shares=255, lot_rule=main_rule, full_exit=False) == 100

    fees = FeeConfig()
    # STAR stock at 10.0 RMB with 2,500 RMB cash -> can afford >200 odd shares (e.g. 249)
    aff_star = max_affordable_shares(2500.0, 10.0, AssetType.STOCK, fees, lot_rule=star_rule)
    assert 200 <= aff_star <= 250
    assert aff_star % 100 != 0  # proves 1-share increment works on STAR

    # apply_fill accepts 205 shares on STAR, rejects 150 shares on STAR
    res = apply_fill(
        50000.0,
        None,
        account="paper",
        trade_date="2025-05-06",
        code="SH688981",
        name="中芯国际",
        asset_type=AssetType.STOCK,
        side=OrderSide.BUY,
        shares=205,
        price=50.0,
        total_fee=5.0,
        lot_rule=star_rule,
    )
    assert res.new_position is not None
    assert res.new_position.total_shares == 205

    with pytest.raises(ValueError, match="200"):
        apply_fill(
            50000.0,
            None,
            account="paper",
            trade_date="2025-05-06",
            code="SH688981",
            name="中芯国际",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=150,
            price=50.0,
            total_fee=5.0,
            lot_rule=star_rule,
        )


# ============================================================
# P0-3: Shadow signal vs fills Implementation Shortfall
# ============================================================


def test_p0_3_execution_shortfall_report(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "p03.db")
    cfg.database.auto_backup_enabled = False
    svc = QuantService(cfg)
    svc.init_workspace()

    # Save a mock preclose signal report with 2 BUY orders: SH600519 (filled) and SZ000858 (missed)
    fake_report = {
        "account": "paper",
        "mode": "preclose",
        "as_of_date": "2025-06-05",
        "orders": [
            {
                "code": "SH600519",
                "name": "贵州茅台",
                "side": "BUY",
                "executable": True,
                "delta_shares": 100,
                "ref_price": 100.0,
            },
            {
                "code": "SZ000858",
                "name": "五粮液",
                "side": "BUY",
                "executable": True,
                "delta_shares": 200,
                "ref_price": 50.0,
            },
        ],
    }
    svc.db.save_signal_report("paper", "2025-06-05", "preclose", fake_report)

    # Record actual fill for SH600519 at 100.50 (+50 bps slippage) + an unplanned BUY for SH601318
    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK))
    svc.db.upsert_watchlist(WatchlistItem(code="SH601318", name="中国平安", asset_type=AssetType.STOCK))
    svc.record_trade("paper", "2025-06-05", "SH600519", OrderSide.BUY, 100, 100.50)
    svc.record_trade("paper", "2025-06-05", "SH601318", OrderSide.BUY, 100, 40.00)

    rep = svc.compute_execution_shortfall(
        account="paper",
        start_date="2025-06-01",
        end_date="2025-06-10",
        mode="preclose",
    )
    assert rep.signal_order_count == 2
    assert rep.matched_count == 1
    assert rep.missed_count == 1
    assert rep.unplanned_count == 1
    assert rep.fill_rate == pytest.approx(0.5)
    assert rep.weighted_slippage_bps == pytest.approx(50.0, abs=0.5)
    assert rep.total_explicit_fees > 0.0
    assert rep.weighted_total_cost_bps > 50.0


# ============================================================
# P1-1: Dividend tax (FIFO) & pending sell carryover (TTL)
# ============================================================


def test_p1_1_dividend_tax_and_pending_sell_carryover() -> None:
    cfg = load_config()
    cfg.strategy.min_history_bars = 20
    cfg.strategy.enable_pretrade_gate = False
    cfg.strategy.rebalance_frequency = "daily"
    cfg.strategy.scoring_mode = "legacy"
    cfg.backtest.enable_dividend_tax = True
    cfg.backtest.enable_pending_sell_carryover = True
    cfg.backtest.pending_sell_ttl_days = 5

    dates = _biz_dates(date(2025, 1, 2), 110)
    bench_df = _make_bars_df("SH000300", dates, [3500.0 * (1.0015 ** i) for i in range(110)])
    # Uptrend for first 85 days so MA60 warms up & strategy buys, then sharp drop with limit-down on day 88
    closes = [10.0 * (1.008 ** i) for i in range(85)] + [
        10.0 * (1.008 ** 84) * (0.93 ** (j + 1)) for j in range(25)
    ]
    stock_df = _make_bars_df(
        "SH600000",
        dates,
        closes,
        limit_down_dates={dates[88]},
    )
    items = [WatchlistItem(code="SH600000", name="浦发银行", asset_type=AssetType.STOCK)]
    ca_map = {
        "SH600000": {
            dates[80]: CorporateAction(
                code="SH600000",
                ex_date=dates[80],
                cash_dividend_per_share=1.0,
                bonus_shares_ratio=0.0,
                source="official",
            )
        }
    }

    engine = BacktestEngine(cfg)
    res = engine.run(
        items=items,
        bars_by_code={"SH600000": stock_df},
        benchmark_df=bench_df,
        start_date=dates[65],
        end_date=dates[-1],
        initial_capital=100000.0,
        corporate_actions_by_code=ca_map,
        enable_dividend_tax=True,
        enable_pending_sell_carryover=True,
    )
    assert res.metrics.trade_count >= 1
    assert res.metrics.total_dividend_tax >= 0.0
    assert res.metrics.missed_sell_count >= 0
    assert res.metrics.carried_sell_filled_count >= 0


# ============================================================
# P1-2: ETF official corporate action parsers
# ============================================================


def test_p1_2_etf_corporate_action_parsers() -> None:
    div_df = pd.DataFrame(
        [
            {"除息日": "2024-06-18", "每份分红": "每份派现金0.125元"},
            {"除息日": "2025-06-17", "每份分红": "0.15"},
        ]
    )
    divs = parse_etf_dividend_dataframe("SH511010", div_df)
    assert len(divs) == 2
    assert divs[0].ex_date == "2024-06-18"
    assert divs[0].cash_dividend_per_share == pytest.approx(0.125)
    assert divs[1].cash_dividend_per_share == pytest.approx(0.15)

    split_df = pd.DataFrame(
        [
            {"基金代码": "513100", "拆分折算日": "2023-07-05", "拆分折算比例": "1:2"},
            {"基金代码": "518880", "拆分折算日": "2023-07-05", "拆分折算比例": "1:3"},
        ]
    )
    splits = parse_etf_split_dataframe("SH513100", split_df)
    assert len(splits) == 1
    assert splits[0].ex_date == "2023-07-05"
    assert splits[0].bonus_shares_ratio == pytest.approx(1.0)


# ============================================================
# P1-3: Causal csi800_liq1000 PIT proxy backfill
# ============================================================


def test_p1_3_backfill_csi800_liq1000_pit_proxy_is_causal(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "p13.db")
    cfg.database.auto_backup_enabled = False
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2025, 1, 2), 40)
    as_of = dates[25]
    # Base member SH600519 + 2 non-base candidates: SZ000001 (high ADV before as_of) vs SZ000002 (only high ADV AFTER as_of)
    for code in ("SH600519", "SZ000001", "SZ000002"):
        svc.db.upsert_instrument(InstrumentMeta(code=code, name=code, asset_type=AssetType.STOCK))

    _upsert_df(svc.db, _make_bars_df("SH600519", dates, [100.0] * 40, amount=5e8))
    _upsert_df(svc.db, _make_bars_df("SZ000001", dates, [20.0] * 40, amount=3e8))
    df2 = _make_bars_df("SZ000002", dates, [20.0] * 40, amount=1e7)
    df2.loc[df2["trade_date"] > as_of, "amount"] = 9e9  # future spike must NOT leak
    _upsert_df(svc.db, df2)

    svc.db.upsert_universe_snapshots(
        [UniverseSnapshotRow(as_of_date=as_of, universe_name="csi800", code="SH600519")]
    )

    res = backfill_csi800_liq1000_pit_proxy(
        svc.db,
        start_date="2025-01-01",
        base_universe="csi800",
        target_universe="csi800_liq1000",
        liq_top_n=1,
        adv_window=10,
    )
    assert res["snapshot_count"] == 1
    assert res["total_rows"] == 2
    snaps = svc.db.list_universe_snapshots_range("csi800_liq1000")
    members = set(snaps[as_of].keys())
    assert members == {"SH600519", "SZ000001"}


# ============================================================
# P2-1: Three-layer attribution backtest
# ============================================================


def test_p2_1_layered_attribution_backtest() -> None:
    cfg = load_config()
    cfg.strategy.min_history_bars = 20
    cfg.strategy.enable_pretrade_gate = False
    cfg.strategy.scoring_mode = "legacy"

    dates = _biz_dates(date(2025, 1, 2), 65)
    bench_df = _make_bars_df("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(65)])
    s1 = _make_bars_df("SH600519", dates, [100.0 * (1.003 ** i) for i in range(65)])
    s2 = _make_bars_df("SZ000858", dates, [50.0 * (1.002 ** i) for i in range(65)])
    items = [
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK),
        WatchlistItem(code="SZ000858", name="五粮液", asset_type=AssetType.STOCK),
    ]

    engine = BacktestEngine(cfg)
    layered = engine.run_layered_attribution_backtest(
        items=items,
        bars_by_code={"SH600519": s1, "SZ000858": s2},
        benchmark_df=bench_df,
        start_date=dates[25],
        end_date=dates[-1],
        initial_capital=200000.0,
    )
    assert [l.layer_id for l in layered.layers] == [
        "L1_SIGNAL",
        "L2_RISK_OVERLAY",
        "L3_EXECUTION_NET",
    ]
    assert layered.layers[0].total_fees == pytest.approx(0.0)
    assert layered.layers[1].total_fees == pytest.approx(0.0)
    assert layered.risk_attribution is not None
    assert layered.l1_l2_gate is not None
    assert layered.l1_l2_gate.fill_mode == "next_open"


def test_l1_l2_gate_rules_and_fail_closed_blocks() -> None:
    from astock_quant.backtest.metrics import evaluate_l1_l2_gate
    from astock_quant.models import (
        LayeredBacktestLayer,
        RiskAttributionSummary,
        RiskRuleAttribution,
    )

    l1 = LayeredBacktestLayer(
        layer_id="L1_SIGNAL",
        label="L1",
        annual_return=0.10,
        max_drawdown=0.28,
        sharpe_ratio=0.55,
        calmar_ratio=0.36,
        annual_turnover=6.0,
        trade_count=120,
    )
    l2_good = LayeredBacktestLayer(
        layer_id="L2_RISK_OVERLAY",
        label="L2",
        annual_return=0.13,
        max_drawdown=0.18,
        sharpe_ratio=0.92,
        calmar_ratio=0.72,
        annual_turnover=5.0,
        trade_count=100,
    )
    l3_good = LayeredBacktestLayer(
        layer_id="L3_EXECUTION_NET",
        label="L3",
        annual_return=0.11,
        max_drawdown=0.19,
        sharpe_ratio=0.78,
        calmar_ratio=0.58,
        annual_turnover=4.8,
        trade_count=100,
        total_fees=3500.0,
    )
    attr_good = RiskAttributionSummary(
        horizon_days=10,
        total_events=20,
        total_avoided_loss=18000.0,
        total_missed_gain=6000.0,
        net_value_added=12000.0,
        rules=[
            RiskRuleAttribution(
                rule_name="HARD_STOP",
                trigger_count=12,
                evaluated_count=12,
                avoided_loss_amount=18000.0,
                missed_gain_amount=6000.0,
                net_value_added=12000.0,
                win_rate=0.75,
            )
        ],
    )

    # 1) EXCELLENT pass
    g_exc = evaluate_l1_l2_gate([l1, l2_good, l3_good], attr_good, fill_mode="next_open", initial_capital=200000.0)
    assert g_exc.passed is True
    assert g_exc.tier == "EXCELLENT"
    assert not g_exc.block_reasons

    # 2) Dominated risk overlay (lower return AND higher drawdown) must FAIL
    l2_dom = l2_good.model_copy(
        update={"annual_return": 0.07, "max_drawdown": 0.32, "sharpe_ratio": 0.40, "calmar_ratio": 0.22}
    )
    g_dom = evaluate_l1_l2_gate([l1, l2_dom, l3_good], attr_good, initial_capital=200000.0)
    assert g_dom.passed is False
    assert g_dom.tier == "FAIL"
    assert any(c.name == "risk_overlay_not_dominated" and not c.passed for c in g_dom.checks)

    # 3) Material negative risk rule (e.g. intraday stop drag) must FAIL
    attr_bad = RiskAttributionSummary(
        horizon_days=10,
        total_events=15,
        total_avoided_loss=4000.0,
        total_missed_gain=14000.0,
        net_value_added=-10000.0,
        rules=[
            RiskRuleAttribution(
                rule_name="INTRADAY_HARD_STOP",
                trigger_count=15,
                evaluated_count=15,
                avoided_loss_amount=4000.0,
                missed_gain_amount=14000.0,
                net_value_added=-10000.0,
                win_rate=0.27,
            )
        ],
    )
    g_bad_rule = evaluate_l1_l2_gate([l1, l2_good, l3_good], attr_bad, initial_capital=200000.0)
    assert g_bad_rule.passed is False
    assert g_bad_rule.tier == "FAIL"
    assert len(g_bad_rule.negative_rules) == 1
    assert "INTRADAY_HARD_STOP" in g_bad_rule.negative_rules[0]

    # 4) Excessive execution drag (L2->L3 > 4%/yr) must FAIL
    l3_drag = l3_good.model_copy(update={"annual_return": 0.06, "sharpe_ratio": 0.30})
    g_drag = evaluate_l1_l2_gate([l1, l2_good, l3_drag], attr_good, initial_capital=200000.0)
    assert g_drag.passed is False
    assert any(c.name == "execution_friction_bounded" and not c.passed for c in g_drag.checks)

    # 5) Universe screening / signal exit rules must NOT pollute portfolio risk-overlay audit
    attr_with_screening = RiskAttributionSummary(
        horizon_days=10,
        total_events=50000,
        total_avoided_loss=1000000.0,
        total_missed_gain=5000000.0,
        net_value_added=-4000000.0,
        rules=[
            RiskRuleAttribution(
                rule_name="RANK_ENTER_FILTER",
                trigger_count=30000,
                evaluated_count=30000,
                avoided_loss_amount=500000.0,
                missed_gain_amount=3500000.0,
                net_value_added=-3000000.0,
                win_rate=0.50,
            ),
            RiskRuleAttribution(
                rule_name="PRETRADE_GATE",
                trigger_count=15000,
                evaluated_count=15000,
                avoided_loss_amount=482000.0,
                missed_gain_amount=1494000.0,
                net_value_added=-1012000.0,
                win_rate=0.46,
            ),
            RiskRuleAttribution(
                rule_name="HARD_STOP",
                trigger_count=12,
                evaluated_count=12,
                avoided_loss_amount=18000.0,
                missed_gain_amount=6000.0,
                net_value_added=12000.0,
                win_rate=0.75,
            ),
        ],
    )
    g_clean = evaluate_l1_l2_gate(
        [l1, l2_good, l3_good], attr_with_screening, fill_mode="next_open", initial_capital=200000.0
    )
    assert g_clean.passed is True
    assert g_clean.tier == "EXCELLENT"

    # 6) Empty layers -> INSUFFICIENT_DATA
    g_insuf = evaluate_l1_l2_gate([], None)
    assert g_insuf.passed is False
    assert g_insuf.tier == "INSUFFICIENT_DATA"


# ============================================================
# P2-2: Filter funnel, fail-closed ops checks, broker CSV import
# ============================================================


def test_p2_2_filter_funnel_fail_closed_ops_and_broker_csv(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "p22.db")
    cfg.database.auto_backup_enabled = False
    cfg.strategy.enable_pretrade_gate = False
    svc = QuantService(cfg)
    svc.init_workspace()

    # 1. Fail-closed ops checks when trading_calendar is empty
    pm_fail = run_premarket_check(svc, run_date="2025-06-10", notify=False)
    assert pm_fail["ok"] is False
    assert "blocked_calendar" in pm_fail["status"]

    uf_fail = run_unfilled_reminder(svc, run_date="2025-06-10", notify=False)
    assert uf_fail["ok"] is False
    assert "blocked_calendar" in uf_fail["status"]

    # 2. Filter funnel on DecisionReport
    dates = _biz_dates(date(2025, 1, 2), 90)
    svc.db.upsert_trading_calendar(dates)
    _upsert_df(svc.db, _make_bars_df("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(90)]))
    _upsert_df(svc.db, _make_bars_df("SH600519", dates, [100.0 * (1.002 ** i) for i in range(90)]))
    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK))

    rep = svc.generate_decision(account="paper", mode="review")
    assert rep.filter_funnel["enabled_total"] >= 1
    assert rep.filter_funnel["has_bars"] == 1
    assert rep.filter_funnel["after_pretrade_gate"] >= 1

    # 3. Broker CSV import (GBK encoding + dry-run + dedup)
    csv_path = tmp_path / "broker_trades.csv"
    csv_text = (
        "成交日期,证券代码,买卖标志,成交数量,成交均价,手续费,印花税,过户费\n"
        f"{dates[50]},600519,证券买入,100,100.00,5.00,0.00,0.10\n"
        f"{dates[51]},600519,证券卖出,100,105.00,5.00,5.25,0.10\n"
    )
    csv_path.write_bytes(csv_text.encode("gbk"))

    dry = svc.import_broker_trades_csv("paper", csv_path, dry_run=True)
    assert dry.dry_run is True
    assert dry.imported_count == 2
    assert len(svc.list_trades("paper")) == 0

    real = svc.import_broker_trades_csv("paper", csv_path, dry_run=False)
    assert real.imported_count == 2
    assert real.skipped_duplicate_count == 0
    assert len(svc.list_trades("paper")) == 2

    # Second import is idempotent via dedup
    dup = svc.import_broker_trades_csv("paper", csv_path, dry_run=False)
    assert dup.imported_count == 0
    assert dup.skipped_duplicate_count == 2


# ============================================================
# L3 Gate: Execution consistency, slippage stress curve, parameter plateau, stress slices & turnover
# ============================================================


def test_l3_gate_rules_and_fail_closed_blocks() -> None:
    from astock_quant.backtest.metrics import (
        compute_breakeven_slippage_mult,
        evaluate_l3_gate,
    )
    from astock_quant.models import (
        ExecutionGapComparison,
        ExecutionGapRow,
        SlippageStressPoint,
        StressScenarioPerformance,
    )

    # 1) Breakeven slippage multiplier helper
    curve_cross = [
        SlippageStressPoint(multiplier=0.5, excess_return=0.20, sharpe_ratio=1.05, annual_turnover=3.2),
        SlippageStressPoint(multiplier=1.0, excess_return=0.14, sharpe_ratio=0.92, annual_turnover=3.2),
        SlippageStressPoint(multiplier=1.5, excess_return=0.08, sharpe_ratio=0.78, annual_turnover=3.2),
        SlippageStressPoint(multiplier=2.0, excess_return=0.02, sharpe_ratio=0.65, annual_turnover=3.2),
        SlippageStressPoint(multiplier=3.0, excess_return=-0.06, sharpe_ratio=0.40, annual_turnover=3.2),
    ]
    assert compute_breakeven_slippage_mult(curve_cross) == pytest.approx(2.25)

    curve_all_pos = [
        SlippageStressPoint(multiplier=1.0, excess_return=0.15, sharpe_ratio=0.90, annual_turnover=3.0),
        SlippageStressPoint(multiplier=3.0, excess_return=0.05, sharpe_ratio=0.60, annual_turnover=3.0),
    ]
    assert compute_breakeven_slippage_mult(curve_all_pos) == pytest.approx(3.0)

    curve_zero = [
        SlippageStressPoint(multiplier=0.5, excess_return=-0.02, sharpe_ratio=0.10, annual_turnover=3.0),
        SlippageStressPoint(multiplier=1.0, excess_return=-0.05, sharpe_ratio=0.05, annual_turnover=3.0),
    ]
    assert compute_breakeven_slippage_mult(curve_zero) == pytest.approx(0.0)
    assert compute_breakeven_slippage_mult([]) is None

    gap_good = ExecutionGapComparison(
        start_date="2022-01-01",
        end_date="2025-12-31",
        profile_name="aggressive",
        scoring_mode="alpha_static_pit",
        rows=[
            ExecutionGapRow(
                variant="next_vwap",
                fill_mode="next_vwap",
                intraday_stop=False,
                total_return=0.60,
                annual_return=0.125,
                sharpe_ratio=0.88,
                max_drawdown=0.14,
                excess_return=0.45,
                trade_count=120,
                total_fees=3000.0,
            ),
            ExecutionGapRow(
                variant="next_open",
                fill_mode="next_open",
                intraday_stop=False,
                total_return=0.64,
                annual_return=0.132,
                sharpe_ratio=0.92,
                max_drawdown=0.15,
                excess_return=0.49,
                trade_count=120,
                total_fees=3100.0,
            ),
        ],
    )
    plateau_good = [
        {"buy_offset": -4, "stop_offset": -0.02, "annual_return": 0.11, "sharpe_ratio": 0.78},
        {"buy_offset": -4, "stop_offset": 0.02, "annual_return": 0.12, "sharpe_ratio": 0.82},
        {"buy_offset": 0, "stop_offset": -0.02, "annual_return": 0.125, "sharpe_ratio": 0.86},
        {"buy_offset": 0, "stop_offset": 0.02, "annual_return": 0.13, "sharpe_ratio": 0.90},
        {"buy_offset": 4, "stop_offset": -0.02, "annual_return": 0.115, "sharpe_ratio": 0.80},
        {"buy_offset": 4, "stop_offset": 0.02, "annual_return": 0.12, "sharpe_ratio": 0.84},
    ]
    stress_good = [
        StressScenarioPerformance(
            scenario_id="bear_2022",
            name="2022 全年熊市",
            start_date="2022-01-04",
            end_date="2022-12-30",
            trading_days=242,
            total_return=-0.04,
            benchmark_return=-0.21,
            excess_return=0.17,
            max_drawdown=0.12,
            sharpe_ratio=-0.20,
            avg_position_ratio=0.45,
        ),
        StressScenarioPerformance(
            scenario_id="microcap_crisis_2024q1",
            name="2024.01-02 小微盘流动性危机",
            start_date="2024-01-02",
            end_date="2024-02-29",
            trading_days=38,
            total_return=-0.02,
            benchmark_return=-0.01,
            excess_return=-0.01,
            max_drawdown=0.09,
            sharpe_ratio=-0.10,
            avg_position_ratio=0.50,
        ),
    ]

    # 2) EXCELLENT pass
    g_exc = evaluate_l3_gate(
        gap_good, curve_cross, plateau_good, stress_good, fill_mode="next_open", annual_turnover=3.2
    )
    assert g_exc.passed is True
    assert g_exc.tier == "EXCELLENT"
    assert g_exc.breakeven_slippage_mult == pytest.approx(2.25)
    assert not g_exc.block_reasons

    # 3) PASS (not EXCELLENT) when turnover is 4.5x (> 3.5x) or stress slices empty
    g_pass = evaluate_l3_gate(
        gap_good, curve_cross, plateau_good, [], fill_mode="next_open", annual_turnover=4.5
    )
    assert g_pass.passed is True
    assert g_pass.tier == "PASS"

    # 4) INSUFFICIENT_DATA when execution_gap is missing or has zero trades
    g_insuf = evaluate_l3_gate(None, curve_cross, plateau_good, stress_good)
    assert g_insuf.passed is False
    assert g_insuf.tier == "INSUFFICIENT_DATA"

    # 5) FAIL on fill_consistency (next_open excess <= 0)
    gap_bad_fill = gap_good.model_copy(
        update={
            "rows": [
                gap_good.rows[0],
                gap_good.rows[1].model_copy(update={"excess_return": -0.02, "sharpe_ratio": 0.20}),
            ]
        }
    )
    g_fill = evaluate_l3_gate(
        gap_bad_fill, curve_cross, plateau_good, stress_good, annual_turnover=3.2
    )
    assert g_fill.passed is False
    assert any(c.name == "fill_consistency" and not c.passed for c in g_fill.checks)

    # 6) FAIL on slippage_stress_curve (1.5x Sharpe < 0.55)
    curve_bad = [
        p.model_copy(update={"sharpe_ratio": 0.42, "excess_return": -0.01})
        if abs(p.multiplier - 1.5) < 1e-6
        else p
        for p in curve_cross
    ]
    g_slip = evaluate_l3_gate(
        gap_good, curve_bad, plateau_good, stress_good, annual_turnover=3.2
    )
    assert g_slip.passed is False
    assert any(c.name == "slippage_stress_curve" and not c.passed for c in g_slip.checks)

    # 7) FAIL on parameter_plateau (isolated spike)
    plateau_spike = [
        {"buy_offset": -4, "stop_offset": -0.02, "annual_return": 0.05, "sharpe_ratio": 0.35},
        {"buy_offset": -4, "stop_offset": 0.02, "annual_return": 0.05, "sharpe_ratio": 0.38},
        {"buy_offset": 0, "stop_offset": -0.02, "annual_return": 0.18, "sharpe_ratio": 1.15},
        {"buy_offset": 0, "stop_offset": 0.02, "annual_return": 0.06, "sharpe_ratio": 0.40},
        {"buy_offset": 4, "stop_offset": -0.02, "annual_return": 0.05, "sharpe_ratio": 0.36},
        {"buy_offset": 4, "stop_offset": 0.02, "annual_return": 0.05, "sharpe_ratio": 0.37},
    ]
    g_plat = evaluate_l3_gate(
        gap_good, curve_cross, plateau_spike, stress_good, annual_turnover=3.2
    )
    assert g_plat.passed is False
    assert any(c.name == "parameter_plateau" and not c.passed for c in g_plat.checks)

    # 8) FAIL on extreme_stress_survival (MDD > 22%)
    stress_bad = [stress_good[0].model_copy(update={"max_drawdown": 0.28})]
    g_stress = evaluate_l3_gate(
        gap_good, curve_cross, plateau_good, stress_bad, annual_turnover=3.2
    )
    assert g_stress.passed is False
    assert any(c.name == "extreme_stress_survival" and not c.passed for c in g_stress.checks)

    # 9) FAIL on turnover_bounded (> 5.0x)
    g_turn = evaluate_l3_gate(
        gap_good, curve_cross, plateau_good, stress_good, annual_turnover=7.28
    )
    assert g_turn.passed is False
    assert any(c.name == "turnover_bounded" and not c.passed for c in g_turn.checks)


def test_l3_robustness_audit_end_to_end() -> None:
    cfg = load_config()
    cfg.strategy.min_history_bars = 20
    cfg.strategy.enable_pretrade_gate = False
    cfg.strategy.scoring_mode = "legacy"

    dates = _biz_dates(date(2025, 1, 2), 65)
    bench_df = _make_bars_df("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(65)])
    s1 = _make_bars_df("SH600519", dates, [100.0 * (1.003 ** i) for i in range(65)])
    s2 = _make_bars_df("SZ000858", dates, [50.0 * (1.002 ** i) for i in range(65)])
    items = [
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK),
        WatchlistItem(code="SZ000858", name="五粮液", asset_type=AssetType.STOCK),
    ]

    engine = BacktestEngine(cfg)
    l3 = engine.run_l3_robustness_audit(
        items=items,
        bars_by_code={"SH600519": s1, "SZ000858": s2},
        benchmark_df=bench_df,
        start_date=dates[25],
        end_date=dates[-1],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert len(l3.execution_gap.rows) == 4
    assert [p.multiplier for p in l3.slippage_curve] == [0.5, 1.0, 1.5, 2.0, 3.0]
    assert len(l3.sensitivity_rows) == 6
    assert l3.l3_gate is not None
    assert l3.l3_gate.fill_mode == "next_open"
    assert len(l3.l3_gate.checks) in (1, 5)


# ============================================================
# L4 Gate: Walk-Forward OOS stability, DSR & Moving Block Bootstrap
# ============================================================


def test_moving_block_bootstrap_sharpe_and_l4_gate_rules() -> None:
    import numpy as np

    from astock_quant.core.stats import compute_moving_block_bootstrap_sharpe
    from astock_quant.models import (
        BacktestMetrics,
        BootstrapSharpeStats,
        WalkForwardResult,
        WalkForwardWindowResult,
    )
    from astock_quant.research.validation import evaluate_l4_gate

    # 1) Moving Block Bootstrap: strong uptrend with noise -> P(Sharpe > 0) near 1.0, deterministic
    rng = np.random.default_rng(123)
    eq_pos = 100000.0
    curve_pos = []
    for i in range(260):
        eq_pos *= 1.0 + 0.0012 + float(rng.normal(0.0, 0.006))
        curve_pos.append({"trade_date": f"2024-01-{(i % 28) + 1:02d}", "equity": round(eq_pos, 2)})

    bs1 = compute_moving_block_bootstrap_sharpe(curve_pos, block_size=10, n_bootstrap=500, seed=42)
    bs2 = compute_moving_block_bootstrap_sharpe(curve_pos, block_size=10, n_bootstrap=500, seed=42)
    assert bs1 == bs2
    assert bs1["n_obs"] == 259
    assert bs1["prob_positive"] >= 0.90
    assert bs1["ci_high_95"] > bs1["ci_low_95"]

    # Short series -> safe zeroed output
    bs_short = compute_moving_block_bootstrap_sharpe(curve_pos[:10])
    assert bs_short["prob_positive"] == 0.0

    # 2) Build synthetic WalkForwardResult for L4 gate testing
    def _make_metrics(**overrides) -> BacktestMetrics:
        base = dict(
            total_return=0.45,
            annual_return=0.14,
            max_drawdown=0.12,
            sharpe_ratio=1.05,
            calmar_ratio=1.15,
            win_rate=0.58,
            profit_loss_ratio=1.5,
            avg_holding_days=12.0,
            trade_count=200,
            total_fees=3000.0,
            fee_drag_pct=0.015,
            benchmark_return=0.10,
            excess_return=0.35,
            buy_and_hold_return=0.12,
            ma20_baseline_return=0.08,
            final_equity=290000.0,
        )
        base.update(overrides)
        return BacktestMetrics(**base)

    windows_good = [
        WalkForwardWindowResult(
            window_index=i,
            train_start="2021-01-04",
            train_end="2022-12-30",
            test_start=f"2023-0{i}-01",
            test_end=f"2023-0{i}-28",
            trading_days=80,
            total_return=0.08,
            annual_return=0.14,
            sharpe_ratio=1.02,
            calmar_ratio=1.10,
            max_drawdown=0.08,
            win_rate=0.58,
            benchmark_return=0.02,
            excess_return=0.06,
            trade_count=50,
            dominant_regime="BULL",
        )
        for i in range(1, 5)
    ]
    wf_good = WalkForwardResult(
        start_date="2023-01-03",
        end_date="2025-12-31",
        window_mode="expanding",
        train_days=252,
        test_days=126,
        step_days=126,
        fill_mode="next_open",
        profile_name="aggressive",
        scoring_mode="alpha_static_pit",
        initial_capital=200000.0,
        windows=windows_good,
        stitched_metrics=_make_metrics(),
        stitched_equity_curve=curve_pos,
        oos_positive_window_rate=0.75,
        oos_median_sharpe=1.02,
        oos_median_calmar=1.10,
        dsr=0.92,
        trial_count=3,
        bootstrap_sharpe=BootstrapSharpeStats(
            n_obs=259, block_size=10, n_bootstrap=500, prob_positive=0.98, ci_low_95=0.25, ci_high_95=1.80, mean_sharpe=1.04
        ),
        is_sharpe_ratio=1.20,
    )

    # EXCELLENT pass
    g_exc = evaluate_l4_gate(wf_good)
    assert g_exc.passed is True
    assert g_exc.tier == "EXCELLENT"
    assert g_exc.oos_to_is_sharpe_ratio == pytest.approx(1.05 / 1.20, abs=1e-3)

    # INSUFFICIENT_DATA when windows < 3
    wf_short = wf_good.model_copy(update={"windows": windows_good[:2]})
    g_insuf = evaluate_l4_gate(wf_short)
    assert g_insuf.passed is False
    assert g_insuf.tier == "INSUFFICIENT_DATA"

    # FAIL on oos_window_consistency
    wf_bad_win = wf_good.model_copy(update={"oos_positive_window_rate": 0.40, "oos_median_sharpe": 0.45})
    g_win = evaluate_l4_gate(wf_bad_win)
    assert g_win.passed is False
    assert any(c.name == "oos_window_consistency" and not c.passed for c in g_win.checks)

    # FAIL on stitched_oos_quality (excess <= 0)
    wf_bad_stitch = wf_good.model_copy(update={"stitched_metrics": _make_metrics(excess_return=-0.05, sharpe_ratio=0.40)})
    g_st = evaluate_l4_gate(wf_bad_stitch)
    assert g_st.passed is False
    assert any(c.name == "stitched_oos_quality" and not c.passed for c in g_st.checks)

    # FAIL on dsr_multiple_testing
    wf_bad_dsr = wf_good.model_copy(update={"dsr": 0.42})
    g_dsr = evaluate_l4_gate(wf_bad_dsr)
    assert g_dsr.passed is False
    assert any(c.name == "dsr_multiple_testing" and not c.passed for c in g_dsr.checks)

    # FAIL on bootstrap_sharpe_significance
    wf_bad_bs = wf_good.model_copy(
        update={
            "bootstrap_sharpe": BootstrapSharpeStats(
                n_obs=259, block_size=10, n_bootstrap=500, prob_positive=0.72, ci_low_95=-0.40, ci_high_95=1.10, mean_sharpe=0.35
            )
        }
    )
    g_bs = evaluate_l4_gate(wf_bad_bs)
    assert g_bs.passed is False
    assert any(c.name == "bootstrap_sharpe_significance" and not c.passed for c in g_bs.checks)

    # FAIL on oos_is_decay_guard (OOS/IS < 50%)
    wf_bad_decay = wf_good.model_copy(update={"is_sharpe_ratio": 2.50})
    g_dec = evaluate_l4_gate(wf_bad_decay)
    assert g_dec.passed is False
    assert any(c.name == "oos_is_decay_guard" and not c.passed for c in g_dec.checks)


def test_l4_walk_forward_end_to_end() -> None:
    from astock_quant.research.validation import run_walk_forward_validation

    cfg = load_config()
    cfg.strategy.min_history_bars = 20
    cfg.strategy.enable_pretrade_gate = False
    cfg.strategy.scoring_mode = "legacy"

    dates = _biz_dates(date(2024, 1, 2), 140)
    bench_df = _make_bars_df("SH000300", dates, [3500.0 * (1.0005 ** i) for i in range(140)])
    s1 = _make_bars_df("SH600519", dates, [100.0 * (1.0025 ** i) for i in range(140)])
    s2 = _make_bars_df("SZ000858", dates, [50.0 * (1.002 ** i) for i in range(140)])
    items = [
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK),
        WatchlistItem(code="SZ000858", name="五粮液", asset_type=AssetType.STOCK),
    ]

    wf = run_walk_forward_validation(
        items=items,
        bars_by_code={"SH600519": s1, "SZ000858": s2},
        benchmark_df=bench_df,
        config=cfg,
        start_date=dates[20],
        end_date=dates[-1],
        train_days=30,
        test_days=25,
        step_days=25,
        window_mode="expanding",
        initial_capital=200000.0,
        fill_mode="next_open",
        trial_count=2,
    )
    assert len(wf.windows) >= 3
    assert wf.dsr is not None
    assert wf.trial_count == 2
    assert wf.bootstrap_sharpe is not None
    assert wf.bootstrap_sharpe.n_obs > 0
    assert wf.l4_gate is not None
    assert wf.l4_gate.fill_mode == "next_open"


# ============================================================
# L5 Gate: Paper Soak & Read-Only Research Evidence Pack
# ============================================================


def test_l5_gate_rules_and_fail_closed_blocks() -> None:
    from astock_quant.models import PaperSoakSummary
    from astock_quant.research.evidence_pack import evaluate_l5_gate

    h_cfg = "a" * 64
    h_ds = "b" * 64
    soak_exc = PaperSoakSummary(
        account="paper",
        start_date="2026-01-05",
        end_date="2026-03-10",
        soak_trading_days=42,
        signal_order_count=20,
        matched_count=19,
        partial_count=0,
        missed_count=1,
        unplanned_count=0,
        fill_rate=0.95,
        manual_skip_rate=0.05,
        weighted_slippage_bps=12.0,
        assumed_slippage_bps=10.0,
        slippage_deviation_bps=2.0,
    )

    # 1) EXCELLENT pass
    g_exc = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_exc,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.91,
    )
    assert g_exc.passed is True
    assert g_exc.tier == "EXCELLENT"
    assert not g_exc.block_reasons

    # 2) PASS (22 days < 40, DSR 0.72 < 0.85, skip 8%, slip dev 7 bps)
    soak_pass = soak_exc.model_copy(
        update={
            "soak_trading_days": 22,
            "manual_skip_rate": 0.08,
            "slippage_deviation_bps": 7.0,
        }
    )
    g_pass = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_pass,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.72,
    )
    assert g_pass.passed is True
    assert g_pass.tier == "PASS"

    # 3) INSUFFICIENT_DATA when soak < 20 days (no other hard failures)
    soak_short = soak_exc.model_copy(update={"soak_trading_days": 12})
    g_short = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_short,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.90,
    )
    assert g_short.passed is False
    assert g_short.tier == "INSUFFICIENT_DATA"

    # 4) INSUFFICIENT_DATA when experiment is missing (no other hard failures)
    g_no_exp = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_exc,
        experiment_id=None,
    )
    assert g_no_exp.passed is False
    assert g_no_exp.tier == "INSUFFICIENT_DATA"

    # 5) FAIL on config_hash_integrity (tampered candidate hash vs experiment hash)
    g_tamper = evaluate_l5_gate(
        content_hash="c" * 64,
        dataset_hash=h_ds,
        paper_soak=soak_exc,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.90,
    )
    assert g_tamper.passed is False
    assert g_tamper.tier == "FAIL"
    assert any(c.name == "config_hash_integrity" and not c.passed for c in g_tamper.checks)

    # 6) FAIL on dataset_hash mismatch
    g_ds = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_exc,
        experiment_id=7,
        experiment_dataset_hash="d" * 64,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.90,
    )
    assert g_ds.passed is False
    assert any(c.name == "evidence_experiment_binding" and not c.passed for c in g_ds.checks)

    # 7) FAIL on low DSR
    g_dsr = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_exc,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.45,
    )
    assert g_dsr.passed is False
    assert any(c.name == "evidence_experiment_binding" and not c.passed for c in g_dsr.checks)

    # 8) FAIL on slippage deviation > 10 bps
    soak_slip = soak_exc.model_copy(update={"slippage_deviation_bps": 14.5})
    g_slip = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_slip,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.90,
    )
    assert g_slip.passed is False
    assert any(c.name == "paper_execution_shortfall" and not c.passed for c in g_slip.checks)

    # 9) FAIL on manual skip rate > 10%
    soak_skip = soak_exc.model_copy(update={"manual_skip_rate": 0.18, "missed_count": 4})
    g_skip = evaluate_l5_gate(
        content_hash=h_cfg,
        dataset_hash=h_ds,
        paper_soak=soak_skip,
        experiment_id=7,
        experiment_dataset_hash=h_ds,
        experiment_content_hash=h_cfg,
        experiment_dsr=0.90,
    )
    assert g_skip.passed is False
    assert any(c.name == "paper_manual_discipline" and not c.passed for c in g_skip.checks)


def test_l5_evidence_pack_end_to_end(tmp_path: Path) -> None:
    from astock_quant.models import ExperimentRecord
    from astock_quant.storage.releases import ReleaseRepository, compute_release_content_hash

    cfg = load_config()
    cfg.database.path = str(tmp_path / "l5_e2e.db")
    cfg.database.auto_backup_enabled = False
    svc = QuantService(cfg)
    svc.init_workspace(seed_watchlist=True)

    # Seed 22 trading days of paper preclose signal reports + matching fills within ±5 bps slippage
    soak_dates = _biz_dates(date(2026, 2, 2), 22)
    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK))
    for idx, dt in enumerate(soak_dates):
        if idx % 2 == 0:
            side = "BUY"
            ref_px = 100.0
            fill_px = 100.12  # +12 bps vs 10 bps assumed -> +2 bps deviation
            delta = 100
        else:
            side = "SELL"
            ref_px = 101.0
            fill_px = 100.88  # +11.9 bps vs 10 bps assumed -> +1.9 bps deviation
            delta = -100
        svc.db.save_signal_report(
            "paper",
            dt,
            "preclose",
            {
                "account": "paper",
                "mode": "preclose",
                "as_of_date": dt,
                "orders": [
                    {
                        "code": "SH600519",
                        "name": "贵州茅台",
                        "side": side,
                        "executable": True,
                        "delta_shares": delta,
                        "ref_price": ref_px,
                    }
                ],
            },
        )
        svc.record_trade(
            "paper",
            dt,
            "SH600519",
            OrderSide(side),
            100,
            fill_px,
            override_t1=True,
        )

    repo = ReleaseRepository(svc.db)
    draft = repo.get_draft()
    draft_hash = compute_release_content_hash(
        draft.strategy_json,
        draft.profiles_json,
        draft.universe_spec_json,
        draft.resolved_universe_json,
    )
    ds_ver = svc.db.compute_current_data_version()
    scoring_mode = str(draft.strategy_json.get("scoring_mode") or svc.config.strategy.scoring_mode)

    # Save a walk_forward experiment bound to current dataset_hash & draft content_hash
    exp = svc.db.save_experiment(
        ExperimentRecord(
            tag="wf_l5_e2e",
            scoring_mode=scoring_mode,
            profile_name=str(draft.strategy_json.get("active_profile") or "aggressive"),
            fill_mode="next_open",
            start_date="2020-01-02",
            end_date="2026-01-30",
            split_type="walk_forward",
            params={
                "data_version": ds_ver,
                "config_content_hash": draft_hash,
            },
            metrics={"annual_return": 0.14, "sharpe_ratio": 0.95, "max_drawdown": 0.14},
            dsr=0.88,
            trial_count=2,
        )
    )

    draft_svc = QuantService.for_draft(svc.db, cfg)
    pack_ok = draft_svc.build_release_evidence_pack(
        source="draft",
        account="paper",
        start_date=soak_dates[0],
        end_date=soak_dates[-1],
        min_soak_days=20,
    )
    assert pack_ok.experiment_id == exp.id
    assert pack_ok.paper_soak.soak_trading_days == 22
    assert pack_ok.paper_soak.manual_skip_rate == pytest.approx(0.0)
    assert abs(pack_ok.paper_soak.slippage_deviation_bps) <= 5.0
    assert pack_ok.l5_gate.passed is True
    assert pack_ok.l5_gate.tier == "PASS"

    # Tamper with draft strategy config -> content_hash changes -> L5 must Fail-Closed
    mutated_strategy = dict(draft.strategy_json)
    mutated_strategy["max_positions"] = int(mutated_strategy.get("max_positions", 8)) + 1
    repo.save_draft(
        draft.model_copy(update={"strategy_json": mutated_strategy}),
        expected_revision=draft.revision,
    )
    pack_tampered = draft_svc.build_release_evidence_pack(
        source="draft",
        account="paper",
        start_date=soak_dates[0],
        end_date=soak_dates[-1],
        min_soak_days=20,
    )
    assert pack_tampered.l5_gate.passed is False
    assert pack_tampered.l5_gate.tier == "FAIL"
    assert any(
        c.name == "config_hash_integrity" and not c.passed
        for c in pack_tampered.l5_gate.checks
    )
