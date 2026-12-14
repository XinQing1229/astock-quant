"""Tests for on-demand lazy catch-up ETF paper trading (next_open_catchup) & dirty-batch source fallback."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.models import AssetType, DailyBar
from astock_quant.service import QuantService
from astock_quant.services.etf_catchup_runner import (
    clear_etf_catchup_state,
    get_catchup_last_settled,
    get_catchup_last_summary,
    get_catchup_pending_plan,
    run_etf_catchup,
)
from astock_quant.storage.db import QuantDB
from etf_quant.config import load_etf_config
from etf_quant.data import MarketDataBundle


def _make_synthetic_etf_bundle(n_days: int = 120) -> MarketDataBundle:
    """Create a realistic 120-trading-day 10-ETF MarketDataBundle spanning multiple Fridays & month-ends."""
    cfg = load_etf_config()
    codes = cfg.all_required_codes()
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-07-01", periods=n_days)]

    rng = np.random.default_rng(2026)
    base_prices = {
        "SH510880": 3.20,
        "SH513500": 2.40,
        "SH518880": 7.10,
        "SH510300": 4.00,
        "SZ159915": 2.30,
        "SH512100": 2.50,
        "SH588000": 1.35,
        "SH513100": 2.00,
        "SH513180": 0.55,
        "SH513010": 0.60,
    }
    drifts = {
        "SH510880": 0.0004,
        "SH513500": 0.0007,
        "SH518880": 0.0005,
        "SH510300": 0.0003,
        "SZ159915": 0.0012,
        "SH512100": 0.0009,
        "SH588000": 0.0015,
        "SH513100": 0.0011,
        "SH513180": -0.0003,
        "SH513010": -0.0002,
    }
    vols = {
        "SH510880": 0.006,
        "SH513500": 0.011,
        "SH518880": 0.012,
        "SH510300": 0.010,
        "SZ159915": 0.016,
        "SH512100": 0.015,
        "SH588000": 0.018,
        "SH513100": 0.013,
        "SH513180": 0.019,
        "SH513010": 0.018,
    }

    adj_close = {}
    adj_high = {}
    adj_low = {}
    raw_open = {}
    raw_close = {}
    amount = {}
    is_suspended = {}

    for c in codes:
        rets = drifts.get(c, 0.0003) + vols.get(c, 0.012) * rng.standard_normal(n_days)
        close_arr = base_prices.get(c, 2.0) * np.cumprod(1.0 + rets)
        open_arr = np.roll(close_arr, 1) * (1.0 + 0.002 * rng.standard_normal(n_days))
        open_arr[0] = base_prices.get(c, 2.0)
        high_arr = np.maximum(open_arr, close_arr) * 1.006
        low_arr = np.minimum(open_arr, close_arr) * 0.994
        adj_close[c] = close_arr
        adj_high[c] = high_arr
        adj_low[c] = low_arr
        raw_open[c] = open_arr
        raw_close[c] = close_arr
        amount[c] = np.full(n_days, 5e8)
        is_suspended[c] = np.zeros(n_days, dtype=int)

    return MarketDataBundle(
        adj_close=pd.DataFrame(adj_close, index=dates),
        adj_high=pd.DataFrame(adj_high, index=dates),
        adj_low=pd.DataFrame(adj_low, index=dates),
        raw_open=pd.DataFrame(raw_open, index=dates),
        raw_close=pd.DataFrame(raw_close, index=dates),
        amount=pd.DataFrame(amount, index=dates),
        is_suspended=pd.DataFrame(is_suspended, index=dates),
        corporate_actions={},
        premium_rates=pd.DataFrame(),
    )


def _slice_bundle(bundle: MarketDataBundle, n: int) -> MarketDataBundle:
    dates = bundle.dates[:n]
    return MarketDataBundle(
        adj_close=bundle.adj_close.loc[dates].copy(),
        adj_high=bundle.adj_high.loc[dates].copy(),
        adj_low=bundle.adj_low.loc[dates].copy(),
        raw_open=bundle.raw_open.loc[dates].copy(),
        raw_close=bundle.raw_close.loc[dates].copy(),
        amount=bundle.amount.loc[dates].copy(),
        is_suspended=bundle.is_suspended.loc[dates].copy(),
        corporate_actions={},
        premium_rates=pd.DataFrame(),
    )


def _setup_etf_paper_service(tmp_path: Path) -> tuple[QuantDB, QuantService]:
    cfg = load_config()
    db_path = tmp_path / "test_etf_catchup.db"
    db = QuantDB(db_path)
    fees = FeeConfig(
        etf_commission_rate=0.00025,
        etf_min_commission=5.0,
        etf_exempt_min5=False,
    )
    db.ensure_account(
        account="paper",
        label="ETF自动追平模拟盘",
        initial_capital=100000.0,
        fees=fees,
        account_type="paper",
        strategy_key="etf_rotation",
        profile_name="aggressive",
        auto_fill_mode="next_open_catchup",
    )
    svc = QuantService(config=cfg, db=db, strategy_key="etf_rotation")
    return db, svc


def test_etf_catchup_15_day_gap_and_idempotency(tmp_path: Path) -> None:
    db, svc = _setup_etf_paper_service(tmp_path)
    etf_cfg = load_etf_config()
    full_bundle = _make_synthetic_etf_bundle(n_days=120)

    # 1. Anchor on day 90 (empty 100k account) -> 0 trades executed on anchor day, pending_next_open queued!
    bundle_t0 = _slice_bundle(full_bundle, 90)
    t0_date = bundle_t0.dates[-1]
    res0 = run_etf_catchup(svc, account="paper", etf_cfg=etf_cfg, bundle=bundle_t0)
    assert res0.days_replayed == 0
    assert res0.trades_executed == 0
    assert res0.last_settled_date == t0_date
    assert res0.pending_next_open is not None
    assert res0.pending_next_open["signal_date"] == t0_date
    assert len(db.list_trades("paper")) == 0
    assert len(db.list_nav("paper")) == 1

    # 2. User returns 15 trading days later (day 105) -> single catch-up call replays all 15 days!
    progress_events: list[tuple[int, str]] = []
    bundle_t15 = _slice_bundle(full_bundle, 105)
    t1_date = bundle_t15.dates[90]
    t15_date = bundle_t15.dates[-1]

    res15 = run_etf_catchup(
        svc,
        account="paper",
        etf_cfg=etf_cfg,
        bundle=bundle_t15,
        progress_cb=lambda pct, stage: progress_events.append((pct, stage)),
    )
    assert res15.days_replayed == 15
    assert res15.from_date == t1_date
    assert res15.to_date == t15_date
    assert res15.last_settled_date == t15_date
    assert res15.trades_executed >= 3  # At least initial 3 Core ETF buys on T1 open
    assert len(progress_events) == 15
    assert progress_events[0][1].startswith("catchup_replaying:1/15:")

    # Verify T1 open fills used real raw_open * (1 + 4bps) and exact min-5 commission
    t1_fills = [t for t in res15.executed_trades if t["trade_date"] == t1_date]
    assert len(t1_fills) >= 3
    for fill in t1_fills:
        assert fill["side"] == "BUY"
        raw_op = float(full_bundle.raw_open.at[t1_date, fill["code"]])
        expected_px = round(raw_op * (1.0 + etf_cfg.execution.slippage_rate), 3)
        assert fill["price"] == pytest.approx(expected_px, abs=1e-6)
        assert fill["fee"] >= 5.0

    # Verify continuous daily NAV history across all 16 trading days (T0 .. T15)
    nav_df = db.list_nav("paper")
    assert len(nav_df) == 16
    assert str(nav_df["trade_date"].iloc[0]) == t0_date
    assert str(nav_df["trade_date"].iloc[-1]) == t15_date

    # Verify holdings & cash match ledger
    positions_after = [p for p in db.list_positions("paper") if p.total_shares > 0]
    assert len(positions_after) >= 3
    trades_count_after = len(db.list_trades("paper"))
    cash_after = float(db.get_account("paper")["cash"])
    assert cash_after > 0

    # 3. Strict idempotency: clicking refresh again immediately executes 0 trades & changes nothing
    res_dup = run_etf_catchup(svc, account="paper", etf_cfg=etf_cfg, bundle=bundle_t15)
    assert res_dup.days_replayed == 0
    assert res_dup.trades_executed == 0
    assert len(db.list_trades("paper")) == trades_count_after
    assert float(db.get_account("paper")["cash"]) == pytest.approx(cash_after, abs=1e-6)
    assert get_catchup_last_settled(db, "paper") == t15_date
    assert get_catchup_last_summary(db, "paper") is not None

    # 4. Reset clears catch-up checkpoints cleanly
    clear_etf_catchup_state(db, "paper")
    assert get_catchup_last_settled(db, "paper") is None
    assert get_catchup_pending_plan(db, "paper") is None


def test_sync_symbol_recovers_from_pathological_adj_drop_via_fallback_provider(tmp_path: Path) -> None:
    cfg = load_config()
    db = QuantDB(tmp_path / "test_fallback.db")

    # Seed existing ETF bars with adj_factor=1.80 through 2026-12-11
    seed_bars = [
        DailyBar(
            code="SH518880",
            trade_date=dt,
            adj_open=7.40 * 1.80,
            adj_high=7.50 * 1.80,
            adj_low=7.35 * 1.80,
            adj_close=7.45 * 1.80,
            raw_open=7.40,
            raw_high=7.50,
            raw_low=7.35,
            raw_close=7.45,
            adj_factor=1.80,
            volume=1e5,
            amount=7.45e7,
            source="tencent",
        )
        for dt in ("2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11")
    ]
    db.upsert_bars(seed_bars, source="tencent")

    class _DirtyPrimary:
        name = "tencent"

        def fetch_history(self, **kwargs: Any) -> list[DailyBar]:
            # Pathological adj_factor collapse from 1.80 -> 1.00
            return [
                DailyBar(
                    code="SH518880",
                    trade_date=dt,
                    adj_open=7.45,
                    adj_high=7.55,
                    adj_low=7.40,
                    adj_close=7.50,
                    raw_open=7.45,
                    raw_high=7.55,
                    raw_low=7.40,
                    raw_close=7.50,
                    adj_factor=1.00,
                    volume=1e5,
                    amount=7.50e7,
                    source="tencent",
                )
                for dt in ("2026-12-10", "2026-12-11", "2026-12-14")
            ]

    class _CleanFallback:
        name = "eastmoney"

        def fetch_history(self, **kwargs: Any) -> list[DailyBar]:
            return [
                DailyBar(
                    code="SH518880",
                    trade_date=dt,
                    adj_open=7.52 * 1.80,
                    adj_high=7.60 * 1.80,
                    adj_low=7.48 * 1.80,
                    adj_close=7.57 * 1.80,
                    raw_open=7.52,
                    raw_high=7.60,
                    raw_low=7.48,
                    raw_close=7.57,
                    adj_factor=1.80,
                    volume=1e5,
                    amount=7.55e7,
                    source="eastmoney",
                )
                for dt in ("2026-12-10", "2026-12-11", "2026-12-14")
            ]

    class _CompositeStub:
        def __init__(self) -> None:
            self.history_providers = [_DirtyPrimary(), _CleanFallback()]

        def fetch_history(self, preferred_source: str | None = None, **kwargs: Any) -> list[DailyBar]:
            if preferred_source == "eastmoney":
                return self.history_providers[1].fetch_history(**kwargs)
            return self.history_providers[0].fetch_history(**kwargs)

    mds = MarketDataService(db, cfg, provider=_CompositeStub())
    upserted = mds.sync_symbol(
        code="SH518880",
        asset_type=AssetType.ETF,
        end_date="2026-12-14",
        preferred_source="tencent",
    )
    assert upserted >= 1
    df = db.get_bars_df("SH518880")
    assert df["trade_date"].iloc[-1] == "2026-12-14"
    assert float(df["raw_close"].iloc[-1]) == pytest.approx(7.57, abs=1e-4)


def test_validate_bars_allows_smooth_etf_reverse_split_and_blocks_dirty_collapse() -> None:
    from astock_quant.data.quality import validate_bars_on_ingest

    # Smooth ETF share consolidation (SH512100 2022-09-05 style: raw_close x2.76, adj_close +1%)
    split_bars = [
        DailyBar(
            code="SH512100",
            trade_date="2022-09-01",
            adj_open=0.985,
            adj_high=0.990,
            adj_low=0.980,
            adj_close=0.982,
            raw_open=0.985,
            raw_high=0.990,
            raw_low=0.980,
            raw_close=0.982,
            adj_factor=1.0,
            volume=1e5,
            amount=9.82e6,
            source="tencent",
        ),
        DailyBar(
            code="SH512100",
            trade_date="2022-09-05",
            adj_open=0.988,
            adj_high=0.995,
            adj_low=0.985,
            adj_close=0.992,
            raw_open=2.700,
            raw_high=2.720,
            raw_low=2.690,
            raw_close=2.713,
            adj_factor=0.365647,
            volume=1e5,
            amount=2.71e7,
            source="tencent",
        ),
    ]
    cleaned, issues = validate_bars_on_ingest(split_bars, asset_type=AssetType.ETF)
    assert len(cleaned) == 2
    assert not any(i.category == "adj_factor_collapse" for i in issues)

    # Dirty collapse: raw_close unchanged, adj_factor halves -> adj_close halves -> must reject
    dirty_bars = [
        split_bars[0],
        DailyBar(
            code="SH512100",
            trade_date="2022-09-05",
            adj_open=0.400,
            adj_high=0.405,
            adj_low=0.395,
            adj_close=0.400,
            raw_open=0.985,
            raw_high=0.990,
            raw_low=0.980,
            raw_close=0.985,
            adj_factor=0.406,
            volume=1e5,
            amount=9.85e6,
            source="tencent",
        ),
    ]
    cleaned_dirty, issues_dirty = validate_bars_on_ingest(dirty_bars, asset_type=AssetType.ETF)
    assert len(cleaned_dirty) == 1
    assert any(i.category == "adj_factor_collapse" for i in issues_dirty)


def test_composite_provider_prunes_hithink_and_baostock_for_etf() -> None:
    from astock_quant.data.providers import CompositeMarketProvider

    class _Stub:
        def __init__(self, name: str) -> None:
            self.name = name

    comp = CompositeMarketProvider(
        history_providers=[_Stub("hithink"), _Stub("tencent"), _Stub("akshare"), _Stub("baostock")]
    )
    etf_names = [p.name for p in comp._ordered_history_providers(asset_type=AssetType.ETF)]
    stock_names = [p.name for p in comp._ordered_history_providers(asset_type=AssetType.STOCK)]
    assert etf_names == ["tencent", "akshare"]
    assert stock_names == ["hithink", "tencent", "akshare", "baostock"]


def test_parse_tencent_jj_line_supports_intraday_iopv_and_after_hours_nav() -> None:
    from astock_quant.data.providers import parse_tencent_jj_line

    intraday = 'v_jj513500="513500~博时标普500ETF~2.3100~0.0000~~2.2413~4.4826~0.3358~2026-12-11~";'
    after_hours = 'v_jj513500="513500~博时标普500ETF~0.0000~0.0000~~2.2413~4.4826~0.3358~2026-12-11~";'
    assert parse_tencent_jj_line(intraday) == ("513500", pytest.approx(2.31))
    assert parse_tencent_jj_line(after_hours) == ("513500", pytest.approx(2.2413))


def test_format_dual_engine_regime_summary_uses_dynamic_allocations() -> None:
    from astock_quant.models import MarketRegime
    from astock_quant.services.etf_rotation_adapter import _format_dual_engine_regime_summary

    assert _format_dual_engine_regime_summary(0.75, 0.25, 1.0) == (
        MarketRegime.BULL,
        "Core 75% 底仓 + Satellite 25% 满配",
    )
    assert _format_dual_engine_regime_summary(0.75, 0.25, 0.5) == (
        MarketRegime.NEUTRAL,
        "Core 75% 底仓 + Satellite 12.5% 仓位",
    )
    assert _format_dual_engine_regime_summary(0.75, 0.25, 0.0) == (
        MarketRegime.BEAR,
        "Core 75% 底仓 + Satellite 25% 空仓避险",
    )


def test_etf_catchup_recomputes_stale_pending_plan_for_empty_account(tmp_path: Path) -> None:
    import json

    db, svc = _setup_etf_paper_service(tmp_path)
    etf_cfg = load_etf_config()
    bundle = _slice_bundle(_make_synthetic_etf_bundle(n_days=120), 95)
    latest_date = bundle.dates[-1]
    older_date = bundle.dates[-3]

    # Seed last_settled == latest_date, but pending_plan is stuck on an older signal_date
    db.set_meta("etf_catchup_last_settled:paper", latest_date)
    db.set_meta(
        "etf_catchup_pending_plan:paper",
        json.dumps(
            {
                "signal_date": older_date,
                "target_weights": {"SH510880": 0.33},
                "core_weights": {"SH510880": 0.55},
                "satellite_weights": {},
                "trigger_reason": "initial_build",
                "release_id": 11,
            }
        ),
    )

    res = run_etf_catchup(svc, account="paper", etf_cfg=etf_cfg, bundle=bundle)
    assert res.days_replayed == 0
    assert res.pending_next_open is not None
    assert res.pending_next_open["signal_date"] == latest_date
    assert len(res.pending_next_open["target_weights"]) >= 3
