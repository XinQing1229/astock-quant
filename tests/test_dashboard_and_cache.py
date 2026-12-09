from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from astock_quant.backtest import BacktestEngine
from astock_quant.config import load_config
from astock_quant.models import (
    AssetType,
    DailyBar,
    OrderSide,
    WatchlistItem,
)
from astock_quant.service import QuantService


def _make_dates(start: date, count: int) -> list[str]:
    dates: list[str] = []
    cur = start
    while len(dates) < count:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def _seed_bars(service: QuantService, code: str, dates: list[str], base_price: float = 10.0) -> None:
    bars: list[DailyBar] = []
    for idx, dt in enumerate(dates):
        px = round(base_price + idx * 0.05, 4)
        bars.append(
            DailyBar(
                code=code,
                trade_date=dt,
                raw_open=px,
                raw_high=round(px * 1.01, 4),
                raw_low=round(px * 0.99, 4),
                raw_close=px,
                adj_open=px,
                adj_high=round(px * 1.01, 4),
                adj_low=round(px * 0.99, 4),
                adj_close=px,
                adj_factor=1.0,
                volume=12000.0,
                amount=round(12000.0 * 100.0 * px, 2),
                turnover_rate=1.2,
                is_suspended=False,
            )
        )
    service.db.upsert_bars(bars)


def test_decision_cache_fingerprint_invalidation(tmp_path: Path) -> None:
    cfg = load_config()
    service = QuantService(config=cfg, db_path=tmp_path / "cache_test.db")
    service.add_watchlist_symbol("510300", name="沪深300ETF", lookup_name=False)

    dates = _make_dates(date(2026, 1, 5), 80)
    _seed_bars(service, "SH000300", dates, base_price=3800.0)
    _seed_bars(service, "SH510300", dates, base_price=3.5)

    # Generate initial report under aggressive profile
    rep = service.generate_decision(account="paper", mode="review", profile_name="aggressive")
    assert rep.profile_name == "aggressive"
    assert len(rep.state_fingerprint) == 16

    # Exact match hits cache
    hit = service.get_cached_decision(account="paper", mode="review", profile_name="aggressive")
    assert hit is not None
    assert hit.state_fingerprint == rep.state_fingerprint

    # 1. Profile change misses cache
    assert service.get_cached_decision(account="paper", mode="review", profile_name="defensive") is None

    # 2. Recording a trade misses cache (even under aggressive)
    service.record_trade(
        account="paper",
        trade_date=dates[-1],
        code="510300",
        side=OrderSide.BUY,
        shares=1000,
        price=7.45,
        note="test buy",
    )
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is None

    # Regenerate -> hits cache again
    rep_after_trade = service.generate_decision(account="paper", mode="review", profile_name="aggressive")
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is not None
    assert rep_after_trade.state_fingerprint != rep.state_fingerprint

    # 3. Cash adjustment misses cache
    service.ledger.adjust_cash("paper", new_cash=150000.0)
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is None

    # Regenerate -> hits cache again
    service.generate_decision(account="paper", mode="review", profile_name="aggressive")
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is not None

    # 4. Watchlist mutation misses cache
    service.add_watchlist_symbol("518880", name="黄金ETF", lookup_name=False)
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is None

    # Regenerate -> hits cache again
    _seed_bars(service, "SH518880", dates, base_price=5.0)
    service.generate_decision(account="paper", mode="review", profile_name="aggressive")
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is not None

    # 5. Inserting a new daily bar misses cache
    next_dt = "2026-04-28"
    _seed_bars(service, "SH510300", [next_dt], base_price=8.0)
    assert service.get_cached_decision(account="paper", mode="review", profile_name="aggressive") is None


def test_backtest_rejects_inverted_date_range() -> None:
    cfg = load_config()
    engine = BacktestEngine(cfg)
    item = WatchlistItem(code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF)
    dates = _make_dates(date(2026, 1, 5), 75)
    df = pd.DataFrame(
        [
            {
                "code": "SH510300",
                "trade_date": dt,
                "raw_open": 4.0,
                "raw_high": 4.05,
                "raw_low": 3.95,
                "raw_close": 4.0,
                "adj_open": 4.0,
                "adj_high": 4.05,
                "adj_low": 3.95,
                "adj_close": 4.0,
                "adj_factor": 1.0,
                "volume": 10000.0,
                "amount": 4000000.0,
                "is_suspended": False,
            }
            for dt in dates
        ]
    )

    with pytest.raises(ValueError, match="不能晚于结束日期"):
        engine.run(
            items=[item],
            bars_by_code={"SH510300": df},
            benchmark_df=df.assign(code="SH000300"),
            start_date="2026-12-01",
            end_date="2026-01-01",
        )

    with pytest.raises(ValueError, match="不能晚于结束日期"):
        engine.run_parameter_sensitivity(
            items=[item],
            bars_by_code={"SH510300": df},
            benchmark_df=df.assign(code="SH000300"),
            start_date="2026-12-01",
            end_date="2026-01-01",
        )


def test_web_api_service_attribute_contract(tmp_path: Path) -> None:
    service = QuantService(config=load_config(), db_path=tmp_path / "contract.db")
    required_methods = {
        "list_experiments",
        "save_experiment",
        "delete_experiment",
        "run_walk_forward",
        "run_factor_lab",
        "compare_execution_modes",
        "run_sensitivity_check",
        "diagnose_symbol",
        "list_alpha_models",
        "compute_positions_hard_stops",
    }
    missing = sorted(attr for attr in required_methods if not hasattr(service, attr))
    assert missing == []
