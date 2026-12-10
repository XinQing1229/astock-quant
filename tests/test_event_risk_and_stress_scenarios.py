from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pandas as pd

from astock_quant.backtest.metrics import DEFAULT_STRESS_SCENARIOS, compute_stress_scenarios
from astock_quant.config import AppConfig
from astock_quant.data.event_risk import (
    fetch_earnings_forecasts_em,
    fetch_restricted_unlocks_em,
    resolve_forecast_report_dates,
    sync_event_risks_to_db,
)
from astock_quant.models import (
    AssetType,
    EarningsForecastEvent,
    RestrictedUnlockEvent,
    WatchlistItem,
)
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION
from astock_quant.strategy.pretrade_gate import evaluate_pretrade_gate


def _sample_bars(n: int = 80, start: str = "2025-01-02") -> pd.DataFrame:
    dates = pd.bdate_range(start=start, periods=n)
    return pd.DataFrame(
        {
            "trade_date": [d.strftime("%Y-%m-%d") for d in dates],
            "raw_open": [10.0] * n,
            "raw_high": [10.2] * n,
            "raw_low": [9.8] * n,
            "raw_close": [10.0] * n,
            "adj_open": [10.0] * n,
            "adj_high": [10.2] * n,
            "adj_low": [9.8] * n,
            "adj_close": [10.0] * n,
            "volume": [100_000.0] * n,
            "amount": [100_000_000.0] * n,
            "is_suspended": [False] * n,
        }
    )


def test_schema_v10_and_event_risk_repo_crud_and_causality(tmp_path: Path) -> None:
    db = QuantDB(tmp_path / "test_v10.db")
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 10

    unlocks = [
        RestrictedUnlockEvent(
            code="SH600519",
            unlock_date="2025-05-15",
            unlock_shares=5_000_000.0,
            unlock_ratio_float=0.085,
            unlock_ratio_total=0.04,
            unlock_value=800_000_000.0,
            share_type="首发原股东限售股份",
        ),
        RestrictedUnlockEvent(
            code="SZ000858",
            unlock_date="2025-07-01",
            unlock_shares=1_000_000.0,
            unlock_ratio_float=0.02,
        ),
    ]
    assert db.upsert_restricted_unlocks(unlocks) == 2

    in_win = db.list_upcoming_unlocks("2025-05-01", "2025-05-30", codes=["SH600519", "SZ000858"])
    assert len(in_win) == 1
    assert in_win[0].code == "SH600519"
    assert abs(in_win[0].unlock_ratio_float - 0.085) < 1e-9

    forecasts = [
        EarningsForecastEvent(
            code="SH600519",
            report_date="2025-03-31",
            announce_date="2025-04-12",
            forecast_type="预减",
            change_min_pct=-0.62,
            change_max_pct=-0.50,
            summary="原材料涨价导致净利润下滑",
        ),
        EarningsForecastEvent(
            code="SH600519",
            report_date="2025-06-30",
            announce_date="2025-07-10",
            forecast_type="首亏",
            change_min_pct=-1.20,
            change_max_pct=-1.05,
        ),
    ]
    assert db.upsert_earnings_forecasts(forecasts) == 2

    # Strictly causal: as_of 2025-05-01 must NOT see the 2025-07-10 announcement
    causal = db.list_recent_earnings_forecasts("2025-05-01", lookback_days=90, codes=["SH600519"])
    assert len(causal) == 1
    assert causal[0].announce_date == "2025-04-12"
    assert causal[0].forecast_type == "预减"


def test_event_risk_akshare_parsers_and_sync(tmp_path: Path) -> None:
    assert resolve_forecast_report_dates("2025-01-20") == ["20241231", "20250331"]
    assert resolve_forecast_report_dates("2025-07-15") == ["20250630", "20250331"]
    assert resolve_forecast_report_dates("2025-10-18") == ["20250930", "20250630"]

    unlock_df = pd.DataFrame(
        {
            "股票代码": ["600519", "000858"],
            "解禁时间": ["2025-05-15", "2025-05-20"],
            "实际解禁数量": [5_000_000, 1_000_000],
            "实际解禁市值": [800_000_000, 120_000_000],
            "占解禁前流通市值比例": [0.085, 2.60],
            "占总股本比例": [0.04, 0.45],
            "限售股类型": ["定向增发机构配售股份", "首发原股东限售股份"],
        }
    )
    yjyg_df = pd.DataFrame(
        {
            "股票代码": ["600519", "000858"],
            "公告日期": ["2025-04-15", "2025-04-16"],
            "预告类型": ["首亏", "预增"],
            "业绩变动幅度": [-135.0, 45.0],
            "业绩变动": ["计提大额商誉减值", "销量增长"],
        }
    )
    fake_ak = SimpleNamespace(
        stock_restricted_release_detail_em=lambda start_date, end_date: unlock_df,
        stock_yjyg_em=lambda date: yjyg_df if date == "20250331" else pd.DataFrame(),
    )

    parsed_u = fetch_restricted_unlocks_em("2025-05-01", "2025-06-01", ak_module=fake_ak)
    assert len(parsed_u) == 2
    assert parsed_u[0].code == "SH600519"
    assert abs(parsed_u[0].unlock_ratio_float - 0.085) < 1e-9
    assert abs(parsed_u[1].unlock_ratio_float - 2.60) < 1e-9

    parsed_f = fetch_earnings_forecasts_em(["20250331"], ak_module=fake_ak)
    assert len(parsed_f) == 2
    assert parsed_f[0].forecast_type == "首亏"
    assert abs((parsed_f[0].change_min_pct or 0.0) - (-1.35)) < 1e-6

    db = QuantDB(tmp_path / "sync_events.db")
    res = sync_event_risks_to_db(
        db,
        as_of_date="2025-04-20",
        codes=["SH600519"],
        ak_module=fake_ak,
    )
    assert res["unlocks_written"] == 1
    assert res["forecasts_written"] == 1
    assert res["warnings"] == []


