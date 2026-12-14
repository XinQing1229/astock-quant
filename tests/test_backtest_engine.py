from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from astock_quant.backtest import BacktestEngine, compute_backtest_metrics
from astock_quant.config import FeeConfig, load_config
from astock_quant.models import AssetType, OrderSide, TradeRecord, WatchlistItem
from astock_quant.portfolio.fees import calculate_fees


def _make_business_dates(start: date, count: int) -> list[str]:
    dates: list[str] = []
    cur = start
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def _build_bars_from_closes(
    code: str,
    dates: list[str],
    closes: list[float],
    opens: list[float] | None = None,
    volumes: list[float] | None = None,
    suspended_indices: set[int] | None = None,
    adj_factor: float = 1.0,
) -> pd.DataFrame:
    assert len(dates) == len(closes)
    rows = []
    susp = suspended_indices or set()
    for i, (d, c) in enumerate(zip(dates, closes)):
        o = opens[i] if opens is not None else (closes[i - 1] if i > 0 else c)
        is_susp = i in susp
        vol = 0.0 if is_susp else (volumes[i] if volumes is not None else 10000.0)
        if is_susp:
            h = c
            l_px = c
            o = c
        else:
            h = max(o, c) * 1.005
            l_px = min(o, c) * 0.995
        rows.append(
            {
                "code": code,
                "trade_date": d,
                "raw_open": round(o, 4),
                "raw_high": round(h, 4),
                "raw_low": round(l_px, 4),
                "raw_close": round(c, 4),
                "adj_open": round(o * adj_factor, 4),
                "adj_high": round(h * adj_factor, 4),
                "adj_low": round(l_px * adj_factor, 4),
                "adj_close": round(c * adj_factor, 4),
                "adj_factor": adj_factor,
                "volume": vol,
                "amount": round(vol * 100.0 * c, 2),
                "turnover_rate": 1.0,
                "is_suspended": is_susp,
            }
        )
    return pd.DataFrame(rows)


def _build_rally_then_crash_series(
    n_warmup: int = 70,
    n_rally: int = 35,
    n_crash: int = 35,
    base_price: float = 20.0,
) -> tuple[list[str], list[float], list[float], list[float]]:
    """Construct synthetic dates, stock closes, volumes, and bull benchmark closes."""
    total = n_warmup + n_rally + n_crash
    dates = _make_business_dates(date(2024, 1, 2), total)

    closes: list[float] = []
    volumes: list[float] = []
    bench_closes: list[float] = []

    p = base_price
    bp = 3500.0
    for i in range(total):
        if i < n_warmup:
            # Gentle uptrend during warmup so MA20 > MA60 on benchmark
            p *= 1.001 + 0.0005 * np.sin(i / 4.0)
            vol = 10000.0
            bp *= 1.0012
        elif i < n_warmup + n_rally:
            # Strong breakout & rally with elevated volume
            p *= 1.018
            vol = 18000.0
            bp *= 1.002
        else:
            # Sharp reversal & downtrend triggering hard/trailing stop & sell
            p *= 0.975
            vol = 20000.0
            bp *= 0.999
        closes.append(round(p, 4))
        volumes.append(vol)
        bench_closes.append(round(bp, 4))

    return dates, closes, volumes, bench_closes


