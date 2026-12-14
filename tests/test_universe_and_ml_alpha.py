from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.config import AppConfig, load_config
from astock_quant.data.universe import (
    DEFENSIVE_ETFS,
    backfill_universe_snapshots_to_db,
    decouple_etf_pool,
    enrich_watchlist_metadata,
    evaluate_fundamental_risk,
    expand_presets,
    normalize_sw_industry,
    refresh_fundamental_risk_to_db,
    sync_universe_to_db,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    FactorBreakdown,
    InstrumentMeta,
    MarketRegime,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    UniverseSnapshotRow,
    WatchlistItem,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.alpha_engine import AlphaEngine
from astock_quant.strategy.ml_alpha import compute_excess_return_label, run_rolling_ml_alpha


def _make_synthetic_bars(
    n_days: int = 160,
    seed: int = 42,
    drift: float = 0.0005,
    base_amount: float = 1e8,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2024-01-02", periods=n_days).strftime("%Y-%m-%d").tolist()
    rets = rng.normal(drift, 0.018, size=n_days)
    close = 10.0 * np.cumprod(1.0 + rets)
    open_ = close * (1.0 + rng.normal(0.0, 0.004, size=n_days))
    high = np.maximum(open_, close) * (1.0 + np.abs(rng.normal(0.005, 0.004, size=n_days)))
    low = np.minimum(open_, close) * (1.0 - np.abs(rng.normal(0.005, 0.004, size=n_days)))
    vol = rng.uniform(50000.0, 150000.0, size=n_days)
    amt = np.full(n_days, base_amount, dtype=float) * rng.uniform(0.8, 1.2, size=n_days)
    return pd.DataFrame(
        {
            "trade_date": dates,
            "raw_open": open_,
            "raw_high": high,
            "raw_low": low,
            "raw_close": close,
            "adj_open": open_,
            "adj_high": high,
            "adj_low": low,
            "adj_close": close,
            "adj_factor": np.ones(n_days, dtype=float),
            "volume": vol,
            "amount": amt,
            "is_suspended": np.zeros(n_days, dtype=bool),
        }
    )


def test_v5_schema_instruments_and_universe_snapshots(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "test_v5.db")
    assert db.get_schema_version() >= 5

    meta = InstrumentMeta(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        industry="食品饮料",
        float_mv=2.1e12,
        fundamental_risk=True,
        fundamental_risk_reason="测试排雷",
    )
    db.upsert_instrument(meta, overwrite_manual_fields=True)
    loaded = db.get_instrument("SH600519")
    assert loaded is not None
    assert loaded.float_mv == 2.1e12
    assert loaded.fundamental_risk is True
    assert loaded.fundamental_risk_reason == "测试排雷"

    snaps = [
        UniverseSnapshotRow(
            as_of_date="2025-01-02",
            universe_name="csi800_liq1000",
            code="SH600519",
            float_mv=2.0e12,
            is_st=False,
            fundamental_risk=False,
            industry="食品饮料",
        ),
        UniverseSnapshotRow(
            as_of_date="2025-04-01",
            universe_name="csi800_liq1000",
            code="SH600519",
            float_mv=2.1e12,
            is_st=False,
            fundamental_risk=True,
            industry="食品饮料",
        ),
    ]
    assert db.upsert_universe_snapshots(snaps) == 2
    snap_q1 = db.get_universe_snapshot("csi800_liq1000", as_of_date="2025-02-15")
    assert len(snap_q1) == 1
    assert snap_q1[0].as_of_date == "2025-01-02"
    assert snap_q1[0].fundamental_risk is False


def test_decouple_etf_pool_and_composite_preset_sync(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "test_uni.db")
    assert expand_presets(["csi800_liq1000"]) == ["hs300", "zz500", "zz1000"]

    def fake_cons(preset: str) -> list[dict[str, str]]:
        if preset == "hs300":
            return [{"code": "600519", "name": "贵州茅台"}, {"code": "830799", "name": "北交测试"}]
        if preset == "zz500":
            return [{"code": "002281", "name": "光迅科技"}]
        return []

    def fake_meta(codes: list[str] | None) -> dict[str, dict[str, str]]:
        return {
            "SH600519": {"name": "贵州茅台", "industry": "食品饮料", "list_date": "2001-08-27"},
            "SZ002281": {"name": "光迅科技", "industry": "通信", "list_date": "2009-08-21"},
        }

    res = sync_universe_to_db(
        db,
        presets=["csi800"],
        include_etfs=True,
        defensive_etfs_only=True,
        exclude_beijing_exchange=True,
        save_snapshot=True,
        snapshot_date="2026-01-05",
        constituent_fetcher=fake_cons,
        metadata_fetcher=fake_meta,
        float_mv_fetcher=lambda _: {"SH600519": 2.0e12, "SZ002281": 3.5e10},
    )
    enabled = db.list_watchlist(enabled_only=True)
    codes = {i.code for i in enabled}
    assert "SH600519" in codes
    assert "SZ002281" in codes
    assert not any(c.startswith("BJ") for c in codes)
    etf_codes = {i.code for i in enabled if i.asset_type == AssetType.ETF}
    assert etf_codes == {str(e["code"]) for e in DEFENSIVE_ETFS}
    assert all(not i.use_market_regime for i in enabled if i.asset_type == AssetType.ETF)
    assert res.industry_filled_count >= 2

    # Add a mixed A-share equity ETF and verify decouple_etf_pool disables it
    db.upsert_watchlist(
        WatchlistItem(
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            use_market_regime=True,
            enabled=True,
        )
    )
    dec_res = decouple_etf_pool(db, keep_defensive_only=True)
    assert dec_res["deactivated"] == 1
    assert db.get_watchlist_item("SH510300").enabled is False


def test_alpha_engine_pre_scoring_mask_and_ml_alpha_causal() -> None:
    cfg = load_config()
    cfg.strategy.ml_horizon_days = 5
    cfg.strategy.ml_retrain_interval_days = 30
    cfg.strategy.ml_train_window_days = 100

    n_syms = 12
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    inst_map: dict[str, InstrumentMeta] = {}
    for i in range(n_syms):
        code = f"SH6000{i:02d}"
        items.append(
            WatchlistItem(
                code=code,
                name=f"测试股{i}",
                asset_type=AssetType.STOCK,
                use_market_regime=True,
            )
        )
        bars_by_code[code] = _make_synthetic_bars(n_days=160, seed=100 + i, drift=0.0002 * (i - 5))
        inst_map[code] = InstrumentMeta(
            code=code,
            name=f"测试股{i}",
            asset_type=AssetType.STOCK,
            industry="电子" if i < 6 else "医药",
            float_mv=1e10 * (i + 1),
            is_st=(i == 0),
            fundamental_risk=(i == 1),
        )

    engine = AlphaEngine(cfg)
    panel = engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=inst_map,
        scoring_mode="alpha_ml",
    )
    assert panel.scoring_mode == "alpha_ml"
    # ST (SH600000) and fundamental_risk (SH600001) must be masked to 0.0 pre-scoring
    assert float(panel.total_scores["SH600000"].iloc[-1]) == 0.0
    assert float(panel.total_scores["SH600001"].iloc[-1]) == 0.0
    # Valid symbols should have finite scores in (0, 100)
    valid_last = panel.total_scores.iloc[-1].drop(["SH600000", "SH600001"])
    assert (valid_last > 0.0).all() and (valid_last < 100.0).all()


def test_ml_alpha_label_and_embargo_zero_lookahead() -> None:
    n_syms = 12
    close_cols = {}
    feat_cols = {}
    dates = pd.bdate_range("2024-01-02", periods=150).strftime("%Y-%m-%d").tolist()
    rng = np.random.default_rng(7)
    for i in range(n_syms):
        code = f"SH6010{i:02d}"
        rets = rng.normal(0.0, 0.02, size=150)
        close_cols[code] = 10.0 * np.cumprod(1.0 + rets)
        feat_cols[code] = rng.normal(0.0, 1.0, size=150)

    close_df = pd.DataFrame(close_cols, index=dates)
    feat_df = pd.DataFrame(feat_cols, index=dates)
    mask_df = pd.DataFrame(True, index=dates, columns=close_df.columns)

    lbl = compute_excess_return_label(close_df, mask_df, horizon_days=5)
    # Last H+1 rows must be NaN since t+1+H exceeds available dates
    assert lbl.iloc[-6:].isna().all().all()

    out_full = run_rolling_ml_alpha(
        {"f1": feat_df},
        close_df,
        mask_df,
        horizon_days=5,
        retrain_interval_days=30,
        train_window_days=80,
        min_train_rows=100,
    )
    # Mutating future closes strictly after day 110 must NOT alter predictions on day <= 110
    close_mut = close_df.copy()
    close_mut.iloc[111:] *= 5.0
    out_mut = run_rolling_ml_alpha(
        {"f1": feat_df},
        close_mut,
        mask_df,
        horizon_days=5,
        retrain_interval_days=30,
        train_window_days=80,
        min_train_rows=100,
    )
    pd.testing.assert_frame_equal(
        out_full.pred_z.iloc[:111],
        out_mut.pred_z.iloc[:111],
        check_exact=False,
        atol=1e-9,
    )


def test_allocator_percentile_rank_hysteresis() -> None:
    cfg = load_config()
    cfg.strategy.enter_rank_pct = 0.10  # Top 10% of 20 = Top 2
    cfg.strategy.exit_rank_pct = 0.50
    cfg.strategy.max_positions = 8
    profile = cfg.active_risk_profile
    regime = RegimeStatus(
        trade_date="2026-01-10",
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=4000.0,
        ma20=3900.0,
        ma60=3800.0,
        ret_10d=0.02,
        ret_20d=0.04,
        max_total_exposure=1.0,
        buy_threshold=60.0,
        summary="BULL",
    )
    summary = AccountSummary(
        account="paper",
        label="paper",
        initial_capital=200000.0,
        cash=200000.0,
        market_value=0.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
    )
    signals = [
        SignalResult(
            code=f"SH6001{i:02d}",
            name=f"标的{i}",
            asset_type=AssetType.STOCK,
            trade_date="2026-01-10",
            mode="review",
            price=10.0,
            prev_close=10.0,
            change_pct=0.0,
            action=SignalAction.BUY,
            score=90.0 - i,
            breakdown=FactorBreakdown(
                trend_quality_score=70.0,
                tail_stability_score=70.0,
                volume_price_score=70.0,
                pullback_score=70.0,
                total_score=90.0 - i,
            ),
            risk=RiskEvaluation(can_buy_today=True, can_sell_today=True),
            atr_raw=0.2,
            use_market_regime=True,
        )
        for i in range(20)
    ]
    orders = allocate_orders(
        signals=signals,
        summary=summary,
        regime=regime,
        config=cfg,
        fee_config=cfg.get_account_config("paper").fees,
        profile=profile,
    )
    exec_buys = [o for o in orders if o.executable and o.action == SignalAction.BUY]
    assert len(exec_buys) == 2
    assert {o.code for o in exec_buys} == {"SH600100", "SH600101"}


def test_sw_industry_normalization_and_enrich_metadata(tmp_path: Path) -> None:
    assert normalize_sw_industry("电子") == "电子"
    assert normalize_sw_industry("J66货币金融服务") == "银行"
    assert normalize_sw_industry("C39计算机、通信和其他电子设备制造业", name="立讯精密") == "电子"
    assert normalize_sw_industry("", name="长飞光纤") == "通信"
    assert normalize_sw_industry("", name="光迅科技") == "通信"
    assert normalize_sw_industry("", name="风华高科") == "电子"
    assert normalize_sw_industry("债券避险ETF") == "债券避险ETF"

    db = QuantDB(tmp_path / "test_sw.db")
    db.upsert_watchlist_batch(
        [
            WatchlistItem(code="SH600036", name="招商银行", asset_type=AssetType.STOCK),
            WatchlistItem(code="SH601869", name="长飞光纤", asset_type=AssetType.STOCK),
            WatchlistItem(code="SZ000636", name="风华高科", asset_type=AssetType.STOCK),
        ]
    )
    db.upsert_instruments_batch(
        [
            InstrumentMeta(
                code="SH600036",
                name="招商银行",
                asset_type=AssetType.STOCK,
                industry="J66货币金融服务",
                float_mv=8.5e11,
                fundamental_risk=False,
            ),
            InstrumentMeta(
                code="SH601869",
                name="长飞光纤",
                asset_type=AssetType.STOCK,
                industry="",
                float_mv=2.1e10,
                fundamental_risk=True,
                fundamental_risk_reason="历史标记",
            ),
        ],
        overwrite_manual_fields=True,
    )

    res = enrich_watchlist_metadata(
        db,
        prefer_sw_industry=True,
        metadata_fetcher=lambda _: {
            "SH600036": {"name": "招商银行", "industry": "J66货币金融服务", "list_date": "2002-04-09"},
            "SH601869": {"name": "长飞光纤", "industry": "", "list_date": "2018-07-20"},
            "SZ000636": {"name": "风华高科", "industry": "", "list_date": "1996-11-29"},
        },
        sw_industry_fetcher=lambda _: {"SH601869": "通信"},
    )
    assert res["updated"] == 3
    assert res["industry_filled"] == 3

    cmb = db.get_instrument("SH600036")
    yofc = db.get_instrument("SH601869")
    fhgk = db.get_instrument("SZ000636")
    assert cmb is not None and cmb.industry == "银行" and cmb.float_mv == 8.5e11
    assert yofc is not None and yofc.industry == "通信" and yofc.fundamental_risk is True
    assert yofc.fundamental_risk_reason == "历史标记" and yofc.float_mv == 2.1e10
    assert fhgk is not None and fhgk.industry == "电子"


def test_fundamental_risk_screening_and_db_refresh(tmp_path: Path) -> None:
    ok, reason_ok = evaluate_fundamental_risk(
        net_assets_per_share=12.5,
        net_profit_y1=5e8,
        net_profit_y2=4e8,
        audit_opinion="标准无保留意见",
    )
    assert ok is False and reason_ok == ""

    risky_naps, r1 = evaluate_fundamental_risk(net_assets_per_share=-1.25)
    assert risky_naps is True and "每股净资产为负" in r1

    risky_loss, r2 = evaluate_fundamental_risk(net_profit_y1=-1e7, net_profit_y2=-2e7)
    assert risky_loss is True and "连续两年亏损" in r2

    risky_audit, r3 = evaluate_fundamental_risk(audit_opinion="无法表示意见")
    assert risky_audit is True and "审计意见非标" in r3

    db = QuantDB(tmp_path / "test_risk.db")
    db.upsert_watchlist_batch(
        [
            WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK),
            WatchlistItem(code="SZ000001", name="测试风险股", asset_type=AssetType.STOCK),
        ]
    )
    db.upsert_universe_snapshots(
        [
            UniverseSnapshotRow(
                as_of_date="2026-04-01",
                universe_name="csi800",
                code="SH600519",
                fundamental_risk=False,
            ),
            UniverseSnapshotRow(
                as_of_date="2026-04-01",
                universe_name="csi800",
                code="SZ000001",
                fundamental_risk=False,
            ),
        ]
    )
    summary = refresh_fundamental_risk_to_db(
        db,
        risk_fetcher=lambda _: {
            "SH600519": (False, ""),
            "SZ000001": (True, "连续两年亏损"),
        },
    )
    assert summary["evaluated"] == 2
    assert summary["flagged"] == 1
    assert summary["flagged_codes"] == ["SZ000001"]

    inst_bad = db.get_instrument("SZ000001")
    assert inst_bad is not None and inst_bad.fundamental_risk is True
    assert inst_bad.fundamental_risk_reason == "连续两年亏损"

    snap_rows = {r.code: r for r in db.get_universe_snapshot("csi800", as_of_date="2026-04-01")}
    assert snap_rows["SH600519"].fundamental_risk is False
    assert snap_rows["SZ000001"].fundamental_risk is True


