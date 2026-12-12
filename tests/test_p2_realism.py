from __future__ import annotations

import pandas as pd
import pytest

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.config import load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.quality import (
    DATA_CONTRACT_VERSION,
    validate_corporate_actions_contract,
    validate_universe_snapshots_contract,
)
from astock_quant.data.symbol import (
    MAIN_ST_10PCT_EFFECTIVE_DATE,
    STAR_LOT_200_EFFECTIVE_DATE,
    resolve_lot_rule,
    resolve_pit_limit_pct,
)
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    InstrumentMeta,
    IntradaySnapshot,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION


def _make_trend_bars(
    code: str,
    dates: list[str],
    *,
    start_price: float = 10.0,
    daily_ret: float = 0.004,
    volume_lots: float = 50000.0,
    vwap_bias: float = 1.005,
    suspended_indices: set[int] | None = None,
) -> pd.DataFrame:
    rows = []
    price = start_price
    for i, dt in enumerate(dates):
        if i > 0:
            price = price * (1.0 + daily_ret)
        is_susp = bool(suspended_indices and i in suspended_indices)
        raw_open = round(price * 0.995, 4)
        raw_close = round(price, 4)
        raw_high = round(price * 1.015, 4)
        raw_low = round(price * 0.985, 4)
        vol = 0.0 if is_susp else volume_lots
        vwap_px = min(raw_high, max(raw_low, raw_close * vwap_bias))
        amount = 0.0 if is_susp else round(vol * 100.0 * vwap_px, 2)
        rows.append(
            {
                "code": code,
                "trade_date": dt,
                "raw_open": raw_open,
                "raw_high": raw_high,
                "raw_low": raw_low,
                "raw_close": raw_close,
                "adj_open": raw_open,
                "adj_high": raw_high,
                "adj_low": raw_low,
                "adj_close": raw_close,
                "adj_factor": 1.0,
                "volume": vol,
                "amount": amount,
                "is_suspended": is_susp,
            }
        )
    return pd.DataFrame(rows)


def test_p2_1a_schema_v11_and_main_st_2026_07_06_cutover(tmp_path) -> None:
    """P2-1A: Schema v11 splits Main-Board ST limit 5%->10% on 2026-07-06; STAR 200+1 verified."""
    db = QuantDB(tmp_path / "p2_1a.db")
    assert LATEST_SCHEMA_VERSION >= 11
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 11

    rules = db.list_limit_rules()
    main_st_rules = [r for r in rules if r["board"] == "MAIN" and int(r["is_st"]) == 1]
    assert len(main_st_rules) == 2

    # Fast path (rules=None) & DB rules path both agree on 2026-07-05 vs 2026-07-06
    assert MAIN_ST_10PCT_EFFECTIVE_DATE == "2026-07-06"
    for r_arg in (None, rules):
        assert resolve_pit_limit_pct("SH600519", AssetType.STOCK, "2026-07-05", is_st=True, rules=r_arg) == pytest.approx(0.05)
        assert resolve_pit_limit_pct("SH600519", AssetType.STOCK, "2026-07-06", is_st=True, rules=r_arg) == pytest.approx(0.10)
        assert resolve_pit_limit_pct("SZ000001", AssetType.STOCK, "2026-07-05", is_st=True, rules=r_arg) == pytest.approx(0.05)
        assert resolve_pit_limit_pct("SZ000001", AssetType.STOCK, "2026-07-06", is_st=True, rules=r_arg) == pytest.approx(0.10)

    # STAR Market 200+1 lot rule unchanged under SSE 2026 revision
    assert STAR_LOT_200_EFFECTIVE_DATE == "2019-07-22"
    star_lot = resolve_lot_rule("SH688981", AssetType.STOCK, trade_date="2026-07-06")
    assert star_lot.min_buy_shares == 200
    assert star_lot.buy_step == 1
    assert star_lot.sell_step == 1
    assert star_lot.allow_odd_lot_full_sell is True

    # Idempotency check by re-opening DB (re-runs migration pipeline)
    db2 = QuantDB(tmp_path / "p2_1a.db")
    assert db2.get_schema_version() == LATEST_SCHEMA_VERSION
    assert len(db2.list_limit_rules()) == len(rules)