def test_metrics_direct_calculations_and_fifo_attribution() -> None:
    curve = [
        {"trade_date": "2024-01-02", "equity": 100000.0},
        {"trade_date": "2024-01-03", "equity": 110000.0},
        {"trade_date": "2024-01-04", "equity": 99000.0},  # 10% drawdown from 110k
        {"trade_date": "2024-01-05", "equity": 105000.0},
        {"trade_date": "2024-01-08", "equity": 120000.0},
    ]
    trades = [
        # Trade 1: winning trade (+1980 after 20 fees), held 3 calendar days
        TradeRecord(
            account="backtest",
            trade_date="2024-01-02",
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=100.0,
            gross_amount=10000.0,
            commission=5.0,
            stamp_duty=0.0,
            transfer_fee=0.1,
            total_fee=5.1,
            net_cash_flow=-10005.1,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-01-05",
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=100,
            price=120.0,
            gross_amount=12000.0,
            commission=5.0,
            stamp_duty=6.0,
            transfer_fee=0.12,
            total_fee=11.12,
            net_cash_flow=11988.88,
        ),
        # Trade 2: losing trade (-1010 after fees), held 5 calendar days
        TradeRecord(
            account="backtest",
            trade_date="2024-01-03",
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.BUY,
            shares=1000,
            price=10.0,
            gross_amount=10000.0,
            commission=5.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=5.0,
            net_cash_flow=-10005.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-01-08",
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.SELL,
            shares=1000,
            price=9.0,
            gross_amount=9000.0,
            commission=5.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=5.0,
            net_cash_flow=8995.0,
        ),
    ]

    m = compute_backtest_metrics(
        equity_curve=curve,
        trades=trades,
        initial_capital=100000.0,
        benchmark_return=0.05,
        buy_and_hold_return=0.10,
        ma20_baseline_return=0.08,
    )

    assert m.total_return == pytest.approx(0.20, abs=1e-6)
    assert m.max_drawdown == pytest.approx(0.10, abs=1e-6)
    assert m.final_equity == pytest.approx(120000.0, abs=1e-2)
    assert m.excess_return == pytest.approx(0.15, abs=1e-6)
    assert m.trade_count == 4
    assert m.total_fees == pytest.approx(26.22, abs=1e-2)
    assert m.fee_drag_pct == pytest.approx(26.22 / 100000.0, abs=1e-6)
    assert m.win_rate == pytest.approx(0.5, abs=1e-6)
    assert m.avg_holding_days == pytest.approx(4.0, abs=1e-2)
    # Win = 11988.88 - 10005.10 = 1983.78; Loss = 10005.0 - 8995.0 = 1010.0
    assert m.profit_loss_ratio == pytest.approx(1983.78 / 1010.0, rel=1e-3)
    assert m.calmar_ratio == pytest.approx(m.annual_return / m.max_drawdown, rel=1e-3)
    assert np.isfinite(m.sharpe_ratio)


def test_next_open_vs_next_vwap_fill_modes_and_zero_lookahead() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series()
    # Introduce deliberate open/close gaps so next_open prices differ from next_vwap prices
    opens = [closes[0]] + [round(closes[i - 1] * 1.012, 4) for i in range(1, len(closes))]

    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    sym_df = _build_bars_from_closes(item.code, dates, closes, opens=opens, volumes=volumes)
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    start_date = dates[68]
    with pytest.raises(ValueError, match="Unsupported fill_mode"):
        engine.run(
            items=[item],
            bars_by_code={item.code: sym_df},
            benchmark_df=bench_df,
            start_date=start_date,
            initial_capital=200000.0,
            fill_mode="close",
            profile_name="aggressive",
        )

    res_open = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=start_date,
        initial_capital=200000.0,
        fill_mode="next_open",
        profile_name="aggressive",
    )
    res_vwap = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=start_date,
        initial_capital=200000.0,
        fill_mode="next_vwap",
        profile_name="aggressive",
    )

    assert len(res_open.trades) >= 2
    assert len(res_vwap.trades) >= 2

    first_buy_open = next(t for t in res_open.trades if t.side == OrderSide.BUY)
    first_buy_vwap = next(t for t in res_vwap.trades if t.side == OrderSide.BUY)

    # Both causal modes fill on day t+1; next_open uses raw_open while next_vwap uses amount/(volume*100)
    open_idx = dates.index(first_buy_open.trade_date)
    vwap_idx = dates.index(first_buy_vwap.trade_date)
    assert open_idx == vwap_idx

    slip = cfg.backtest.slippage_rate
    expected_open_px = round(opens[open_idx] * (1.0 + slip), 4)
    expected_vwap_px = round(closes[vwap_idx] * (1.0 + slip), 4)
    assert first_buy_open.price == pytest.approx(expected_open_px, abs=1e-4)
    assert first_buy_vwap.price == pytest.approx(expected_vwap_px, abs=1e-4)
    assert first_buy_open.price != first_buy_vwap.price

    # Zero-lookahead verification: severely corrupt future bars after cutoff_date
    cutoff_idx = 95
    cutoff_date = dates[cutoff_idx]
    corrupted_closes = list(closes)
    corrupted_opens = list(opens)
    for k in range(cutoff_idx + 1, len(corrupted_closes)):
        corrupted_closes[k] = round(corrupted_closes[cutoff_idx] * 0.4, 4)
        corrupted_opens[k] = corrupted_closes[k]
    corrupted_df = _build_bars_from_closes(
        item.code, dates, corrupted_closes, opens=corrupted_opens, volumes=volumes
    )

    res_corrupted = engine.run(
        items=[item],
        bars_by_code={item.code: corrupted_df},
        benchmark_df=bench_df,
        start_date=start_date,
        end_date=cutoff_date,
        initial_capital=200000.0,
        fill_mode="next_open",
        profile_name="aggressive",
    )
    orig_curve_prefix = [pt for pt in res_open.equity_curve if pt["trade_date"] <= cutoff_date]
    orig_trades_prefix = [t for t in res_open.trades if t.trade_date <= cutoff_date]

    assert res_corrupted.equity_curve == orig_curve_prefix
    assert res_corrupted.trades == orig_trades_prefix


