from __future__ import annotations

import numpy as np
import pandas as pd

from astock_quant.config import FeeConfig, load_config
from astock_quant.data.fundamentals import build_pit_fundamental_panels
from astock_quant.models import (
    AccountSummary,
    AssetType,
    FactorBreakdown,
    MarketRegime,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.strategy.ml_alpha import _to_ranker_relevance, run_rolling_ml_alpha


def _make_defensive_signal(code: str, price: float = 100.0, score: float = 68.0) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=AssetType.ETF,
        trade_date="2025-03-03",
        mode="review",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=SignalAction.BUY,
        score=score,
        breakdown=FactorBreakdown(total_score=score),
        risk=RiskEvaluation(can_buy_today=True, can_sell_today=True),
        atr_raw=1.0,
        use_market_regime=False,
    )


def _make_equity_signal(code: str, price: float = 10.0, score: float = 40.0) -> SignalResult:
    return SignalResult(
        code=code,
        name=code,
        asset_type=AssetType.STOCK,
        trade_date="2025-03-03",
        mode="review",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=SignalAction.WAIT,
        score=score,
        breakdown=FactorBreakdown(total_score=score),
        risk=RiskEvaluation(can_buy_today=True, can_sell_today=True),
        atr_raw=0.3,
        use_market_regime=True,
    )


def test_p1_2_defensive_budget_rollover_bear_and_no_immediate_trim() -> None:
    cfg_off = load_config()
    cfg_off.strategy.defensive_etf_max_total_weight = 0.65
    cfg_off.strategy.defensive_etf_max_single_weight = 0.28
    cfg_off.strategy.enable_defensive_budget_rollover = False
    cfg_off.strategy.defensive_etf_rollover_max_single_weight = 0.45
    cfg_off.strategy.max_daily_turnover = 1.0

    cfg_on = cfg_off.model_copy(deep=True)
    cfg_on.strategy.enable_defensive_budget_rollover = True

    summary = AccountSummary(
        account="paper",
        label="Paper",
        initial_capital=1_000_000.0,
        cash=1_000_000.0,
        market_value=0.0,
        total_equity=1_000_000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
        positions=[],
    )
    bear_regime = RegimeStatus(
        trade_date="2025-03-03",
        benchmark_code="SH000300",
        regime=MarketRegime.BEAR,
        close=3800.0,
        ma20=3900.0,
        ma60=4000.0,
        ret_10d=-0.03,
        ret_20d=-0.06,
        max_total_exposure=0.35,
        buy_threshold=62.0,
        summary="BEAR",
    )
    signals = [_make_equity_signal("SH600519"), _make_defensive_signal("SH511010", price=100.0)]

    plans_off = allocate_orders(signals, summary, bear_regime, cfg_off, FeeConfig())
    buy_off = [p for p in plans_off if p.code == "SH511010" and p.action == SignalAction.BUY][0]
    assert 0.26 <= buy_off.target_weight <= 0.285

    plans_on = allocate_orders(signals, summary, bear_regime, cfg_on, FeeConfig())
    buy_on = [p for p in plans_on if p.code == "SH511010" and p.action == SignalAction.BUY][0]
    assert 0.43 <= buy_on.target_weight <= 0.455

    # Verify Step 1.6 does NOT immediately trim a 44% rolled-over defensive ETF in BEAR.
    held_summary = AccountSummary(
        account="paper",
        label="Paper",
        initial_capital=1_000_000.0,
        cash=560_000.0,
        market_value=440_000.0,
        total_equity=1_000_000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.44,
        positions=[
            Position(
                account="paper",
                code="SH511010",
                name="SH511010",
                asset_type=AssetType.ETF,
                total_shares=4400,
                available_shares=4400,
                avg_cost=100.0,
                entry_date="2025-02-20",
                last_price=100.0,
                market_value=440_000.0,
            )
        ],
    )
    plans_hold = allocate_orders(signals, held_summary, bear_regime, cfg_on, FeeConfig())
    sells_hold = [p for p in plans_hold if p.code == "SH511010" and p.action == SignalAction.SELL]
    assert not sells_hold

    # In BULL, rollover MUST NOT trigger even if enabled.
    bull_regime = bear_regime.model_copy(
        update={"regime": MarketRegime.BULL, "max_total_exposure": 0.90}
    )
    plans_bull = allocate_orders(signals, summary, bull_regime, cfg_on, FeeConfig())
    buy_bull = [p for p in plans_bull if p.code == "SH511010" and p.action == SignalAction.BUY]
    if buy_bull:
        assert buy_bull[0].target_weight <= 0.105  # defensive_sleeve_cap = 1.0 - 0.90 = 0.10