def test_p2_1b_data_contracts_ca_and_universe_snapshots(tmp_path) -> None:
    """P2-1B [D2-4]: Pre-write contract enforcement for CorporateAction and UniverseSnapshotRow."""
    assert DATA_CONTRACT_VERSION == "v1"

    actions = [
        CorporateAction(
            code="SH600001",
            ex_date="2026-06-01",
            cash_dividend_per_share=0.5,
            bonus_shares_ratio=0.0,
            source="inferred",
        ),
        CorporateAction(
            code="SH600001",
            ex_date="2026-06-01",
            cash_dividend_per_share=0.55,
            bonus_shares_ratio=0.0,
            source="provider",
        ),
        CorporateAction(
            code="SH600002",
            ex_date="2026-06-01",
            cash_dividend_per_share=0.0,
            bonus_shares_ratio=-0.5,
            source="inferred",
        ),
        CorporateAction(
            code="SH600003",
            ex_date="2026-06-01",
            cash_dividend_per_share=-1.0,
            bonus_shares_ratio=0.0,
            source="provider",
        ),
    ]
    cleaned_ca, ca_issues = validate_corporate_actions_contract(actions)
    assert len(cleaned_ca) == 1
    assert cleaned_ca[0].code == "SH600001"
    assert cleaned_ca[0].source == "provider"
    assert cleaned_ca[0].cash_dividend_per_share == pytest.approx(0.55)
    assert any(i.severity == "ERROR" for i in ca_issues)

    # UniverseSnapshotRow contract: float_mv <= 0 -> float_mv=0.0 with float_mv_status='data_missing'
    snaps = [
        UniverseSnapshotRow(
            as_of_date="2026-06-01",
            universe_name="csi800",
            code="SH600519",
            float_mv=0.0,
        ),
        UniverseSnapshotRow(
            as_of_date="2026-06-01",
            universe_name="csi800",
            code="SH600519",
            float_mv=2.0e12,
        ),
        UniverseSnapshotRow(
            as_of_date="2026-06-01",
            universe_name="csi800",
            code="SZ000001",
            float_mv=-100.0,
        ),
    ]
    cleaned_snaps, snap_issues = validate_universe_snapshots_contract(snaps)
    by_code = {r.code: r for r in cleaned_snaps}
    assert set(by_code.keys()) == {"SH600519", "SZ000001"}
    assert by_code["SZ000001"].float_mv == pytest.approx(0.0)
    assert by_code["SZ000001"].float_mv_status == "data_missing"
    assert len(snap_issues) >= 1

    # End-to-end DB upsert enforces contracts automatically
    db = QuantDB(tmp_path / "p2_1b_contracts.db")
    written_ca = db.upsert_corporate_actions(actions)
    assert written_ca == 1
    written_snaps = db.upsert_universe_snapshots(snaps)
    assert written_snaps == 2


def test_p2_1b_intraday_volume_ratio_calibration_and_fallback(tmp_path) -> None:
    """P2-1B: 14:30 per-symbol 20D volume ratio calibration with strictly causal window & U-curve fallback."""
    db = QuantDB(tmp_path / "p2_1b_vol.db")
    cfg = load_config()
    mds = MarketDataService(db, cfg)

    # 1) Cold start (0 samples) -> degraded U-curve fallback
    cold = mds.calibrate_symbol_intraday_volume_ratio("SH600519", "14:30:00", as_of_date="2026-12-10")
    assert cold["source"] == "asset_u_curve_fallback"
    assert cold["degraded"] is True
    assert cold["samples"] == 0
    assert 0.5 < float(cold["cum_frac"]) < 0.99

    # 2) Seed 12 historical days (< 2026-12-10) with ratio ~ 0.80, plus 1 future day (2026-12-10) with 0.20
    dates = pd.bdate_range("2026-11-20", periods=13).strftime("%Y-%m-%d").tolist()
    as_of = dates[-1]
    bars = []
    for idx, dt in enumerate(dates):
        daily_vol = 10000.0
        snap_vol = 8000.0 if idx < 12 else 2000.0  # future day outlier must be excluded
        bars.append(
            DailyBar(
                code="SH600519",
                trade_date=dt,
                raw_open=1500.0,
                raw_high=1520.0,
                raw_low=1490.0,
                raw_close=1510.0,
                adj_open=1500.0,
                adj_high=1520.0,
                adj_low=1490.0,
                adj_close=1510.0,
                adj_factor=1.0,
                volume=daily_vol,
                amount=1.51e9,
            )
        )
        db.upsert_intraday_snapshots(
            [
                IntradaySnapshot(
                    code="SH600519",
                    trade_date=dt,
                    quote_time="14:30:00",
                    price=1508.0,
                    open=1500.0,
                    high=1515.0,
                    low=1495.0,
                    prev_close=1500.0,
                    volume=snap_vol,
                    amount=snap_vol * 100.0 * 1508.0,
                    source="tencent",
                )
            ]
        )
    db.upsert_bars(bars)

    cal = mds.calibrate_symbol_intraday_volume_ratio("SH600519", "14:30:00", as_of_date=as_of)
    assert cal["source"] == "symbol_20d"
    assert cal["degraded"] is False
    assert cal["samples"] == 12
    assert float(cal["cum_frac"]) == pytest.approx(0.80, abs=1e-4)
    assert float(cal["scale_factor"]) == pytest.approx(1.25, abs=1e-3)