def test_t_plus_1_enforcement_blocks_same_day_sell() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(
        n_warmup=70, n_rally=15, n_crash=10
    )
    # First discover which day fills BUY in next_open mode
    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    base_sym_df = _build_bars_from_closes(item.code, dates, closes, volumes=volumes)
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    probe = engine.run(
        items=[item],
        bars_by_code={item.code: base_sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    fill_idx = dates.index(probe.trades[0].trade_date)
    first_sig_idx = fill_idx - 1

    # On fill_idx: open normal (so BUY fills at open), then crash intraday (-9.2%, not limit-down)
    # with a tightened hard_stop_pct (5%) so hard stop triggers on fill_idx close!
    mod_closes = list(closes)
    mod_opens = [closes[0]] + [closes[i - 1] for i in range(1, len(closes))]
    mod_opens[fill_idx] = closes[first_sig_idx]
    mod_closes[fill_idx] = round(closes[first_sig_idx] * 0.908, 4)  # -9.2%, above -9.8% limit-down
    for k in range(fill_idx + 1, len(mod_closes)):
        mod_opens[k] = mod_closes[k - 1]
        mod_closes[k] = round(mod_closes[k - 1] * 0.98, 4)

    sym_df = _build_bars_from_closes(
        item.code, dates, mod_closes, opens=mod_opens, volumes=volumes
    )
    tight_profile = cfg.profiles["aggressive"].model_copy(
        update={"hard_stop_pct": 0.05, "hard_stop_atr_mult": 1.0}
    )

    res = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        profile_override=tight_profile,
    )

    buy_trades = [t for t in res.trades if t.side == OrderSide.BUY]
    sell_trades = [t for t in res.trades if t.side == OrderSide.SELL]
    assert len(buy_trades) >= 1
    assert buy_trades[0].trade_date == dates[fill_idx]

    # T+1 must prevent selling on fill_idx (same day as buy) AND even queueing an executable sell
    # on fill_idx close (so sell cannot occur until after T+1 unlocks on fill_idx + 1).
    assert len(sell_trades) >= 1
    assert sell_trades[0].trade_date > buy_trades[0].trade_date
    for b in buy_trades:
        same_day_sells = [s for s in sell_trades if s.trade_date == b.trade_date]
        assert same_day_sells == []


def test_limit_up_limit_down_and_suspension_skip_trades() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(
        n_warmup=70, n_rally=20, n_crash=20
    )
    item = WatchlistItem(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    # Probe exact BUY and SELL fill days in next_open mode on clean data
    clean_df = _build_bars_from_closes(item.code, dates, closes, volumes=volumes)
    clean_res = engine.run(
        items=[item],
        bars_by_code={item.code: clean_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    buy_fill_idx = dates.index(next(t for t in clean_res.trades if t.side == OrderSide.BUY).trade_date)
    sell_fill_idx = dates.index(next(t for t in clean_res.trades if t.side == OrderSide.SELL).trade_date)

    # 1. Limit-up on buy_fill_idx open in next_open mode skips BUY
    lu_opens = [closes[0]] + [closes[i - 1] for i in range(1, len(closes))]
    lu_opens[buy_fill_idx] = round(closes[buy_fill_idx - 1] * 1.10, 4)
    lu_df = _build_bars_from_closes(item.code, dates, closes, opens=lu_opens, volumes=volumes)
    lu_res = engine.run(
        items=[item],
        bars_by_code={item.code: lu_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert all(
        not (t.side == OrderSide.BUY and t.trade_date == dates[buy_fill_idx])
        for t in lu_res.trades
    )

    # 2. Limit-down on sell_fill_idx open in next_open mode skips SELL on that day, then executes later
    ld_opens = [closes[0]] + [closes[i - 1] for i in range(1, len(closes))]
    ld_closes = list(closes)
    ld_opens[sell_fill_idx] = round(closes[sell_fill_idx - 1] * 0.90, 4)  # -10% limit down open
    ld_closes[sell_fill_idx] = ld_opens[sell_fill_idx]
    ld_opens[sell_fill_idx + 1] = round(ld_closes[sell_fill_idx] * 0.97, 4)  # tradable -3%
    ld_df = _build_bars_from_closes(item.code, dates, ld_closes, opens=ld_opens, volumes=volumes)
    ld_res = engine.run(
        items=[item],
        bars_by_code={item.code: ld_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert all(
        not (t.side == OrderSide.SELL and t.trade_date == dates[sell_fill_idx])
        for t in ld_res.trades
    )
    later_sells = [
        t for t in ld_res.trades if t.side == OrderSide.SELL and t.trade_date > dates[sell_fill_idx]
    ]
    assert len(later_sells) >= 1

    # 3. Suspended day (both is_suspended=True and volume=0) skips BUY and SELL
    susp_df = _build_bars_from_closes(
        item.code,
        dates,
        closes,
        volumes=volumes,
        suspended_indices={buy_fill_idx, sell_fill_idx},
    )
    susp_res = engine.run(
        items=[item],
        bars_by_code={item.code: susp_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert all(t.trade_date not in {dates[buy_fill_idx], dates[sell_fill_idx]} for t in susp_res.trades)


def test_stock_and_etf_fee_deduction_accuracy() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)
    fee_cfg = FeeConfig()

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series()
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    stock_item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    etf_item = WatchlistItem(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        limit_pct=0.10,
        use_market_regime=True,
    )

    stock_df = _build_bars_from_closes(stock_item.code, dates, closes, volumes=volumes)
    etf_df = _build_bars_from_closes(
        etf_item.code, dates, [c / 5.0 for c in closes], volumes=[v * 10.0 for v in volumes]
    )

    stock_res = engine.run(
        items=[stock_item],
        bars_by_code={stock_item.code: stock_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        fee_config=fee_cfg,
    )
    etf_res = engine.run(
        items=[etf_item],
        bars_by_code={etf_item.code: etf_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        fee_config=fee_cfg,
    )

    stock_buys = [t for t in stock_res.trades if t.side == OrderSide.BUY]
    stock_sells = [t for t in stock_res.trades if t.side == OrderSide.SELL]
    assert stock_buys and stock_sells

    for t in stock_res.trades:
        expected = calculate_fees(AssetType.STOCK, t.side, t.gross_amount, fee_cfg)
        assert t.commission == expected.commission
        assert t.stamp_duty == expected.stamp_duty
        assert t.transfer_fee == expected.transfer_fee
        assert t.total_fee == expected.total_fee
        if t.side == OrderSide.BUY:
            assert t.stamp_duty == 0.0
        else:
            assert t.stamp_duty > 0.0

    # Verify cash accounting matches sum of net cash flows exactly
    final_cash_expected = round(200000.0 + sum(t.net_cash_flow for t in stock_res.trades), 2)
    assert stock_res.equity_curve[-1]["cash"] == pytest.approx(final_cash_expected, abs=0.02)

    etf_buys = [t for t in etf_res.trades if t.side == OrderSide.BUY]
    etf_sells = [t for t in etf_res.trades if t.side == OrderSide.SELL]
    assert etf_buys and etf_sells

    for t in etf_res.trades:
        expected = calculate_fees(AssetType.ETF, t.side, t.gross_amount, fee_cfg)
        assert t.stamp_duty == 0.0
        assert t.transfer_fee == 0.0
        assert t.commission == expected.commission
        assert t.total_fee == expected.total_fee

    assert etf_res.metrics.total_fees == pytest.approx(
        round(sum(t.total_fee for t in etf_res.trades), 2), abs=1e-2
    )
    assert etf_res.metrics.fee_drag_pct == pytest.approx(
        etf_res.metrics.total_fees / 200000.0, abs=1e-6
    )


def test_equity_curve_baselines_and_in_out_sample_split() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(
        n_warmup=70, n_rally=40, n_crash=40
    )
    item = WatchlistItem(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        limit_pct=0.10,
        use_market_regime=True,
    )
    sym_df = _build_bars_from_closes(
        item.code, dates, [c / 5.0 for c in closes], volumes=[v * 10.0 for v in volumes]
    )
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    # >= 60 days run: must populate in_sample_metrics & out_of_sample_metrics
    res_long = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],  # 82 trading days
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert len(res_long.equity_curve) >= 60
    required_keys = {
        "trade_date",
        "equity",
        "nav",
        "cash",
        "position_ratio",
        "benchmark_nav",
        "buy_hold_nav",
        "ma20_nav",
        "drawdown",
    }
    for pt in res_long.equity_curve:
        assert required_keys.issubset(pt.keys())
        assert 0.0 <= pt["drawdown"] <= 1.0

    first = res_long.equity_curve[0]
    assert first["benchmark_nav"] == pytest.approx(1.0, abs=1e-6)
    assert first["buy_hold_nav"] == pytest.approx(1.0, abs=1e-6)
    assert first["ma20_nav"] == pytest.approx(1.0, abs=1e-6)

    assert res_long.in_sample_metrics is not None
    assert res_long.out_of_sample_metrics is not None
    # Compounded IS and OOS total returns equal overall total return
    compounded = (
        (1.0 + res_long.in_sample_metrics.total_return)
        * (1.0 + res_long.out_of_sample_metrics.total_return)
        - 1.0
    )
    assert compounded == pytest.approx(res_long.metrics.total_return, abs=1e-4)

    # < 60 days run: IS/OOS metrics remain None
    res_short = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[110],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert len(res_short.equity_curve) < 60
    assert res_short.in_sample_metrics is None
    assert res_short.out_of_sample_metrics is None


def test_run_parameter_sensitivity_returns_six_grid_rows() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(
        n_warmup=70, n_rally=30, n_crash=30
    )
    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    sym_df = _build_bars_from_closes(item.code, dates, closes, volumes=volumes)
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    rows = engine.run_parameter_sensitivity(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        profile_name="aggressive",
    )

    assert len(rows) == 6
    expected_keys = {
        "buy_offset",
        "stop_pct",
        "total_return",
        "annual_return",
        "max_drawdown",
        "sharpe_ratio",
        "trade_count",
    }
    buy_offsets = set()
    stop_pcts = set()
    for row in rows:
        assert expected_keys.issubset(row.keys())
        buy_offsets.add(row["buy_offset"])
        stop_pcts.add(row["stop_pct"])
        assert np.isfinite(row["total_return"])
        assert np.isfinite(row["annual_return"])
        assert 0.0 <= row["max_drawdown"] <= 1.0
        assert np.isfinite(row["sharpe_ratio"])
        assert isinstance(row["trade_count"], int) and row["trade_count"] >= 0

    base_stop = cfg.profiles["aggressive"].hard_stop_pct
    assert buy_offsets == {-4.0, 0.0, 4.0}
    assert stop_pcts == {round(base_stop - 0.02, 4), round(base_stop + 0.02, 4)}


def test_next_open_limit_down_volume_zero_and_gap_up_cash_recheck() -> None:
    cfg = load_config()
    cfg.profiles["aggressive"].max_single_weight = 0.45
    engine = BacktestEngine(cfg)

    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(
        n_warmup=70, n_rally=20, n_crash=20, base_price=50.0
    )
    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)
    clean_df = _build_bars_from_closes(item.code, dates, closes, volumes=volumes)

    clean_res = engine.run(
        items=[item],
        bars_by_code={item.code: clean_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=20000.0,
        fill_mode="next_open",
    )
    buy_fill_idx = dates.index(next(t for t in clean_res.trades if t.side == OrderSide.BUY).trade_date)
    sell_fill_idx = dates.index(next(t for t in clean_res.trades if t.side == OrderSide.SELL).trade_date)

    # Gap up +8% on buy fill open (below 10% limit-up) with tight capital so shares must shrink,
    # and gap down -10% on sell fill open (limit-down) so pending sell is blocked!
    opens = [closes[0]] + [closes[i - 1] for i in range(1, len(closes))]
    opens[buy_fill_idx] = round(closes[buy_fill_idx - 1] * 1.08, 4)
    opens[sell_fill_idx] = round(closes[sell_fill_idx - 1] * 0.90, 4)

    mod_df = _build_bars_from_closes(item.code, dates, closes, opens=opens, volumes=volumes)
    res_open = engine.run(
        items=[item],
        bars_by_code={item.code: mod_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=20000.0,
        fill_mode="next_open",
    )
    assert all(pt["cash"] >= 0.0 for pt in res_open.equity_curve)
    for t in res_open.trades:
        if t.side == OrderSide.BUY:
            assert t.shares % 100 == 0
    assert all(
        not (t.side == OrderSide.SELL and t.trade_date == dates[sell_fill_idx])
        for t in res_open.trades
    )

    # Volume == 0 (even with is_suspended=False) must skip BUY on buy_fill_idx
    zero_vol_df = clean_df.copy()
    zero_vol_df.loc[buy_fill_idx, "volume"] = 0.0
    zero_vol_df.loc[buy_fill_idx, "is_suspended"] = False
    res_zero_vol = engine.run(
        items=[item],
        bars_by_code={item.code: zero_vol_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
    )
    assert all(t.trade_date != dates[buy_fill_idx] for t in res_zero_vol.trades)


def test_metrics_and_engine_empty_and_flat_edge_cases() -> None:
    empty_m = compute_backtest_metrics([], [], initial_capital=100000.0)
    assert empty_m.total_return == 0.0
    assert empty_m.annual_return == 0.0
    assert empty_m.max_drawdown == 0.0
    assert empty_m.sharpe_ratio == 0.0
    assert empty_m.calmar_ratio == 0.0
    assert empty_m.final_equity == 100000.0

    flat_curve = [
        {"trade_date": f"2024-01-{d:02d}", "equity": 100000.0} for d in range(2, 12)
    ]
    flat_m = compute_backtest_metrics(flat_curve, [], initial_capital=100000.0)
    assert flat_m.sharpe_ratio == 0.0
    assert flat_m.max_drawdown == 0.0
    assert flat_m.calmar_ratio == 0.0

    cfg = load_config()
    engine = BacktestEngine(cfg)
    item = WatchlistItem(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
    )
    res_empty = engine.run(
        items=[item],
        bars_by_code={item.code: pd.DataFrame()},
        benchmark_df=pd.DataFrame(),
        start_date="2024-01-01",
        end_date="2024-12-31",
        initial_capital=100000.0,
    )
    assert res_empty.equity_curve == []
    assert res_empty.trades == []
    assert res_empty.metrics.final_equity == 100000.0


def test_extended_metrics_all_win_none_and_regime_breakdown() -> None:
    """Verify all-win profit_loss_ratio=None, Sortino/IR/Alpha/Beta/Turnover, and regime breakdown."""
    from astock_quant.models import TradeRecord

    curve = [
        {"trade_date": f"2024-01-{d:02d}", "equity": 100000.0 + i * 500.0, "benchmark_nav": 1.0 + i * 0.002, "position_ratio": 0.5, "regime": "BULL" if i < 5 else "NEUTRAL"}
        for i, d in enumerate(range(2, 12))
    ]
    all_win_trades = [
        TradeRecord(
            account="backtest",
            trade_date="2024-01-03",
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.BUY,
            shares=10000,
            price=4.0,
            gross_amount=40000.0,
            commission=5.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=5.0,
            net_cash_flow=-40005.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-01-09",
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.SELL,
            shares=10000,
            price=4.4,
            gross_amount=44000.0,
            commission=5.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=5.0,
            net_cash_flow=43995.0,
        ),
    ]
    m = compute_backtest_metrics(curve, all_win_trades, initial_capital=100000.0, benchmark_return=0.018)
    assert m.win_rate == 1.0
    assert m.profit_loss_ratio is None
    assert m.profit_factor is None
    assert m.max_consecutive_losses == 0
    assert m.annual_turnover > 0.0
    assert m.annual_volatility >= 0.0

    from astock_quant.backtest.metrics import compute_regime_breakdown

    bd = compute_regime_breakdown(curve)
    assert "BULL" in bd and "NEUTRAL" in bd
    assert bd["BULL"].days == 5
    assert bd["NEUTRAL"].days == 5
    assert bd["BULL"].total_return > 0.0


def test_vectorized_panel_scores_match_cross_section_exactly() -> None:
    from astock_quant.strategy.alpha_engine import AlphaEngine

    cfg = load_config()
    rng = np.random.default_rng(12345)
    n = 140
    dates = _make_business_dates(date(2024, 1, 2), n)
    items = [
        WatchlistItem(code=f"SH600{i:03d}", name=f"标的{i}", asset_type=AssetType.STOCK)
        for i in range(6)
    ]
    bars_by_code: dict[str, pd.DataFrame] = {}
    for idx, it in enumerate(items):
        closes = [15.0 + idx]
        for _ in range(1, n):
            closes.append(max(1.5, closes[-1] * (1.0 + 0.0005 * (idx - 2) + float(rng.normal(0.0, 0.02)))))
        vols = [float(rng.integers(5000, 50000)) if j % 23 != 0 else 0.0 for j in range(n)]
        bars_by_code[it.code] = _build_bars_from_closes(it.code, dates, closes, volumes=vols)

    bench_df = _build_bars_from_closes("SH000300", dates, [3500.0 * (1.0005 ** i) for i in range(n)])
    alpha = AlphaEngine(cfg)
    target_dt = dates[-5]

    for mode in ("alpha_static", "alpha_static_pit"):
        panel = alpha.compute_panel_scores(
            items=items,
            bars_by_code=bars_by_code,
            benchmark_df=bench_df,
            scoring_mode=mode,
        )
        bds = alpha.score_cross_section(
            items=items,
            bars_by_code=bars_by_code,
            as_of_date=target_dt,
            benchmark_df=bench_df,
            scoring_mode=mode,
        )
        for it in items:
            assert bds[it.code].total_score == pytest.approx(float(panel.total_scores.at[target_dt, it.code]), abs=1e-6)
            assert bds[it.code].trend_quality_score == pytest.approx(
                float(panel.family_scores["trend_quality"].at[target_dt, it.code]), abs=1e-6
            )


def test_numpy_corr_and_allocator_fast_mode_equivalence() -> None:
    from astock_quant.models import AccountSummary, MarketRegime, RegimeStatus, SignalAction
    from astock_quant.portfolio.allocator import allocate_orders
    from astock_quant.portfolio.risk_model import compute_corr_from_returns
    from astock_quant.strategy.indicators import compute_indicators
    from astock_quant.strategy.regime import evaluate_market_regime
    from astock_quant.strategy.scorer import score_symbol

    rng = np.random.default_rng(77)
    ret_mat = rng.normal(0.0, 0.02, size=(60, 5))
    ret_mat[:10, 0] = np.nan
    ret_mat[20:30, 2] = np.nan
    ret_mat[:, 4] = 0.0  # zero variance column
    codes = ["C0", "C1", "C2", "C3", "C4"]

    pd_corr = pd.DataFrame(ret_mat, columns=codes).corr(min_periods=10)
    np_corr = compute_corr_from_returns(ret_mat, codes, min_obs=10)
    assert list(np_corr.columns) == list(pd_corr.columns)
    assert list(np_corr.index) == list(pd_corr.index)
    np.testing.assert_allclose(np_corr.to_numpy(), pd_corr.to_numpy(), atol=1e-12, equal_nan=True)

    cfg = load_config()
    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(n_warmup=70, n_rally=20, n_crash=10)
    bench_df = compute_indicators(_build_bars_from_closes("SH000300", dates, bench_closes))
    regime = evaluate_market_regime(bench_df, cfg.active_risk_profile)
    items = [
        WatchlistItem(code="SH600001", name="A", asset_type=AssetType.STOCK),
        WatchlistItem(code="SZ002594", name="B", asset_type=AssetType.STOCK),
    ]
    sigs = []
    for idx, it in enumerate(items):
        df = compute_indicators(
            _build_bars_from_closes(it.code, dates, [c * (1.0 + 0.05 * idx) for c in closes], volumes=volumes)
        )
        sigs.append(score_symbol(it, df, bench_df, regime, None, cfg, compute_triggers=False))

    summary = AccountSummary(
        account="backtest",
        label="test",
        initial_capital=200000.0,
        cash=200000.0,
        market_value=0.0,
        total_equity=200000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
        positions=[],
    )
    events_full: list = []
    events_fast: list = []
    orders_full = allocate_orders(
        sigs, summary, regime, cfg, FeeConfig(), risk_events=events_full, executable_only=False
    )
    orders_fast = allocate_orders(
        sigs, summary, regime, cfg, FeeConfig(), risk_events=events_fast, executable_only=True
    )
    exec_full = [o for o in orders_full if o.executable]
    assert len(orders_fast) == len(exec_full)
    for of, oq in zip(exec_full, orders_fast):
        assert of.code == oq.code
        assert of.side == oq.side
        assert of.delta_shares == oq.delta_shares
        assert of.ref_price == oq.ref_price
        assert of.est_fee == oq.est_fee
    assert [(e.code, e.rule_name, e.notional_amount) for e in events_full] == [
        (e.code, e.rule_name, e.notional_amount) for e in events_fast
    ]


def test_compare_scoring_and_fill_modes_match_standalone_run() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)
    dates, closes, volumes, bench_closes = _build_rally_then_crash_series(n_warmup=70, n_rally=25, n_crash=25)
    opens = [closes[0]] + [round(closes[i - 1] * 1.005, 4) for i in range(1, len(closes))]
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK)
    sym_df = _build_bars_from_closes(item.code, dates, closes, opens=opens, volumes=volumes)
    bench_df = _build_bars_from_closes("SH000300", dates, bench_closes)

    pit_s, static_s = engine.compare_scoring_modes(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
    )
    pit_ref = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        scoring_mode="alpha_static_pit",
    )
    static_ref = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        scoring_mode="alpha_static",
    )
    assert pit_s.metrics == pit_ref.metrics
    assert static_s.metrics == static_ref.metrics
    assert pit_s.trades == pit_ref.trades
    assert static_s.trades == static_ref.trades

    o_s, v_s = engine.compare_fill_modes(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
    )
    o_ref = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        fill_mode="next_open",
    )
    v_ref = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        fill_mode="next_vwap",
    )
    assert o_s.metrics == o_ref.metrics
    assert v_s.metrics == v_ref.metrics
    assert o_s.trades == o_ref.trades
    assert v_s.trades == v_ref.trades