def test_backtest_engine_pit_snapshots_block_unlisted_and_st() -> None:
    cfg = load_config()
    cfg.strategy.min_history_bars = 30
    cfg.strategy.min_listing_days = 0
    cfg.strategy.min_avg_daily_amount = 0.0
    cfg.strategy.rebalance_frequency = "daily"
    cfg.strategy.enable_vol_targeting = False
    cfg.strategy.enable_correlation_penalty = False
    cfg.strategy.enter_rank_pct = None
    cfg.strategy.exit_rank_pct = None

    n_days = 140
    bench_df = _make_synthetic_bars(n_days=n_days, seed=1, drift=0.002)
    dates = bench_df["trade_date"].tolist()
    entry_dt = dates[95]

    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    inst_map: dict[str, InstrumentMeta] = {}
    for i in range(1, 6):
        code = f"SH60000{i}"
        items.append(
            WatchlistItem(
                code=code,
                name=f"测试股{i}",
                asset_type=AssetType.STOCK,
                use_market_regime=True,
            )
        )
        # Give SH600001 and SH600002 strong uptrends so they would normally be top picks
        drift = 0.0045 if i in (1, 2) else 0.0015
        bars_by_code[code] = _make_synthetic_bars(n_days=n_days, seed=200 + i, drift=drift)
        inst_map[code] = InstrumentMeta(
            code=code,
            name=f"测试股{i}",
            asset_type=AssetType.STOCK,
            industry="电子",
            float_mv=5e10,
            is_st=False,
            fundamental_risk=False,
        )

    # Snapshot 1 excludes SH600001 and marks SH600002 as ST
    snap_early = {
        f"SH60000{i}": UniverseSnapshotRow(
            as_of_date=dates[0],
            universe_name="test_pit",
            code=f"SH60000{i}",
            float_mv=5e10,
            is_st=(i == 2),
            fundamental_risk=False,
            industry="电子",
        )
        for i in range(2, 6)
    }
    # Snapshot 2 adds SH600001 cleanly while keeping SH600002 as ST
    snap_late = {
        f"SH60000{i}": UniverseSnapshotRow(
            as_of_date=entry_dt,
            universe_name="test_pit",
            code=f"SH60000{i}",
            float_mv=5e10,
            is_st=(i == 2),
            fundamental_risk=False,
            industry="电子",
        )
        for i in range(1, 6)
    }
    pit_snapshots = {dates[0]: snap_early, entry_dt: snap_late}

    engine = BacktestEngine(cfg)
    res = engine.run(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        start_date=dates[40],
        end_date=dates[-1],
        initial_capital=200000.0,
        fill_mode="next_open",
        profile_name="aggressive",
        scoring_mode="alpha_static",
        instruments_by_code=inst_map,
        pit_snapshots=pit_snapshots,
    )
    buys_01_early = [
        tr for tr in res.trades if tr.code == "SH600001" and tr.side.value == "BUY" and tr.trade_date < entry_dt
    ]
    buys_02_all = [
        tr for tr in res.trades if tr.code == "SH600002" and tr.side.value == "BUY"
    ]
    assert buys_01_early == []
    assert buys_02_all == []