def test_pretrade_gate_unlock_block_warn_and_earnings_forecast() -> None:
    cfg = AppConfig()
    cfg.strategy.min_listing_days = 0
    item = WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK)
    bars = _sample_bars(n=60, start="2025-01-02")
    trade_date = str(bars.iloc[-1]["trade_date"])
    future_tds = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(start=trade_date, periods=25)]

    # 1. Large unlock (> 5%) within 15 trading days -> BLOCK by default
    big_unlock = RestrictedUnlockEvent(
        code="SH600519",
        unlock_date=future_tds[10],
        unlock_ratio_float=0.082,
        share_type="定增解禁",
    )
    res_block = evaluate_pretrade_gate(
        item=item,
        bars_df=bars,
        trade_date=trade_date,
        config=cfg,
        upcoming_unlocks=[big_unlock],
        trading_dates=future_tds,
    )
    assert not res_block.can_buy
    assert "UPCOMING_UNLOCK_BLOCK" in res_block.triggered_rules
    assert any("大额限售解禁" in r for r in res_block.block_reasons)
    assert any("8.2%" in w for w in res_block.warnings)

    # 2. Switch unlock_event_action to "warn" -> still can_buy, emits warning
    cfg_warn = cfg.model_copy(deep=True)
    cfg_warn.strategy.unlock_event_action = "warn"
    res_warn = evaluate_pretrade_gate(
        item=item,
        bars_df=bars,
        trade_date=trade_date,
        config=cfg_warn,
        upcoming_unlocks=[big_unlock],
        trading_dates=future_tds,
    )
    assert res_warn.can_buy
    assert "UPCOMING_UNLOCK_WARN" in res_warn.triggered_rules
    assert any("8.2%" in w for w in res_warn.warnings)

    # 3. Unlock outside 15-trading-day window or <= 5% -> unaffected
    far_unlock = RestrictedUnlockEvent(
        code="SH600519",
        unlock_date=future_tds[20],
        unlock_ratio_float=0.12,
    )
    small_unlock = RestrictedUnlockEvent(
        code="SH600519",
        unlock_date=future_tds[5],
        unlock_ratio_float=0.03,
    )
    res_ok = evaluate_pretrade_gate(
        item=item,
        bars_df=bars,
        trade_date=trade_date,
        config=cfg,
        upcoming_unlocks=[far_unlock, small_unlock],
        trading_dates=future_tds,
    )
    assert res_ok.can_buy
    assert "UPCOMING_UNLOCK_BLOCK" not in res_ok.triggered_rules

    # 4. Earnings forecast: 首亏 / 预减 <= -50% emits WARNING; future announce_date ignored
    fc_bad = EarningsForecastEvent(
        code="SH600519",
        report_date="2024-12-31",
        announce_date=trade_date,
        forecast_type="预减",
        change_min_pct=-0.65,
    )
    fc_future = EarningsForecastEvent(
        code="SH600519",
        report_date="2025-03-31",
        announce_date=future_tds[5],
        forecast_type="首亏",
        change_min_pct=-1.50,
    )
    res_fc = evaluate_pretrade_gate(
        item=item,
        bars_df=bars,
        trade_date=trade_date,
        config=cfg,
        recent_forecasts=[fc_bad, fc_future],
        trading_dates=future_tds,
    )
    assert res_fc.can_buy
    assert "EARNINGS_FORECAST_WARN" in res_fc.triggered_rules
    assert any("预减" in w and "-65%" in w for w in res_fc.warnings)
    assert not any("首亏" in w for w in res_fc.warnings)


def test_compute_stress_scenarios_slices() -> None:
    dates = pd.bdate_range(start="2021-12-20", end="2025-05-20")
    eq = 200_000.0
    bm = 1.0
    curve: list[dict[str, object]] = []
    for dt in dates:
        d_str = dt.strftime("%Y-%m-%d")
        if "2022-01-01" <= d_str <= "2022-12-31":
            eq *= 0.9998
            bm *= 0.9990
            pos_r = 0.45
        elif "2024-01-01" <= d_str <= "2024-02-29":
            eq *= 0.9985
            bm *= 0.9995
            pos_r = 0.55
        elif "2024-09-20" <= d_str <= "2024-10-31":
            eq *= 1.0030
            bm *= 1.0020
            pos_r = 0.85
        else:
            eq *= 1.0005
            bm *= 1.0002
            pos_r = 0.70
        curve.append(
            {
                "trade_date": d_str,
                "equity": round(eq, 2),
                "benchmark_nav": round(bm, 6),
                "position_ratio": pos_r,
            }
        )

    scenarios = compute_stress_scenarios(curve)
    assert len(scenarios) == len(DEFAULT_STRESS_SCENARIOS)
    by_id = {s.scenario_id: s for s in scenarios}
    assert set(by_id.keys()) == {
        "bear_2022",
        "microcap_crisis_2024q1",
        "whipsaw_2024q3q4",
        "tariff_shock_2025q2",
    }
    assert by_id["bear_2022"].excess_return > 0.0
    assert by_id["bear_2022"].max_drawdown > 0.0
    assert abs(by_id["bear_2022"].avg_position_ratio - 0.45) < 1e-6
    assert by_id["whipsaw_2024q3q4"].total_return > 0.0