def test_p2_1c_next_vwap_fill_mode_and_volume_participation_cap() -> None:
    """P2-1C: next_vwap full-day causal fill + execution_bias_note + volume participation cap."""
    dates = pd.bdate_range("2024-06-03", periods=160).strftime("%Y-%m-%d").tolist()
    bench = _make_trend_bars("SH000300", dates, start_price=3500.0, daily_ret=0.002, volume_lots=5e6)
    df_a = _make_trend_bars("SH600001", dates, start_price=10.0, daily_ret=0.005, volume_lots=20000.0, vwap_bias=1.008)
    df_b = _make_trend_bars("SH600002", dates, start_price=20.0, daily_ret=0.003, volume_lots=20000.0, vwap_bias=0.994)
    items = [
        WatchlistItem(code="SH600001", name="股票A", asset_type=AssetType.STOCK),
        WatchlistItem(code="SH600002", name="股票B", asset_type=AssetType.STOCK),
    ]

    cfg = load_config()
    engine = BacktestEngine(cfg)

    res_vwap = engine.run(
        items=items,
        bars_by_code={"SH600001": df_a, "SH600002": df_b},
        benchmark_df=bench,
        start_date=dates[90],
        end_date=dates[-1],
        initial_capital=200000.0,
        fill_mode="next_vwap",
    )
    assert res_vwap.fill_mode == "next_vwap"
    assert len(res_vwap.trades) > 0
    assert "VWAP" in res_vwap.execution_bias_note

    # Test volume participation cap: volume=20,000 lots (2,000,000 shares, passes ADV filter), cap=1% -> max 20,000 shares/day
    cfg_cap = load_config()
    cfg_cap.backtest.enable_volume_participation_cap = True
    cfg_cap.backtest.max_volume_participation_rate = 0.01
    engine_cap = BacktestEngine(cfg_cap)

    res_cap = engine_cap.run(
        items=items,
        bars_by_code={"SH600001": df_a, "SH600002": df_b},
        benchmark_df=bench,
        start_date=dates[90],
        end_date=dates[-1],
        initial_capital=10_000_000.0,
        fill_mode="next_open",
        enable_pending_sell_carryover=True,
        pending_sell_ttl_days=5,
    )
    assert res_cap.metrics.volume_capped_count > 0
    for tr in res_cap.trades:
        if tr.code in {"SH600001", "SH600002"}:
            assert tr.shares <= 20000


def test_p2_1d_delist_liquidation_haircut_and_long_suspension() -> None:
    """P2-1D: Delist haircut stress scenario forces liquidation and long suspension is counted."""
    dates = pd.bdate_range("2024-06-03", periods=160).strftime("%Y-%m-%d").tolist()
    bench = _make_trend_bars("SH000300", dates, start_price=3500.0, daily_ret=0.002, volume_lots=5e6)
    # Stock A trends up strongly so it gets bought around day 90-105, suspends days 120-127, then delists on day 129
    susp_days = set(range(120, 128))
    df_a = _make_trend_bars(
        "SH600001",
        dates,
        start_price=10.0,
        daily_ret=0.006,
        volume_lots=50000.0,
        suspended_indices=susp_days,
    )
    df_b = _make_trend_bars("SH600002", dates, start_price=20.0, daily_ret=0.002, volume_lots=50000.0)
    items = [
        WatchlistItem(code="SH600001", name="股票A", asset_type=AssetType.STOCK),
        WatchlistItem(code="SH600002", name="股票B", asset_type=AssetType.STOCK),
    ]
    delist_dt = dates[129]
    instruments = {
        "SH600001": InstrumentMeta(
            code="SH600001",
            name="股票A",
            asset_type=AssetType.STOCK,
            list_date="2015-01-01",
            delist_date=delist_dt,
        ),
        "SH600002": InstrumentMeta(
            code="SH600002",
            name="股票B",
            asset_type=AssetType.STOCK,
            list_date="2015-01-01",
        ),
    }

    cfg = load_config()
    cfg.backtest.delist_liquidation_haircut = 0.50
    cfg.backtest.long_suspension_valuation_days = 3
    engine = BacktestEngine(cfg)

    res = engine.run(
        items=items,
        bars_by_code={"SH600001": df_a, "SH600002": df_b},
        benchmark_df=bench,
        start_date=dates[90],
        end_date=dates[-1],
        initial_capital=200000.0,
        fill_mode="next_open",
        instruments_by_code=instruments,
    )
    assert res.metrics.long_suspended_position_days > 0
    assert res.metrics.delisted_forced_exit_count >= 1
    assert "退市" in res.metrics.valuation_assumption_note
    assert any("delist" in tr.note for tr in res.trades)