def test_backfill_universe_snapshots_quarterly_and_ipo_causality(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "test_pit_backfill.db")
    db.upsert_watchlist_batch(
        [
            WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK),
            WatchlistItem(code="SH688001", name="次新测试", asset_type=AssetType.STOCK),
        ]
    )
    db.upsert_instruments_batch(
        [
            InstrumentMeta(
                code="SH600519",
                name="贵州茅台",
                asset_type=AssetType.STOCK,
                industry="食品饮料",
                list_date="2001-08-27",
                float_mv=2.0e12,
            ),
            InstrumentMeta(
                code="SH688001",
                name="次新测试",
                asset_type=AssetType.STOCK,
                industry="电子",
                list_date="2023-06-01",
                float_mv=3.0e10,
            ),
        ],
        overwrite_manual_fields=True,
    )

    res = backfill_universe_snapshots_to_db(
        db,
        start_date="2022-01-01",
        end_date="2024-01-05",
        presets=["csi800"],
        allow_non_pit_fallback=True,
        historical_constituent_fetcher=lambda _preset, _dt: [],
    )
    assert res["dates_written"] == 9  # 2022 Q1..Q4, 2023 Q1..Q4, 2024 Q1
    early_codes = {r.code for r in db.get_universe_snapshot("csi800", as_of_date="2022-04-01")}
    late_codes = {r.code for r in db.get_universe_snapshot("csi800", as_of_date="2023-07-01")}
    assert early_codes == {"SH600519"}
    assert late_codes == {"SH600519", "SH688001"}


