from __future__ import annotations

from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.backtest.metrics import compute_backtest_metrics
from astock_quant.config import load_config
from astock_quant.data.corporate_actions import (
    calc_ex_reference_price,
    infer_corporate_actions_from_bars,
    merge_corporate_actions,
)
from astock_quant.models import AssetType, CorporateAction, OrderSide, TradeRecord, WatchlistItem
from astock_quant.service import QuantService


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def test_infer_additive_dividend_and_split_without_false_positives() -> None:
    """Verify additive-dividend stocks and ETF splits are detected with zero spurious events."""
    dates = _biz_dates(date(2024, 1, 2), 60)
    rng = np.random.default_rng(7)
    m_true = 5.0
    d_true = 100.0
    raw_closes = [1000.0]
    for _ in range(1, len(dates)):
        raw_closes.append(round(raw_closes[-1] * (1.0 + rng.normal(0.0, 0.015)), 2))

    ex_div_idx = 20
    split_idx = 40
    div_amount = 20.0
    split_mult = 1.4  # 10转4

    rows = []
    for i, dt in enumerate(dates):
        if i == ex_div_idx:
            # Ex-dividend drop in raw price while cumulative additive D increases
            raw_closes[i:] = [round(c - div_amount, 2) for c in raw_closes[i:]]
            d_true += m_true * div_amount
        if i == split_idx:
            # Split drop in raw price while slope M multiplies by 1.4
            raw_closes[i:] = [round(c / split_mult, 2) for c in raw_closes[i:]]
            m_true *= split_mult

        rc = raw_closes[i]
        ro = round(rc * 0.995, 2)
        rh = round(rc * 1.015, 2)
        rl = round(rc * 0.985, 2)
        ac = round(m_true * rc + d_true, 4)
        ao = round(m_true * ro + d_true, 4)
        ah = round(m_true * rh + d_true, 4)
        al = round(m_true * rl + d_true, 4)
        rows.append(
            {
                "code": "SH600519",
                "trade_date": dt,
                "raw_open": ro,
                "raw_high": rh,
                "raw_low": rl,
                "raw_close": rc,
                "adj_open": ao,
                "adj_high": ah,
                "adj_low": al,
                "adj_close": ac,
                "adj_factor": ac / rc,
                "volume": 50000.0,
                "amount": 5000000.0,
                "is_suspended": False,
            }
        )

    df = pd.DataFrame(rows)
    actions = infer_corporate_actions_from_bars("SH600519", df)
    by_date = {a.ex_date: a for a in actions}

    assert set(by_date.keys()) == {dates[ex_div_idx], dates[split_idx]}
    assert by_date[dates[ex_div_idx]].cash_dividend_per_share == pytest.approx(div_amount, abs=0.2)
    assert by_date[dates[ex_div_idx]].bonus_shares_ratio == pytest.approx(0.0, abs=1e-4)
    assert by_date[dates[split_idx]].bonus_shares_ratio == pytest.approx(0.4, abs=0.01)


def test_infer_multiplicative_fallback_and_merge_priority() -> None:
    """Verify BaoStock pure-multiplicative fallback, calc_ex_reference_price, and manual override."""
    dates = _biz_dates(date(2025, 1, 2), 10)
    rows = []
    af = 1.0
    for i, dt in enumerate(dates):
        rc = 20.0
        if i == 5:
            af = 1.5  # 10送转5
            rc = round(20.0 / 1.5, 2)
        rows.append(
            {
                "code": "SZ002594",
                "trade_date": dt,
                "raw_open": rc,
                "raw_high": rc * 1.01,
                "raw_low": rc * 0.99,
                "raw_close": rc,
                "adj_open": rc * af,
                "adj_high": rc * 1.01 * af,
                "adj_low": rc * 0.99 * af,
                "adj_close": rc * af,
                "adj_factor": af,
                "volume": 10000.0,
                "amount": 2000000.0,
                "is_suspended": False,
            }
        )
    df = pd.DataFrame(rows)
    inferred = infer_corporate_actions_from_bars("SZ002594", df)
    assert len(inferred) == 1
    assert inferred[0].ex_date == dates[5]
    assert inferred[0].bonus_shares_ratio == pytest.approx(0.5, abs=0.02)

    manual = CorporateAction(
        code="SZ002594",
        ex_date=dates[5],
        cash_dividend_per_share=0.5,
        bonus_shares_ratio=0.5,
        source="manual",
        note="手工校准",
    )
    merged = merge_corporate_actions(inferred, [manual])
    assert merged[dates[5]].source == "manual"
    assert calc_ex_reference_price(30.5, merged[dates[5]]) == pytest.approx(20.0, abs=1e-4)


