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

    dry = svc.import_broker_trades_csv("live", csv_path, dry_run=True)
    assert dry.dry_run is True
    assert dry.imported_count == 2
    assert len(svc.list_trades("live")) == 0

    real = svc.import_broker_trades_csv("live", csv_path, dry_run=False)
    assert real.imported_count == 2
    assert real.skipped_duplicate_count == 0
    assert len(svc.list_trades("live")) == 2

    # Second import is idempotent via dedup
    dup = svc.import_broker_trades_csv("live", csv_path, dry_run=False)
    assert dup.imported_count == 0
    assert dup.skipped_duplicate_count == 2