def test_pit_backtest_ignores_current_float_mv_for_size_neutrality() -> None:
    """With PIT snapshots, today's float_mv must not leak into historical neutralization."""
    cfg = load_config()
    n_syms = 12
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    inst_map: dict[str, InstrumentMeta] = {}
    codes: list[str] = []
    for i in range(n_syms):
        code = f"SH6001{i:02d}"
        codes.append(code)
        items.append(
            WatchlistItem(code=code, name=f"T{i}", asset_type=AssetType.STOCK, use_market_regime=True)
        )
        bars_by_code[code] = _make_synthetic_bars(n_days=160, seed=400 + i, drift=0.001 * (i - 5))
        inst_map[code] = InstrumentMeta(
            code=code,
            name=f"T{i}",
            asset_type=AssetType.STOCK,
            industry="电子",
            float_mv=1e12 * (i + 1),
            is_st=False,
            fundamental_risk=False,
        )

    first_dt = str(bars_by_code[codes[0]]["trade_date"].iloc[0])
    pit = {
        first_dt: {
            c: UniverseSnapshotRow(
                as_of_date=first_dt,
                universe_name="pit_test",
                code=c,
                float_mv=0.0,  # historical snapshots lack market cap -> fall back to ADV20
                is_st=False,
                fundamental_risk=False,
                industry="电子",
            )
            for c in codes
        }
    }

    engine = AlphaEngine(cfg)
    out_with_current_mv = engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=inst_map,
        scoring_mode="alpha_static",
        pit_snapshots=pit,
    )
    zero_mv = {c: m.model_copy(update={"float_mv": 0.0}) for c, m in inst_map.items()}
    out_zero_mv = engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=zero_mv,
        scoring_mode="alpha_static",
        pit_snapshots=pit,
    )
    pd.testing.assert_frame_equal(
        out_with_current_mv.total_scores,
        out_zero_mv.total_scores,
        check_exact=False,
        atol=1e-9,
    )


