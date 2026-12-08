from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import pytest

from astock_quant.backtest import BacktestEngine
from astock_quant.config import load_config
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DailyBar,
    DecisionReport,
    FactorBreakdown,
    MarketRegime,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.web.dashboard import (
    _build_candlestick_figure,
    _build_factor_bar_chart,
    _build_nav_figure,
    _build_regime_banner_html,
)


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


def test_regime_banner_html_escapes_angle_brackets() -> None:
    report = DecisionReport(
        account="paper",
        mode="review",
        profile_name="aggressive",
        state_fingerprint="abc12345",
        as_of_date="2026-12-04",
        generated_at="2026-12-07 10:00:00",
        is_intraday_preview=False,
        regime=RegimeStatus(
            trade_date="2026-12-04",
            benchmark_code="SH000300",
            regime=MarketRegime.BEAR,
            close=3900.0,
            ma20=3950.0,
            ma60=4010.0,
            ret_10d=-0.03,
            ret_20d=-0.05,
            max_total_exposure=0.50,
            buy_threshold=76.0,
            summary="偏空格局：SH000300 跌破MA20且MA20<MA60（近20日 -5.0%），严控仓位上限 50%，买入阈值升至 76",
        ),
        summary=AccountSummary(
            account="paper",
            label="模拟盘",
            initial_capital=200000.0,
            cash=200000.0,
            market_value=0.0,
            total_equity=200000.0,
            total_pnl=0.0,
            total_pnl_pct=0.0,
            position_ratio=0.0,
        ),
        signals=[],
        orders=[],
    )
    rendered = _build_regime_banner_html(report)
    assert "MA20&lt;MA60（近20日 -5.0%）" in rendered
    assert "买入阈值升至 76" in rendered


def test_dashboard_plotly_figures_helpers() -> None:
    dates = _make_dates(date(2026, 1, 5), 70)
    raw_df = pd.DataFrame(
        [
            {
                "code": "SH688981",
                "trade_date": dt,
                "raw_open": 100.0 + i * 0.2,
                "raw_high": 101.0 + i * 0.2,
                "raw_low": 99.0 + i * 0.2,
                "raw_close": 100.5 + i * 0.2,
                "adj_open": 100.0 + i * 0.2,
                "adj_high": 101.0 + i * 0.2,
                "adj_low": 99.0 + i * 0.2,
                "adj_close": 100.5 + i * 0.2,
                "adj_factor": 1.0,
                "volume": 50000.0,
                "amount": 50000000.0,
                "is_suspended": False,
            }
            for i, dt in enumerate(dates)
        ]
    )
    ind_df = compute_indicators(raw_df)
    item = WatchlistItem(code="SH688981", name="中芯国际", asset_type=AssetType.STOCK)
    pos = Position(
        account="paper",
        code="SH688981",
        name="中芯国际",
        asset_type=AssetType.STOCK,
        total_shares=500,
        available_shares=0,
        avg_cost=110.0,
        entry_date=dates[-1],
    )
    fig_k = _build_candlestick_figure(ind_df, item, pos, hard_stop=97.9, trailing_stop=112.0)
    assert fig_k.layout.legend.y < 0
    assert len(fig_k.data) >= 6

    sig = SignalResult(
        code="SH513010",
        name="恒生科技ETF",
        asset_type=AssetType.ETF,
        trade_date=dates[-1],
        mode="review",
        price=0.70,
        prev_close=0.71,
        change_pct=-0.014,
        action=SignalAction.WAIT,
        score=16.2,
        breakdown=FactorBreakdown(
            trend_quality_score=40.0,
            tail_stability_score=30.0,
            volume_price_score=0.0,
            pullback_score=25.0,
            total_score=16.2,
        ),
        risk=RiskEvaluation(),
        atr_raw=0.02,
    )
    fig_bar = _build_factor_bar_chart(sig)
    assert fig_bar.data[1].textposition == "outside"
    assert "0.0" in fig_bar.data[1].text

    single_nav = pd.DataFrame([{"trade_date": "2026-12-04", "total_equity": 200000.0}])
    fig_nav_single = _build_nav_figure(single_nav, 200000.0)
    assert fig_nav_single.layout.xaxis.type == "category"

    multi_nav = pd.DataFrame(
        [{"trade_date": dt, "total_equity": 200000.0 + i * 100.0} for i, dt in enumerate(dates[:5])]
    )
    fig_nav_multi = _build_nav_figure(multi_nav, 200000.0)
    assert fig_nav_multi.layout.xaxis.type is None

    from astock_quant.web.dashboard import _build_corr_heatmap, _fmt_ratio

    assert _fmt_ratio(None, win_rate=1.0) == "∞ (全胜)"
    assert _fmt_ratio(None, win_rate=0.0) == "-"
    assert _fmt_ratio(2.345, win_rate=0.5) == "2.35"

    corr_df = pd.DataFrame([[1.0, 0.65], [0.65, 1.0]], index=["A", "B"], columns=["A", "B"])
    fig_hm = _build_corr_heatmap(corr_df, "测试相关性")
    assert len(fig_hm.data) == 1
    assert fig_hm.data[0].type == "heatmap"


def test_dashboard_registers_src_in_pythonpath_for_streamlit_hot_reload() -> None:
    import os
    from streamlit import file_util
    import astock_quant.service as svc_mod

    svc_file = Path(svc_mod.__file__).resolve()
    src_dir = str(svc_file.parents[1])
    pypath_entries = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    assert src_dir in pypath_entries
    assert file_util.file_in_pythonpath(str(svc_file)) is True


def test_dashboard_service_attribute_contract(tmp_path: Path) -> None:
    import ast

    dashboard_path = Path(__file__).resolve().parents[1] / "src" / "astock_quant" / "web" / "dashboard.py"
    tree = ast.parse(dashboard_path.read_text(encoding="utf-8"))
    service_attrs = {
        node.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "service"
    }
    assert {"list_experiments", "save_experiment", "run_walk_forward"}.issubset(service_attrs)

    service = QuantService(config=load_config(), db_path=tmp_path / "contract.db")
    missing = sorted(attr for attr in service_attrs if not hasattr(service, attr))
    assert missing == []