def test_backtest_handles_split_and_dividend_without_false_stop() -> None:
    """Crossing a 10-for-10 split + cash dividend in backtest must NOT trigger hard stop or NAV cliff."""
    cfg = load_config()
    cfg.strategy.enable_drawdown_guard = False
    engine = BacktestEngine(cfg)

    dates = _biz_dates(date(2024, 1, 2), 100)
    ex_idx = 80
    # Smooth uptrend in adj_close from 20 -> 35
    adj_closes = [20.0 * (1.0055 ** i) for i in range(len(dates))]
    bench_closes = [3500.0 * (1.001 ** i) for i in range(len(dates))]

    # Split 1-for-2 (bonus_shares_ratio = 1.0) + cash dividend 0.5/share on ex_idx
    rows = []
    for i, dt in enumerate(dates):
        ac = adj_closes[i]
        if i < ex_idx:
            rc = ac
            m = 1.0
            d = 0.0
        else:
            m = 2.0
            d = 1.0  # D = 1.0 (0.5/share * m=2 or raw drop)
            rc = (ac - 1.0) / 2.0
        rows.append(
            {
                "code": "SZ000001",
                "trade_date": dt,
                "raw_open": round(rc * 0.998, 4),
                "raw_high": round(rc * 1.01, 4),
                "raw_low": round(rc * 0.99, 4),
                "raw_close": round(rc, 4),
                "adj_open": round(ac * 0.998, 4),
                "adj_high": round(ac * 1.01, 4),
                "adj_low": round(ac * 0.99, 4),
                "adj_close": round(ac, 4),
                "adj_factor": ac / rc,
                "volume": 500000.0 if i < 70 else 800000.0,
                "amount": 1e8,
                "is_suspended": False,
            }
        )
    sym_df = pd.DataFrame(rows)
    bench_df = pd.DataFrame(
        [
            {
                "code": "SH000300",
                "trade_date": dt,
                "raw_open": c,
                "raw_high": c * 1.005,
                "raw_low": c * 0.995,
                "raw_close": c,
                "adj_open": c,
                "adj_high": c * 1.005,
                "adj_low": c * 0.995,
                "adj_close": c,
                "adj_factor": 1.0,
                "volume": 1e8,
                "amount": 1e10,
                "is_suspended": False,
            }
            for dt, c in zip(dates, bench_closes)
        ]
    )
    item = WatchlistItem(
        code="SZ000001",
        name="测试送转股",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    res = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        corporate_actions_by_code={
            item.code: {
                dates[ex_idx]: CorporateAction(
                    code=item.code,
                    ex_date=dates[ex_idx],
                    cash_dividend_per_share=0.5,
                    bonus_shares_ratio=1.0,
                    source="manual",
                )
            }
        },
    )

    assert any(t.side == OrderSide.BUY and t.trade_date < dates[ex_idx] for t in res.trades)
    # Must NOT sell on ex-dividend / split date due to false hard stop
    assert all(
        not (t.side == OrderSide.SELL and t.trade_date == dates[ex_idx])
        for t in res.trades
    )
    # Check equity curve stays smooth across ex_idx (no >20% artificial crash)
    nav_by_dt = {pt["trade_date"]: pt["nav"] for pt in res.equity_curve}
    assert nav_by_dt[dates[ex_idx]] > nav_by_dt[dates[ex_idx - 1]] * 0.95


