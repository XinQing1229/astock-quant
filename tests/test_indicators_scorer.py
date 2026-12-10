from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import AppConfig, load_config
from astock_quant.models import (
    AssetType,
    MarketRegime,
    Position,
    SignalAction,
    WatchlistItem,
)
from astock_quant.strategy import (
    compute_indicators,
    evaluate_market_regime,
    evaluate_risk,
    score_symbol,
)
from astock_quant.strategy.indicators import INDICATOR_COLUMNS


def _make_bars(
    closes: list[float],
    volumes: list[float] | None = None,
    opens: list[float] | None = None,
    highs: list[float] | None = None,
    lows: list[float] | None = None,
    adj_factor: float = 1.0,
    start: date = date(2024, 1, 2),
    code: str = "SZ002594",
    suspended_indices: set[int] | None = None,
) -> pd.DataFrame:
    n = len(closes)
    vols = volumes if volumes is not None else [100_000.0] * n
    op = opens if opens is not None else [closes[max(0, i - 1)] for i in range(n)]
    hi = highs if highs is not None else [max(op[i], closes[i]) * 1.008 for i in range(n)]
    lo = lows if lows is not None else [min(op[i], closes[i]) * 0.992 for i in range(n)]
    susp = suspended_indices or set()

    dates = [(start + timedelta(days=i)).isoformat() for i in range(n)]
    rows = []
    for i in range(n):
        c = float(closes[i])
        o = float(op[i])
        h = float(hi[i])
        l = float(lo[i])
        v = float(vols[i])
        rows.append(
            {
                "code": code,
                "trade_date": dates[i],
                "raw_open": o,
                "raw_high": h,
                "raw_low": l,
                "raw_close": c,
                "adj_open": o * adj_factor,
                "adj_high": h * adj_factor,
                "adj_low": l * adj_factor,
                "adj_close": c * adj_factor,
                "adj_factor": adj_factor,
                "volume": v,
                "amount": c * v * 100.0,
                "is_suspended": i in susp,
            }
        )
    return pd.DataFrame(rows)


def _make_uptrend_closes(n: int = 100, start_price: float = 100.0, daily_growth: float = 0.0035) -> list[float]:
    closes = [start_price]
    for i in range(1, n):
        # Gentle deterministic oscillation around an uptrend
        wave = 0.002 if i % 4 in (1, 2) else -0.001
        closes.append(closes[-1] * (1.0 + daily_growth + wave))
    return closes


def _make_crash_benchmark(n: int = 100) -> pd.DataFrame:
    closes = [4000.0]
    for i in range(1, n):
        if i < 65:
            closes.append(closes[-1] * 0.999)
        else:
            # Steep decline below MA20 < MA60 with ret_10d < -6% and ret_20d < -10%
            closes.append(closes[-1] * 0.988)
    return _make_bars(closes, code="SH000300")


def _make_bull_benchmark(n: int = 100) -> pd.DataFrame:
    closes = _make_uptrend_closes(n=n, start_price=3500.0, daily_growth=0.002)
    return _make_bars(closes, code="SH000300")


@pytest.fixture()
def app_config() -> AppConfig:
    return load_config()


