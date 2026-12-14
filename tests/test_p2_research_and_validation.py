from __future__ import annotations

import math
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.config import FeeConfig, load_config
from astock_quant.models import AssetType, DailyBar, InstrumentMeta, OrderSide, WatchlistItem
from astock_quant.research.factor_lab import _newey_west_stats, run_factor_research
from astock_quant.research.validation import run_walk_forward_validation
from astock_quant.service import QuantService


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars(
    code: str,
    dates: list[str],
    *,
    drift: float = 0.001,
    vol: float = 0.015,
    seed: int = 1,
    amount_base: float = 8e7,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    closes = [20.0]
    for _ in range(1, len(dates)):
        closes.append(max(2.0, closes[-1] * (1.0 + drift + rng.normal(0.0, vol))))
    rows = []
    for i, (dt, c) in enumerate(zip(dates, closes)):
        o = closes[i - 1] * (1.0 + rng.normal(0.0, 0.003)) if i > 0 else c
        hi = max(o, c) * 1.012
        lo = min(o, c) * 0.988
        rows.append(
            {
                "code": code,
                "trade_date": dt,
                "raw_open": round(o, 4),
                "raw_high": round(hi, 4),
                "raw_low": round(lo, 4),
                "raw_close": round(c, 4),
                "adj_open": round(o, 4),
                "adj_high": round(hi, 4),
                "adj_low": round(lo, 4),
                "adj_close": round(c, 4),
                "adj_factor": 1.0,
                "volume": float(500000 + rng.integers(0, 100000)),
                "amount": float(amount_base * (1.0 + rng.uniform(-0.2, 0.3))),
                "is_suspended": False,
            }
        )
    return pd.DataFrame(rows)


# ============================================================
# [P2-1] Newey-West HAC & Small Cross-Section Isolation
# ============================================================


def test_p2_1_newey_west_hac_and_small_cross_section_isolation() -> None:
    # 1. Positively autocorrelated IC series (overlapping h=20 proxy) -> t_stat_nw < t_naive
    rng = np.random.default_rng(42)
    eps = rng.normal(0.03, 0.04, size=120)
    # Build smooth overlapping 10-period moving average with positive mean
    ac_series = [float(np.mean(eps[i : i + 10])) for i in range(110)]
    mean, nw_std, icir_nw, t_nw, used_lags = _newey_west_stats(ac_series, max_lags=9)
    naive_std = float(np.std(ac_series, ddof=1))
    naive_t = float(np.mean(ac_series)) / (naive_std / math.sqrt(len(ac_series)))

    assert used_lags == 9
    assert nw_std > naive_std
    assert 0.0 < t_nw < naive_t
    assert icir_nw == pytest.approx(mean / nw_std, rel=1e-6)

    # lags=0 must match naive std(ddof=1) & naive t-stat exactly
    _, std0, _, t0, lags0 = _newey_west_stats(ac_series, max_lags=0)
    assert lags0 == 0
    assert std0 == pytest.approx(naive_std, rel=1e-6)
    assert t0 == pytest.approx(naive_t, rel=1e-6)

    # 2. Small cross-section (< 4 symbols) must NOT fall back to pooled IC
    cfg = load_config()
    dates = _biz_dates(date(2024, 1, 2), 110)
    small_items = [
        WatchlistItem(code="SH600001", name="A", asset_type=AssetType.STOCK),
        WatchlistItem(code="SH600002", name="B", asset_type=AssetType.STOCK),
    ]
    bars = {
        "SH600001": _make_bars("SH600001", dates, drift=0.005, seed=1),
        "SH600002": _make_bars("SH600002", dates, drift=-0.002, seed=2),
    }
    bench = _make_bars("SH000300", dates, drift=0.001, seed=9)
    res_small = run_factor_research(
        items=small_items,
        bars_by_code=bars,
        benchmark_dfs={"SH000300": bench},
        config=cfg,
        start_date=dates[65],
        end_date=dates[-1],
    )
    assert all(m.insufficient_cross_section is True for m in res_small.factor_metrics)
    assert all(m.mean_rank_ic == 0.0 and m.valid_cross_section_days == 0 for m in res_small.factor_metrics)
    assert any("禁止静默回退全样本 Pooled IC" in n for n in res_small.notes)


# ============================================================
# [P2-2] Tradable Net Quantiles, Neutralized IC, Decay & Turnover
# ============================================================


def test_p2_2_tradable_net_quantiles_neutralized_ic_decay_and_turnover() -> None:
    cfg = load_config()
    dates = _biz_dates(date(2024, 1, 2), 150)
    items: list[WatchlistItem] = []
    bars_by_code: dict[str, pd.DataFrame] = {}
    instruments: dict[str, InstrumentMeta] = {}

    industries = ["银行", "电子", "医药", "汽车", "化工"]
    for idx in range(15):
        code = f"SH{600100 + idx:06d}"
        ind = industries[idx % len(industries)]
        items.append(WatchlistItem(code=code, name=code, asset_type=AssetType.STOCK, limit_pct=0.10))
        instruments[code] = InstrumentMeta(
            code=code,
            name=code,
            asset_type=AssetType.STOCK,
            industry=ind,
            list_date="2018-01-02",
        )
        df = _make_bars(
            code,
            dates,
            drift=-0.001 + (idx % 5) * 0.0012,
            vol=0.015,
            seed=100 + idx,
            amount_base=4e7 * (1.0 + idx * 0.4),
        )
        # Inject one suspended bar & one limit-up next open to verify tradable filter
        if idx == 0:
            df.loc[80, "volume"] = 0.0
            df.loc[80, "is_suspended"] = True
        if idx == 1:
            prev_c = float(df.loc[84, "raw_close"])
            lu = round(prev_c * 1.10, 2)
            df.loc[85, "raw_open"] = lu
            df.loc[85, "adj_open"] = lu
        bars_by_code[code] = df

    bench_df = _make_bars("SH000300", dates, drift=0.0005, vol=0.008, seed=999)
    res = run_factor_research(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_dfs={"SH000300": bench_df, "SZ399006": bench_df},
        config=cfg,
        start_date=dates[65],
        end_date=dates[-1],
        instruments_by_code=instruments,
        fee_config=FeeConfig(),
        top_k=5,
    )

    assert len(res.factor_metrics) == 15
    assert all(m.insufficient_cross_section is False for m in res.factor_metrics)
    assert all(m.neutralized_mean_rank_ic is not None for m in res.factor_metrics)
    assert all(m.neutralized_t_stat_nw is not None for m in res.factor_metrics)

    # Tradable net quantile returns must deduct cost (net <= gross for Top10%/Top-K)
    assert 20 in res.tradable_quantile_returns
    tq20 = res.tradable_quantile_returns[20]
    assert 0.90 < tq20["tradable_ratio"] < 1.0
    assert tq20["top_10pct_net"] < tq20["top_10pct_gross"]
    assert tq20["top_k_net"] < tq20["top_k_gross"]

    # IC Decay across (1, 3, 5, 10, 20) & factor turnover metrics populated
    assert set(res.ic_decay["total_score"].keys()) == {1, 3, 5, 10, 20}
    to = res.factor_turnover["total_score"]
    assert -1.0 <= to["rank_autocorr_1d"] <= 1.0
    assert 0.0 <= to["top_k_daily_turnover"] <= 1.0
    assert res.verdict != ""


# ============================================================
# [P2-4] Intraday Stop Path Approximation & Execution Gap
# ============================================================


def test_p2_4_intraday_stop_path_and_execution_gap_comparison() -> None:
    cfg = load_config()
    cfg.strategy.enable_pretrade_gate = False
    cfg.profiles["aggressive"].max_single_weight = 0.45
    cfg.profiles["aggressive"].hard_stop_pct = 0.08
    engine = BacktestEngine(cfg)

    dates = _biz_dates(date(2024, 1, 2), 95)
    bench_df = _make_bars("SH000300", dates, drift=0.001, vol=0.003, seed=10)

    # Craft a strong uptrend to trigger BUY on dates[70], then a sharp intraday wick crash
    # on dates[75] (raw_low drops -12% breaching hard stop, raw_close recovers above stop!).
    closes = [20.0 * (1.003 ** i) for i in range(95)]
    opens = [closes[0]] + closes[:-1]
    highs = [c * 1.01 for c in closes]
    lows = [c * 0.99 for c in closes]

    spike_day = 76
    # Close recovers slightly above entry * 0.95, while intraday low drops -14% below hard stop!
    lows[spike_day] = closes[spike_day - 1] * 0.85

    df_sym = pd.DataFrame(
        [
            {
                "code": "SZ002594",
                "trade_date": dt,
                "raw_open": round(opens[i], 4),
                "raw_high": round(highs[i], 4),
                "raw_low": round(lows[i], 4),
                "raw_close": round(closes[i], 4),
                "adj_open": round(opens[i], 4),
                "adj_high": round(highs[i], 4),
                "adj_low": round(lows[i], 4),
                "adj_close": round(closes[i], 4),
                "adj_factor": 1.0,
                "volume": 800000.0,
                "amount": closes[i] * 8e7,
                "is_suspended": False,
            }
            for i, dt in enumerate(dates)
        ]
    )
    items = [WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.20)]

    res_no_stop = engine.run(
        items=items,
        bars_by_code={"SZ002594": df_sym},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        enable_intraday_stop=False,
    )
    res_with_stop = engine.run(
        items=items,
        bars_by_code={"SZ002594": df_sym},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        enable_intraday_stop=True,
    )
    intraday_sells = [t for t in res_with_stop.trades if "intraday_" in t.note]
    assert len(intraday_sells) >= 1
    assert intraday_sells[0].trade_date == dates[spike_day]
    assert all("intraday_" not in t.note for t in res_no_stop.trades)

    # T+1 protection: if low drops on exact buy day (next_open fill day), shares are locked (available=0), so NO intraday sell!
    gap_buy_check = engine.compare_execution_modes(
        items=items,
        bars_by_code={"SZ002594": df_sym},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
    )
    assert len(gap_buy_check.rows) == 4
    assert {r.variant for r in gap_buy_check.rows} == {
        "next_open (次日开盘)",
        "next_open + 盘中止损",
        "next_vwap (次日均价)",
        "next_vwap + 盘中止损",
    }
    assert gap_buy_check.summary != ""