def test_service_detects_and_applies_pending_corporate_action(tmp_path) -> None:
    """QuantService detects unapplied corporate actions on open holdings and applies them once."""
    db_path = tmp_path / "ca_service.db"
    cfg = load_config()
    service = QuantService(config=cfg, db_path=db_path)
    service.init_workspace(seed_watchlist=False)
    service.add_watchlist_symbol("600519", name="贵州茅台", lookup_name=False)

    dates = _biz_dates(date(2025, 1, 2), 80)
    bench_bars = []
    stock_bars = []
    from astock_quant.models import DailyBar

    for i, dt in enumerate(dates):
        bc = 3500.0 + i * 2.0
        bench_bars.append(
            DailyBar(
                code="SH000300",
                trade_date=dt,
                raw_open=bc,
                raw_high=bc + 5,
                raw_low=bc - 5,
                raw_close=bc,
                adj_open=bc,
                adj_high=bc + 5,
                adj_low=bc - 5,
                adj_close=bc,
                adj_factor=1.0,
                volume=1e8,
                amount=1e10,
            )
        )
        rc = 1500.0 if i < 75 else 1480.0
        ac = 1500.0 if i < 75 else 1500.0  # +20 dividend
        stock_bars.append(
            DailyBar(
                code="SH600519",
                trade_date=dt,
                raw_open=rc,
                raw_high=rc + 10,
                raw_low=rc - 10,
                raw_close=rc,
                adj_open=ac,
                adj_high=ac + 10,
                adj_low=ac - 10,
                adj_close=ac,
                adj_factor=ac / rc,
                volume=50000.0,
                amount=5e7,
            )
        )

    service.db.upsert_bars(bench_bars)
    service.db.upsert_bars(stock_bars)
    service.db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600519",
                ex_date=dates[75],
                cash_dividend_per_share=20.0,
                bonus_shares_ratio=0.0,
                source="manual",
            )
        ]
    )
    service.ledger.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=100,
        avg_cost=1500.0,
        entry_date=dates[70],
        set_cash=50000.0,
    )

    rep1 = service.generate_decision(account="paper", mode="review", save_report=False, update_nav=False)
    assert len(rep1.pending_corporate_actions) == 1
    assert rep1.pending_corporate_actions[0].ex_date == dates[75]

    updated = service.apply_pending_corporate_action("paper", "SH600519", dates[75])
    assert updated is not None
    assert updated.avg_cost == pytest.approx(1480.0, abs=1e-4)

    rep2 = service.generate_decision(account="paper", mode="review", save_report=False, update_nav=False)
    assert rep2.pending_corporate_actions == []


def test_closed_trade_stats_adjust_for_split_and_dividend() -> None:
    """FIFO win_rate, profit_loss_ratio, and profit_factor must reflect splits and cash dividends."""
    trades = [
        # Trade A: buy 1000 @ 100 -> 10-for-10 split + 2.0/sh div -> sell 2000 @ 55
        # True PnL = 2000*55 + 1000*2 - 1000*100 = +12,000
        TradeRecord(
            account="backtest",
            trade_date="2024-05-10",
            code="SZ000001",
            name="送转股A",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=1000,
            price=100.0,
            gross_amount=100000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=-100000.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-05-20",
            code="SZ000001",
            name="送转股A",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=2000,
            price=55.0,
            gross_amount=110000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=110000.0,
        ),
        # Trade B: buy 1000 @ 100 -> 10-for-10 split -> sell 2000 @ 47
        # True PnL = 2000*47 - 1000*100 = -6,000
        TradeRecord(
            account="backtest",
            trade_date="2024-06-03",
            code="SH600001",
            name="送转股B",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=1000,
            price=100.0,
            gross_amount=100000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=-100000.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-06-13",
            code="SH600001",
            name="送转股B",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=2000,
            price=47.0,
            gross_amount=94000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=94000.0,
        ),
    ]
    actions = {
        "SZ000001": {
            "2024-05-15": CorporateAction(
                code="SZ000001",
                ex_date="2024-05-15",
                cash_dividend_per_share=2.0,
                bonus_shares_ratio=1.0,
                source="manual",
            )
        },
        "SH600001": {
            "2024-06-07": CorporateAction(
                code="SH600001",
                ex_date="2024-06-07",
                cash_dividend_per_share=0.0,
                bonus_shares_ratio=1.0,
                source="manual",
            )
        },
    }
    curve = [
        {"trade_date": "2024-05-10", "equity": 200000.0, "benchmark_nav": 1.0},
        {"trade_date": "2024-06-13", "equity": 206000.0, "benchmark_nav": 1.0},
    ]

    m = compute_backtest_metrics(
        equity_curve=curve,
        trades=trades,
        initial_capital=200000.0,
        corporate_actions_by_code=actions,
    )
    assert m.win_rate == pytest.approx(0.5, abs=1e-6)
    assert m.profit_loss_ratio == pytest.approx(2.0, abs=1e-4)
    assert m.profit_factor == pytest.approx(2.0, abs=1e-4)
    assert m.max_consecutive_losses == 1
    assert m.avg_holding_days == pytest.approx(10.0, abs=1e-2)