def test_zero_lookahead_indicators_and_scorer(app_config: AppConfig) -> None:
    """Indicators and scores at day T must be bit-for-bit invariant to future bars after T."""
    n_total = 120
    cutoff = 90

    closes = _make_uptrend_closes(n=n_total, start_price=50.0, daily_growth=0.003)
    volumes = [100_000.0 + (i % 7) * 5_000.0 for i in range(n_total)]
    df_full = _make_bars(closes, volumes=volumes, adj_factor=1.25)

    # Mutate future bars after cutoff with extreme price/volume shocks
    df_mutated = df_full.copy()
    df_mutated.loc[cutoff:, ["raw_open", "raw_high", "raw_low", "raw_close"]] *= 8.0
    df_mutated.loc[cutoff:, ["adj_open", "adj_high", "adj_low", "adj_close"]] *= 8.0
    df_mutated.loc[cutoff:, "volume"] *= 50.0

    ind_trunc = compute_indicators(df_full.iloc[:cutoff])
    ind_full = compute_indicators(df_mutated).iloc[:cutoff]

    for col in INDICATOR_COLUMNS:
        assert col in ind_trunc.columns
        np.testing.assert_allclose(
            ind_trunc[col].to_numpy(dtype=float),
            ind_full[col].to_numpy(dtype=float),
            rtol=0.0,
            atol=1e-12,
            equal_nan=True,
            err_msg=f"Lookahead detected in indicator column: {col}",
        )

    # Also test scorer zero-lookahead when benchmark_df has future spiked bars after cutoff
    bench_full = _make_bull_benchmark(n=n_total)
    bench_mutated = bench_full.copy()
    bench_mutated.loc[cutoff:, ["raw_open", "raw_high", "raw_low", "raw_close"]] *= 0.2
    bench_mutated.loc[cutoff:, ["adj_open", "adj_high", "adj_low", "adj_close"]] *= 0.2

    profile = app_config.active_risk_profile
    regime = evaluate_market_regime(bench_full.iloc[:cutoff], profile)
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK)

    sig_clean = score_symbol(
        item=item,
        bars_df=df_full.iloc[:cutoff],
        benchmark_df=bench_full.iloc[:cutoff],
        regime=regime,
        position=None,
        config=app_config,
        compute_triggers=False,
    )
    sig_with_future_bench = score_symbol(
        item=item,
        bars_df=df_mutated.iloc[:cutoff],
        benchmark_df=bench_mutated,
        regime=regime,
        position=None,
        config=app_config,
        compute_triggers=False,
    )

    assert sig_clean.score == sig_with_future_bench.score
    assert sig_clean.action == sig_with_future_bench.action
    assert sig_clean.atr_raw == sig_with_future_bench.atr_raw
    assert sig_clean.breakdown.metrics == sig_with_future_bench.breakdown.metrics


def test_alpha_trend_quality_vs_panic_dump_decoupling(app_config: AppConfig) -> None:
    """Steady uptrend with healthy volume scores markedly higher than erratic volatile dump."""
    base_closes = _make_uptrend_closes(n=85, start_price=100.0, daily_growth=0.004)
    base_vols = [100_000.0] * 85
    bench = _make_bull_benchmark(n=86)
    profile = app_config.active_risk_profile
    regime = evaluate_market_regime(bench, profile)
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK)

    last_c = base_closes[-1]
    steady_closes = base_closes + [last_c * 1.005]
    steady_vols = base_vols + [90_000.0]
    steady_df = _make_bars(steady_closes, volumes=steady_vols)
    sig_steady = score_symbol(item, steady_df, bench, regime, None, app_config, compute_triggers=False)
    assert sig_steady.breakdown.trend_quality_score >= 65.0
    assert sig_steady.score >= 60.0
    assert sig_steady.action == SignalAction.BUY

    # Sudden volatile crash series lowers trend quality and score below BUY threshold
    dump_closes = list(base_closes[:75])
    for i in range(11):
        dump_closes.append(dump_closes[-1] * (0.95 if i % 2 == 0 else 1.02))
    dump_vols = [100_000.0] * 75 + [280_000.0] * 11
    dump_df = _make_bars(dump_closes, volumes=dump_vols)
    sig_dump = score_symbol(item, dump_df, bench, regime, None, app_config, compute_triggers=False)
    assert sig_dump.breakdown.trend_quality_score < sig_steady.breakdown.trend_quality_score - 15.0
    assert sig_dump.score < sig_steady.score - 10.0
    assert sig_dump.action != SignalAction.BUY