def test_ml_alpha_vol_adjust_label_causality_and_ridge_alpha_per_row() -> None:
    n_syms = 14
    close_cols = {}
    feat_cols = {}
    dates = pd.bdate_range("2024-01-02", periods=150).strftime("%Y-%m-%d").tolist()
    rng = np.random.default_rng(19)
    for i in range(n_syms):
        code = f"SH6020{i:02d}"
        # Vary volatility across stocks so vol_adjust_label materially changes cross-section ranks
        sigma = 0.012 if i < 7 else 0.045
        rets = rng.normal(0.0003 * (i - 6), sigma, size=150)
        close_cols[code] = 10.0 * np.cumprod(1.0 + rets)
        feat_cols[code] = rng.normal(0.0, 1.0, size=150)

    close_df = pd.DataFrame(close_cols, index=dates)
    feat_df = pd.DataFrame(feat_cols, index=dates)
    mask_df = pd.DataFrame(True, index=dates, columns=close_df.columns)

    lbl_raw = compute_excess_return_label(close_df, mask_df, horizon_days=5, vol_adjust_label=False)
    lbl_vol = compute_excess_return_label(close_df, mask_df, horizon_days=5, vol_adjust_label=True)
    # First 9 rows lack 10-day rolling volatility window; last H+1 rows lack forward return
    assert lbl_vol.iloc[:10].isna().all().all()
    assert lbl_vol.iloc[-6:].isna().all().all()
    assert lbl_vol.iloc[25:120].notna().all().all()
    assert not np.allclose(
        lbl_raw.iloc[25:120].to_numpy(),
        lbl_vol.iloc[25:120].to_numpy(),
        equal_nan=True,
    )

    out_full = run_rolling_ml_alpha(
        {"f1": feat_df, "f2": feat_df * 0.5 + 0.1},
        close_df,
        mask_df,
        horizon_days=5,
        retrain_interval_days=30,
        train_window_days=80,
        lgbm_weight=0.0,
        min_train_rows=100,
        vol_adjust_label=True,
        ridge_alpha_per_row=0.5,
    )
    assert out_full.backend in {"sklearn_ridge", "numpy_ridge"}
    assert set(out_full.feature_importance.keys()) == {"f1", "f2"}
    assert abs(sum(out_full.feature_importance.values()) - 1.0) < 1e-2

    # Mutating future closes strictly after day 110 must NOT alter predictions on day <= 110
    close_mut = close_df.copy()
    close_mut.iloc[111:] *= 5.0
    out_mut = run_rolling_ml_alpha(
        {"f1": feat_df, "f2": feat_df * 0.5 + 0.1},
        close_mut,
        mask_df,
        horizon_days=5,
        retrain_interval_days=30,
        train_window_days=80,
        lgbm_weight=0.0,
        min_train_rows=100,
        vol_adjust_label=True,
        ridge_alpha_per_row=0.5,
    )
    pd.testing.assert_frame_equal(
        out_full.pred_z.iloc[:111],
        out_mut.pred_z.iloc[:111],
        check_exact=False,
        atol=1e-9,
    )