def test_p1_d2_3_eastmoney_etf_f10_parser_and_suspended_split_alignment(tmp_path) -> None:
    """[D2-3]: Eastmoney F10 HTML parser handles 每10份 dividends + 1:N splits & suspended split alignment."""
    from astock_quant.data.corporate_actions import (
        _align_etf_suspended_ex_dates,
        parse_eastmoney_fund_f10_fhsp_html,
    )

    sample_html = """
    <table>
      <tr><th>年份</th><th>权益登记日</th><th>除息日</th><th>每10份分红</th><th>分红发放日</th></tr>
      <tr><td>2025年</td><td>2025-09-22</td><td>2025-09-23</td><td>每10份派现金27.3000元</td><td>2025-09-26</td></tr>
    </table>
    <table>
      <tr><th>年份</th><th>拆分折算日</th><th>拆分类型</th><th>拆分折算比例</th></tr>
      <tr><td>2022年</td><td>2022-03-29</td><td>份额分拆</td><td>1:2.0000</td></tr>
    </table>
    """
    parsed = parse_eastmoney_fund_f10_fhsp_html("SH513500", sample_html)
    by_dt = {a.ex_date: a for a in parsed}
    assert by_dt["2025-09-23"].cash_dividend_per_share == pytest.approx(2.73, abs=1e-4)
    assert by_dt["2022-03-29"].bonus_shares_ratio == pytest.approx(1.0, abs=1e-4)
    assert by_dt["2022-03-29"].source == "provider"

    # Suspended split day (2022-03-29 absent from daily_bars) aligns to resumption trading bar 2022-03-30
    db = QuantDB(tmp_path / "etf_align.db")
    db.upsert_bars(
        [
            DailyBar(
                code="SH513500",
                trade_date="2022-03-28",
                raw_open=2.73,
                raw_high=2.74,
                raw_low=2.72,
                raw_close=2.735,
                adj_open=2.73,
                adj_high=2.74,
                adj_low=2.72,
                adj_close=2.735,
                adj_factor=1.0,
                volume=100000.0,
                amount=2.73e7,
            ),
            DailyBar(
                code="SH513500",
                trade_date="2022-03-30",
                raw_open=1.38,
                raw_high=1.40,
                raw_low=1.37,
                raw_close=1.39,
                adj_open=2.76,
                adj_high=2.80,
                adj_low=2.74,
                adj_close=2.78,
                adj_factor=2.0,
                volume=100000.0,
                amount=1.39e7,
            ),
        ]
    )
    aligned = _align_etf_suspended_ex_dates(db, "SH513500", [by_dt["2022-03-29"]])
    assert len(aligned) == 1
    assert aligned[0].ex_date == "2022-03-30"
    assert "2022-03-29" in aligned[0].note


def test_p1_quote_fetch_ts_and_batch_span_monitoring() -> None:
    """P1: RealtimeQuote records local fetch_ts per batch while preserving provider quote_time."""
    from astock_quant.models import RealtimeQuote

    q1 = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2026-12-11",
        quote_time="14:30:01",
        price=1500.0,
        open=1495.0,
        high=1510.0,
        low=1490.0,
        prev_close=1498.0,
        volume=10000.0,
        amount=1.5e9,
        limit_up=1647.8,
        limit_down=1348.2,
        fetch_ts="2026-12-11T14:30:01.100",
    )
    q2 = q1.model_copy(
        update={
            "code": "SZ000001",
            "name": "平安银行",
            "quote_time": "14:30:04",
            "fetch_ts": "2026-12-11T14:30:05.600",
        }
    )
    meta = MarketDataService.summarize_quote_fetch_span({"SH600519": q1, "SZ000001": q2})
    assert meta["count"] == 2
    assert meta["first_fetch_ts"] == "2026-12-11T14:30:01.100"
    assert meta["last_fetch_ts"] == "2026-12-11T14:30:05.600"
    assert float(meta["fetch_span_sec"]) == pytest.approx(4.5, abs=1e-3)
    assert meta["min_quote_time"] == "14:30:01"
    assert meta["max_quote_time"] == "14:30:04"