# ============================================================
# [P2-3] Walk-Forward Rolling / Expanding OOS Validation
# ============================================================


def test_p2_3_walk_forward_expanding_and_rolling(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "wf.db")
    cfg.database.auto_backup_enabled = False
    cfg.default_watchlist = []
    cfg.strategy.enable_pretrade_gate = False
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2023, 1, 3), 260)  # > 1 year across 2023-2024
    svc.db.upsert_trading_calendar(dates)
    bench_df = _make_bars("SH000300", dates, drift=0.0006, vol=0.007, seed=11)
    s1_df = _make_bars("SH600036", dates, drift=0.0012, vol=0.012, seed=22)
    s2_df = _make_bars("SZ002594", dates, drift=0.0008, vol=0.014, seed=33)

    for df in (bench_df, s1_df, s2_df):
        bars = [
            DailyBar(
                code=str(r["code"]),
                trade_date=str(r["trade_date"]),
                raw_open=float(r["raw_open"]),
                raw_high=float(r["raw_high"]),
                raw_low=float(r["raw_low"]),
                raw_close=float(r["raw_close"]),
                adj_open=float(r["adj_open"]),
                adj_high=float(r["adj_high"]),
                adj_low=float(r["adj_low"]),
                adj_close=float(r["adj_close"]),
                adj_factor=1.0,
                volume=float(r["volume"]),
                amount=float(r["amount"]),
            )
            for _, r in df.iterrows()
        ]
        svc.db.upsert_bars(bars, source="tencent")

    svc.db.upsert_watchlist_batch(
        [
            WatchlistItem(code="SH600036", name="招商银行", asset_type=AssetType.STOCK),
            WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK),
        ]
    )

    wf_exp = svc.run_walk_forward(
        start_date=dates[0],
        end_date=dates[-1],
        train_days=90,
        test_days=45,
        step_days=45,
        window_mode="expanding",
        fill_mode="next_open",
    )
    assert wf_exp.window_mode == "expanding"
    assert len(wf_exp.windows) >= 3
    # Non-overlapping sequential OOS test periods & continuous expanding train start
    assert wf_exp.windows[0].train_start == dates[0]
    assert wf_exp.windows[1].train_start == dates[0]
    assert wf_exp.windows[1].test_start > wf_exp.windows[0].test_end
    assert len(wf_exp.stitched_equity_curve) == sum(w.trading_days for w in wf_exp.windows)
    assert len(wf_exp.yearly_breakdown) >= 1
    assert len(wf_exp.regime_breakdown) >= 1

    wf_roll = run_walk_forward_validation(
        items=svc.list_watchlist(enabled_only=True),
        bars_by_code={"SH600036": s1_df, "SZ002594": s2_df},
        benchmark_df=bench_df,
        config=cfg,
        start_date=dates[0],
        end_date=dates[-1],
        train_days=90,
        test_days=45,
        step_days=45,
        window_mode="rolling",
    )
    assert wf_roll.window_mode == "rolling"
    # Rolling train start shifts forward per fold!
    assert wf_roll.windows[1].train_start > wf_roll.windows[0].train_start