def test_ml_alpha_model_core_active_pit_subset_and_history_bars() -> None:
    from astock_quant.strategy.factors import FACTOR_REGISTRY
    from astock_quant.strategy.models.ml_alpha_model import MLAlphaModel

    cfg = load_config()
    cfg.strategy.model_overrides = {
        "alpha_ml": {
            "ml_horizon_days": 10,
            "ml_retrain_interval_days": 30,
            "ml_train_window_days": 100,
            "ml_lgbm_weight": 0.0,
            "ml_feature_subset": "core_active_pit",
            "ml_vol_adjust_label": True,
            "ml_ridge_alpha_per_row": 0.5,
            "ml_head_sample_weight_mult": 1.0,
            "ml_head_label_clip_lower": None,
            "ml_head_focused_ranker": False,
        }
    }
    model = MLAlphaModel()
    assert model.required_history_bars(cfg) == max(cfg.strategy.min_history_bars + 60, 100 + 10 + 150)

    n_syms = 12
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    inst_map: dict[str, InstrumentMeta] = {}
    for i in range(n_syms):
        code = f"SH6030{i:02d}"
        items.append(
            WatchlistItem(code=code, name=f"测试股{i}", asset_type=AssetType.STOCK, use_market_regime=True)
        )
        bars_by_code[code] = _make_synthetic_bars(n_days=180, seed=500 + i, drift=0.0002 * (i - 5))
        inst_map[code] = InstrumentMeta(
            code=code,
            name=f"测试股{i}",
            asset_type=AssetType.STOCK,
            industry="电子" if i < 6 else "医药",
            float_mv=1e10 * (i + 1),
        )

    engine = AlphaEngine(cfg)
    panel = engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        instruments_by_code=inst_map,
        scoring_mode="alpha_ml",
    )
    assert panel.scoring_mode == "alpha_ml"
    # Verify feature subset excluded risk_style and earnings_surprise_pos
    fi = panel.feature_importance
    assert len(fi) > 0
    for fname in fi:
        assert fname != "earnings_surprise_pos"
        spec = FACTOR_REGISTRY.get(fname)
        assert spec.status == "active" or spec.family == "fundamental_quality"