def test_regime_crash_blocks_astock_but_allows_gold_etf_exempt(app_config: AppConfig) -> None:
    """A-share CRASH blocks stocks with use_market_regime=True, while Gold ETF (False) can BUY."""
    crash_bench = _make_crash_benchmark(n=90)
    profile = app_config.active_risk_profile
    regime = evaluate_market_regime(crash_bench, profile)

    assert regime.regime == MarketRegime.CRASH
    assert regime.buy_threshold >= 999.0

    # Strong uptrend bars
    strong_closes = _make_uptrend_closes(n=90, start_price=5.0, daily_growth=0.004)
    strong_vols = [200_000.0] * 89 + [360_000.0]
    strong_closes[-1] = strong_closes[-2] * 1.025
    strong_df = _make_bars(strong_closes, volumes=strong_vols)

    stock_item = WatchlistItem(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        use_market_regime=True,
    )
    gold_etf_item = WatchlistItem(
        code="SH518880",
        name="黄金ETF",
        asset_type=AssetType.ETF,
        use_market_regime=False,
    )

    sig_stock = score_symbol(
        stock_item, strong_df, crash_bench, regime, None, app_config, compute_triggers=False
    )
    sig_gold = score_symbol(
        gold_etf_item, strong_df, crash_bench, regime, None, app_config, compute_triggers=False
    )

    assert sig_stock.score >= 70.0
    assert sig_stock.action == SignalAction.WAIT
    assert any("CRASH" in r for r in sig_stock.risk.block_reasons)

    assert sig_gold.score >= 70.0
    assert sig_gold.action == SignalAction.BUY
    assert sig_gold.use_market_regime is False