def test_p1_1_pit_prosperity_factors_zero_lookahead() -> None:
    dates = ["2024-04-29", "2024-04-30", "2025-04-25", "2025-04-28", "2025-04-29"]
    codes = ["SH600000"]
    close_df = pd.DataFrame({"SH600000": [10.0] * len(dates)}, index=dates)
    pit_rows = [
        # 2023Q4 announced 2024-04-20
        {
            "code": "SH600000",
            "report_date": "2023-12-31",
            "announce_date": "2024-04-20",
            "net_profit": 100.0,
            "cfo": 120.0,
            "total_equity": 1000.0,
            "gross_margin": 0.30,
            "roe": 0.10,
            "total_shares": 100.0,
        },
        # 2024Q4 announced 2025-04-28 (must NOT be visible on 2025-04-25!)
        {
            "code": "SH600000",
            "report_date": "2024-12-31",
            "announce_date": "2025-04-28",
            "net_profit": 140.0,
            "cfo": 150.0,
            "total_equity": 1100.0,
            "gross_margin": 0.36,
            "roe": 0.13,
            "total_shares": 100.0,
        },
    ]
    panels = build_pit_fundamental_panels(pit_rows, dates=dates, codes=codes, raw_close=close_df)
    dgm = panels["delta_gross_margin_yoy"]["SH600000"]
    npg = panels["np_yoy_growth_ttm"]["SH600000"]

    # Before 2025-04-28, only 2023Q4 exists -> YoY delta/growth must be NaN (zero lookahead).
    assert pd.isna(dgm.loc["2025-04-25"])
    assert pd.isna(npg.loc["2025-04-25"])
    # On 2025-04-28 and after, 2024Q4 vs 2023Q4 is visible.
    assert abs(float(dgm.loc["2025-04-28"]) - 0.06) < 1e-6
    assert abs(float(npg.loc["2025-04-28"]) - 0.40) < 1e-6


def test_p1_1_ml_head_focused_ranker_and_weighted_regression() -> None:
    rng = np.random.default_rng(7)
    y_win = rng.normal(size=(3, 100))
    sub_mask = np.ones_like(y_win, dtype=bool)
    rel_uni, g_uni = _to_ranker_relevance(y_win, sub_mask, head_focused=False)
    rel_head, g_head = _to_ranker_relevance(y_win, sub_mask, head_focused=True)
    assert g_uni == [100, 100, 100]
    assert g_head == [100, 100, 100]
    # Uniform assigns ~20% to grade 4; head-focused assigns ~3% to grade 4 and ~60% to grade 0.
    assert np.sum(rel_uni == 4) == 60
    assert np.sum(rel_head == 4) == 9
    assert np.sum(rel_head == 0) == 180

    # End-to-end rolling ML execution with head weighting + lower label clipping
    T, N = 140, 20
    dates = [f"2024-{(i // 20) + 1:02d}-{(i % 20) + 1:02d}" for i in range(T)]
    codes = [f"SH60{i:04d}" for i in range(N)]
    rets = rng.normal(0.0005, 0.02, size=(T, N))
    prices = 10.0 * np.exp(np.cumsum(rets, axis=0))
    close_df = pd.DataFrame(prices, index=dates, columns=codes)
    valid_mask = pd.DataFrame(True, index=dates, columns=codes)
    f1 = pd.DataFrame(rng.normal(size=(T, N)), index=dates, columns=codes)
    f2 = pd.DataFrame(rng.normal(size=(T, N)), index=dates, columns=codes)

    out = run_rolling_ml_alpha(
        {"f1": f1, "f2": f2},
        close_df,
        valid_mask,
        horizon_days=5,
        retrain_interval_days=20,
        train_window_days=60,
        min_train_rows=100,
        head_sample_weight_mult=2.5,
        head_label_clip_lower=-1.0,
        head_focused_ranker=True,
    )
    assert out.pred_z.shape == (T, N)
    assert int(out.pred_z.notna().sum().sum()) > 0