def test_closed_trade_stats_ex_date_buy_and_fractional_multi_lot() -> None:
    """Buying on ex_date must not receive that day's split; multi-lot fractional splits conserve shares."""
    trades = [
        # Bought ON ex_date 2024-05-15 at post-split price 50, sold at 49 -> must be a loss (-1000)
        TradeRecord(
            account="backtest",
            trade_date="2024-05-15",
            code="SZ000002",
            name="除权日买入",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=1000,
            price=50.0,
            gross_amount=50000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=-50000.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-05-20",
            code="SZ000002",
            name="除权日买入",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=1000,
            price=49.0,
            gross_amount=49000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=49000.0,
        ),
        # Two separate lots (100 + 100) crossing fractional 10-for-3.33 split -> round(200*1.333)=267 shares
        # Cash div 1.0/sh -> +200. Sell all 267 @ 80 -> 21,360 + 200 - 20,000 = +1,560
        TradeRecord(
            account="backtest",
            trade_date="2024-07-01",
            code="SH600002",
            name="多批次非整数送转",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=100.0,
            gross_amount=10000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=-10000.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-07-02",
            code="SH600002",
            name="多批次非整数送转",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=100.0,
            gross_amount=10000.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=-10000.0,
        ),
        TradeRecord(
            account="backtest",
            trade_date="2024-07-10",
            code="SH600002",
            name="多批次非整数送转",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=267,
            price=80.0,
            gross_amount=21360.0,
            commission=0.0,
            stamp_duty=0.0,
            transfer_fee=0.0,
            total_fee=0.0,
            net_cash_flow=21360.0,
        ),
    ]
    actions = {
        "SZ000002": {
            "2024-05-15": CorporateAction(
                code="SZ000002",
                ex_date="2024-05-15",
                cash_dividend_per_share=1.0,
                bonus_shares_ratio=1.0,
                source="manual",
            )
        },
        "SH600002": {
            "2024-07-05": CorporateAction(
                code="SH600002",
                ex_date="2024-07-05",
                cash_dividend_per_share=1.0,
                bonus_shares_ratio=0.333,
                source="manual",
            )
        },
    }
    curve = [
        {"trade_date": "2024-05-15", "equity": 100000.0, "benchmark_nav": 1.0},
        {"trade_date": "2024-07-10", "equity": 100560.0, "benchmark_nav": 1.0},
    ]

    m = compute_backtest_metrics(
        equity_curve=curve,
        trades=trades,
        initial_capital=100000.0,
        corporate_actions_by_code=actions,
    )
    assert m.win_rate == pytest.approx(0.5, abs=1e-6)
    assert m.profit_loss_ratio == pytest.approx(1560.0 / 1000.0, abs=1e-4)
    assert m.profit_factor == pytest.approx(1560.0 / 1000.0, abs=1e-4)