def test_risk_rules_stops_t1_limits_and_suspension(app_config: AppConfig) -> None:
    """Verify hard stop, trailing stop activation/profit lock, T+1, limit-up/down, and suspension."""
    profile = app_config.profiles["balanced"]  # hard_stop 8%/2.2ATR, trail act 10%, dd 6%/2.0ATR
    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
    )
    prev_row = pd.Series(
        {"raw_open": 100.0, "raw_high": 101.0, "raw_low": 99.0, "raw_close": 100.0, "volume": 100_000.0}
    )

    # 1. Hard stop triggered (by % stop: avg_cost=100, hard_stop_pct=8% -> 92.0; entry_atr=5 -> 100-11=89 -> max=92)
    pos_hard = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=100.0,
        entry_date="2024-03-01",
        entry_atr=5.0,
        peak_price=103.0,
    )
    row_hard = pd.Series(
        {"raw_open": 95.0, "raw_high": 95.5, "raw_low": 91.0, "raw_close": 91.5, "volume": 120_000.0}
    )
    ev_hard = evaluate_risk(item, row_hard, prev_row, pos_hard, profile, atr_raw=4.0)
    assert ev_hard.hard_stop_price == pytest.approx(92.0, abs=1e-4)
    assert ev_hard.hard_stop_triggered is True
    assert ev_hard.trailing_stop_price is None  # peak gain 3% < 10% activate threshold
    assert ev_hard.trailing_stop_triggered is False

    # 2. Trailing stop activated & triggered (symmetric clamp: clamp(2.0 * 4/115, 3.5%, 6%) = 6% -> 108.1)
    # avg_cost=100, peak=115 (+15% >= 10%), atr_raw=4.0
    pos_trail = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=100.0,
        entry_date="2024-03-01",
        entry_atr=3.0,
        peak_price=115.0,
    )
    row_trail_hit = pd.Series(
        {"raw_open": 109.0, "raw_high": 109.5, "raw_low": 106.0, "raw_close": 106.8, "volume": 120_000.0}
    )
    ev_trail = evaluate_risk(item, row_trail_hit, prev_row, pos_trail, profile, atr_raw=4.0)
    assert ev_trail.hard_stop_triggered is False
    assert ev_trail.trailing_stop_price == pytest.approx(108.1, abs=1e-4)
    assert ev_trail.trailing_stop_triggered is True

    # Trailing stop profit floor check (when drawdown cap allows below avg_cost * 1.005, locks >= 100.5)
    pos_trail_floor = pos_trail.model_copy(update={"peak_price": 110.0})
    row_floor = pd.Series(
        {"raw_open": 105.0, "raw_high": 105.5, "raw_low": 100.0, "raw_close": 100.4, "volume": 100_000.0}
    )
    ev_floor_clamped = evaluate_risk(item, row_floor, prev_row, pos_trail_floor, profile, atr_raw=8.0)
    assert ev_floor_clamped.trailing_stop_price == pytest.approx(103.4, abs=1e-4)
    assert ev_floor_clamped.trailing_stop_triggered is True

    wide_profile = profile.model_copy(update={"trailing_drawdown_pct": 0.12})
    ev_floor = evaluate_risk(item, row_floor, prev_row, pos_trail_floor, wide_profile, atr_raw=8.0)
    assert ev_floor.trailing_stop_price == pytest.approx(100.5, abs=1e-4)
    assert ev_floor.trailing_stop_triggered is True

    # 3. T+1 lock
    pos_t1 = pos_hard.model_copy(update={"available_shares": 0})
    row_normal = pd.Series(
        {"raw_open": 100.0, "raw_high": 101.0, "raw_low": 99.5, "raw_close": 100.5, "volume": 100_000.0}
    )
    ev_t1 = evaluate_risk(item, row_normal, prev_row, pos_t1, profile, atr_raw=3.0)
    assert ev_t1.can_sell_today is False
    assert any("T+1" in w for w in ev_t1.warnings)

    # 4. Limit-up blocks buy
    row_limit_up = pd.Series(
        {"raw_open": 105.0, "raw_high": 110.0, "raw_low": 105.0, "raw_close": 109.99, "volume": 200_000.0}
    )
    ev_up = evaluate_risk(item, row_limit_up, prev_row, None, profile, atr_raw=3.0)
    assert ev_up.can_buy_today is False
    assert ev_up.can_sell_today is True
    assert any("涨停" in r for r in ev_up.block_reasons)

    # 5. Limit-down blocks sell
    row_limit_down = pd.Series(
        {"raw_open": 95.0, "raw_high": 95.0, "raw_low": 90.0, "raw_close": 90.01, "volume": 50_000.0}
    )
    ev_down = evaluate_risk(item, row_limit_down, prev_row, pos_hard, profile, atr_raw=3.0)
    assert ev_down.can_sell_today is False
    assert any("触及跌停，当日可能无法卖出" in w for w in ev_down.warnings)

    # 6. Suspension blocks both buy & sell
    row_susp = pd.Series(
        {"raw_open": 100.0, "raw_high": 100.0, "raw_low": 100.0, "raw_close": 100.0, "volume": 0.0}
    )
    ev_susp = evaluate_risk(item, row_susp, prev_row, pos_hard, profile, atr_raw=3.0)
    assert ev_susp.can_buy_today is False
    assert ev_susp.can_sell_today is False
    assert any("停牌" in r for r in ev_susp.block_reasons)


def test_next_day_trigger_prices_and_bounds(app_config: AppConfig) -> None:
    """Next-day buy/sell trigger scan returns valid prices inside [-9%, +9%] bounds."""
    closes = _make_uptrend_closes(n=85, start_price=100.0, daily_growth=0.0025)
    # Mild pullback right near MA20 so upward move triggers BUY and downward move hits hard stop/SELL
    for _ in range(5):
        closes.append(closes[-1] * 0.992)
    bars_df = _make_bars(closes)
    bench_df = _make_bull_benchmark(n=len(closes))
    profile = app_config.profiles["balanced"]
    regime = evaluate_market_regime(bench_df, profile)
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10)

    latest_price = closes[-1]
    # Held position whose hard stop (~92% of cost) sits inside [-9%, +9%]
    pos = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=500,
        available_shares=500,
        avg_cost=latest_price * 1.04,
        entry_date="2024-03-01",
        entry_atr=latest_price * 0.025,
        peak_price=latest_price * 1.06,
    )

    sig = score_symbol(
        item=item,
        bars_df=bars_df,
        benchmark_df=bench_df,
        regime=regime,
        position=pos,
        config=app_config,
        profile=profile,
        compute_triggers=True,
    )

    lo_bound = latest_price * 0.909
    hi_bound = latest_price * 1.091

    assert sig.next_buy_trigger_price is not None
    assert sig.next_sell_trigger_price is not None
    assert lo_bound <= sig.next_buy_trigger_price <= hi_bound
    assert lo_bound <= sig.next_sell_trigger_price <= hi_bound
    assert sig.next_sell_trigger_price < sig.next_buy_trigger_price

    # compute_triggers=False disables scanning
    sig_no_trig = score_symbol(
        item=item,
        bars_df=bars_df,
        benchmark_df=bench_df,
        regime=regime,
        position=pos,
        config=app_config,
        profile=profile,
        compute_triggers=False,
    )
    assert sig_no_trig.next_buy_trigger_price is None
    assert sig_no_trig.next_sell_trigger_price is None


def test_short_history_and_empty_benchmark_graceful(app_config: AppConfig) -> None:
    """Short bars (< min_history_bars) return WAIT with warning; empty benchmark defaults to NEUTRAL."""
    profile = app_config.active_risk_profile

    empty_regime = evaluate_market_regime(pd.DataFrame(), profile)
    assert empty_regime.regime == MarketRegime.NEUTRAL
    assert empty_regime.max_total_exposure == profile.regime_exposure["NEUTRAL"]

    short_bench = _make_bars([3500.0 + i for i in range(25)], code="SH000300")
    short_regime = evaluate_market_regime(short_bench, profile)
    assert short_regime.regime == MarketRegime.NEUTRAL

    short_bars = _make_bars([10.0 + 0.1 * i for i in range(30)], code="SH510300")
    item = WatchlistItem(code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF)
    sig = score_symbol(item, short_bars, short_bench, short_regime, None, app_config)
    assert sig.action == SignalAction.WAIT
    assert sig.score == 0.0
    assert any("历史K线不足" in w for w in sig.risk.warnings)


def test_all_four_market_regimes_and_held_hysteresis(app_config: AppConfig) -> None:
    """Verify BULL / NEUTRAL / BEAR / CRASH regime states and held-position hysteresis."""
    profile = app_config.active_risk_profile

    # BULL
    bull_df = _make_bull_benchmark(n=90)
    assert evaluate_market_regime(bull_df, profile).regime == MarketRegime.BULL

    # BEAR (slow drift down: close < ma20 < ma60, but ret_10d > -6% and ret_20d > -10%)
    bear_closes = [4000.0]
    for _ in range(89):
        bear_closes.append(bear_closes[-1] * 0.9975)  # ~-2.5% over 10d, ~-4.9% over 20d
    bear_df = _make_bars(bear_closes, code="SH000300")
    assert evaluate_market_regime(bear_df, profile).regime == MarketRegime.BEAR

    # NEUTRAL (rebound above MA20 while MA20 still below MA60, or dip below MA20 while MA20 > MA60)
    neutral_closes = _make_uptrend_closes(n=85, start_price=3500.0, daily_growth=0.002)
    for _ in range(5):
        neutral_closes.append(neutral_closes[-1] * 0.992)  # close < ma20 while ma20 > ma60
    neutral_df = _make_bars(neutral_closes, code="SH000300")
    assert evaluate_market_regime(neutral_df, profile).regime == MarketRegime.NEUTRAL

    # Held hysteresis: mediocre stock (score between sell_threshold and buy_threshold) -> HOLD
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK)
    neutral_stock = _make_bars([100.0 + 1.2 * np.sin(i / 4.0) for i in range(90)])
    regime_neutral = evaluate_market_regime(neutral_df, profile)
    pos = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=500,
        available_shares=500,
        avg_cost=100.0,
        entry_date="2024-03-01",
        entry_atr=2.0,
        peak_price=102.0,
    )
    sig_hold = score_symbol(
        item, neutral_stock, neutral_df, regime_neutral, pos, app_config, compute_triggers=False
    )
    assert sig_hold.action == SignalAction.HOLD

    # Appended live intraday row on precomputed indicators triggers recompute (no NaN leak)
    precomputed = compute_indicators(neutral_stock.iloc[:-1])
    appended = pd.concat([precomputed, neutral_stock.iloc[[-1]]], ignore_index=True)
    sig_live = score_symbol(
        item, appended, neutral_df, regime_neutral, pos, app_config, compute_triggers=False
    )
    assert sig_live.score == sig_hold.score
    assert sig_live.action == sig_hold.action