def test_backtest_closed_trade_win_rate_across_split_and_exit() -> None:
    """End-to-end backtest: profitable position held through 10-for-10 split and later exited must count as a win."""
    cfg = load_config()
    cfg.strategy.enable_drawdown_guard = False
    cfg.strategy.alpha_ema_span = 5
    cfg.strategy.rebalance_deadband = 0.04
    cfg.profiles["aggressive"].hard_stop_pct = 0.11
    cfg.profiles["aggressive"].hard_stop_atr_mult = 3.0
    engine = BacktestEngine(cfg)

    dates = _biz_dates(date(2024, 1, 2), 115)
    ex_idx = 80
    peak_idx = 98
    adj_closes: list[float] = []
    px = 20.0
    for i in range(len(dates)):
        if i <= peak_idx:
            px = 20.0 * (1.008 ** i)
        else:
            # Pullback from peak to trigger trailing stop / score exit while still well above entry
            px = px * 0.985
        adj_closes.append(px)
    bench_closes = [3500.0 * (1.001 ** i) for i in range(len(dates))]

    rows = []
    for i, dt in enumerate(dates):
        ac = adj_closes[i]
        if i < ex_idx:
            rc = ac
        else:
            rc = (ac - 1.0) / 2.0
        rows.append(
            {
                "code": "SZ000001",
                "trade_date": dt,
                "raw_open": round(rc * 0.998, 4),
                "raw_high": round(rc * 1.01, 4),
                "raw_low": round(rc * 0.99, 4),
                "raw_close": round(rc, 4),
                "adj_open": round(ac * 0.998, 4),
                "adj_high": round(ac * 1.01, 4),
                "adj_low": round(ac * 0.99, 4),
                "adj_close": round(ac, 4),
                "adj_factor": ac / rc,
                "volume": 500000.0 if i < 70 else 800000.0,
                "amount": 1e8,
                "is_suspended": False,
            }
        )
    sym_df = pd.DataFrame(rows)
    bench_df = pd.DataFrame(
        [
            {
                "code": "SH000300",
                "trade_date": dt,
                "raw_open": c,
                "raw_high": c * 1.005,
                "raw_low": c * 0.995,
                "raw_close": c,
                "adj_open": c,
                "adj_high": c * 1.005,
                "adj_low": c * 0.995,
                "adj_close": c,
                "adj_factor": 1.0,
                "volume": 1e8,
                "amount": 1e10,
                "is_suspended": False,
            }
            for dt, c in zip(dates, bench_closes)
        ]
    )
    item = WatchlistItem(
        code="SZ000001",
        name="测试送转止盈",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    res = engine.run(
        items=[item],
        bars_by_code={item.code: sym_df},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="next_open",
        corporate_actions_by_code={
            item.code: {
                dates[ex_idx]: CorporateAction(
                    code=item.code,
                    ex_date=dates[ex_idx],
                    cash_dividend_per_share=0.5,
                    bonus_shares_ratio=1.0,
                    source="manual",
                )
            }
        },
    )

    assert any(t.side == OrderSide.BUY and t.trade_date < dates[ex_idx] for t in res.trades)
    assert any(t.side == OrderSide.SELL and t.trade_date > dates[ex_idx] for t in res.trades)
    assert res.metrics.total_return > 0.0
    assert res.metrics.win_rate == 1.0
    assert res.metrics.max_consecutive_losses == 0


def test_infer_skips_constant_adj_factor_jump_and_handles_etf_1to5_split() -> None:
    """Constant adj_factor bars with large price jumps must not fabricate dividends; 1-to-5 ETF split infers once."""
    dates = _biz_dates(date(2022, 1, 4), 20)
    rows = []
    af = 1.0
    for i, dt in enumerate(dates):
        if i < 5:
            rc = 5.0 + i * 0.05
        elif i == 5:
            af = 5.0  # 1-to-5 ETF split (bonus_shares_ratio = 4.0)
            rc = 1.05
        elif i == 12:
            # +20% surge with unchanged adj_factor -> must NOT fabricate a cash dividend
            rc = 1.30
        else:
            rc = 1.05 + (i - 5) * 0.01
        rows.append(
            {
                "code": "SH513100",
                "trade_date": dt,
                "raw_open": round(rc * 0.995, 4),
                "raw_high": round(rc * 1.01, 4),
                "raw_low": round(rc * 0.99, 4),
                "raw_close": round(rc, 4),
                "adj_open": round(rc * 0.995 * af, 6),
                "adj_high": round(rc * 1.01 * af, 6),
                "adj_low": round(rc * 0.99 * af, 6),
                "adj_close": round(rc * af, 6),
                "adj_factor": af,
                "volume": 100000.0,
                "amount": 500000.0,
                "is_suspended": False,
            }
        )
    df = pd.DataFrame(rows)
    actions = infer_corporate_actions_from_bars("SH513100", df)
    assert len(actions) == 1
    assert actions[0].ex_date == dates[5]
    assert actions[0].bonus_shares_ratio == pytest.approx(4.0, abs=0.01)
    assert actions[0].cash_dividend_per_share == 0.0