def test_symmetric_stop_floor_and_alpha_causal_scoring(app_config: AppConfig) -> None:
    """Verify low-vol ETF hard stop floor clamp, ETF premium block, and AlphaEngine causal scoring."""
    profile = app_config.profiles["balanced"]
    etf_item = WatchlistItem(
        code="SH518880",
        name="黄金ETF",
        asset_type=AssetType.ETF,
        limit_pct=0.10,
        use_market_regime=False,
    )
    pos_etf = Position(
        account="paper",
        code="SH518880",
        name="黄金ETF",
        asset_type=AssetType.ETF,
        total_shares=1000,
        available_shares=1000,
        avg_cost=5.0,
        entry_date="2025-01-02",
        entry_atr=0.03,
        peak_price=5.0,
    )
    prev_row = pd.Series(
        {"raw_open": 5.0, "raw_high": 5.02, "raw_low": 4.98, "raw_close": 5.0, "volume": 100000.0}
    )
    curr_row = pd.Series(
        {"raw_open": 4.88, "raw_high": 4.90, "raw_low": 4.85, "raw_close": 4.86, "volume": 100000.0}
    )

    ev = evaluate_risk(
        etf_item,
        curr_row,
        prev_row,
        pos_etf,
        profile,
        atr_raw=0.03,
        etf_premium_rate=0.045,
        etf_max_premium_rate=0.03,
    )
    assert ev.hard_stop_price == pytest.approx(5.0 * (1.0 - 0.04), abs=1e-4)
    assert ev.hard_stop_triggered is False
    assert ev.can_buy_today is False
    assert any("溢价率过高" in r for r in ev.block_reasons)

    closes = _make_uptrend_closes(n=95, start_price=10.0, daily_growth=0.002)
    df = _make_bars(closes, code="SH518880")
    ind_full = compute_indicators(df)
    cutoff = 85
    ind_trunc = compute_indicators(df.iloc[:cutoff])
    for col in ("atr_pct_rank60", "vol_rank60", "bias20_atr", "ret_1d_atr", "ret_20d_atr"):
        assert ind_full[col].iloc[cutoff - 1] == pytest.approx(ind_trunc[col].iloc[-1], abs=1e-9)

    bench_df = _make_bull_benchmark(n=95)
    regime = evaluate_market_regime(bench_df, profile)
    sig_static = score_symbol(
        etf_item,
        df,
        bench_df,
        regime,
        None,
        app_config,
        profile,
        compute_triggers=False,
        scoring_mode="alpha_static",
    )
    sig_pit = score_symbol(
        etf_item,
        df,
        bench_df,
        regime,
        None,
        app_config,
        profile,
        compute_triggers=False,
        scoring_mode="alpha_static_pit",
    )
    assert sig_static.scoring_mode == "alpha_static"
    assert sig_pit.scoring_mode == "alpha_static_pit"
    assert "composite_z" in sig_static.breakdown.metrics
    assert sig_static.score > 55.0

