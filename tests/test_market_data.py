from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pandas as pd
import pytest

from astock_quant.config import AppConfig, MarketConfig, NotifyConfig
from astock_quant.data.market_data import MarketDataService, estimate_intraday_volume_scale
from astock_quant.data.providers import (
    CompositeMarketProvider,
    SinaQuoteProvider,
    TencentHttpProvider,
    parse_sina_quote_line,
    parse_tencent_quote_line,
)
from astock_quant.models import (
    AccountSummary,
    AssetType,
    DailyBar,
    DecisionReport,
    FactorBreakdown,
    MarketRegime,
    OrderPlan,
    OrderSide,
    RealtimeQuote,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.notify import (
    build_webhook_payload,
    format_decision_markdown,
    send_webhook,
)
from astock_quant.storage.db import QuantDB


def _build_tencent_line(
    tc_code: str = "sh600519",
    name: str = "贵州茅台",
    bare_code: str = "600519",
    price: str = "1685.01",
    prev_close: str = "1715.00",
    open_price: str = "1710.00",
    volume: str = "32156",
    ts: str = "20250314144025",
    high: str = "1718.19",
    low: str = "1678.10",
    amount_wan: str = "545123.45",
    limit_up: str = "1886.50",
    limit_down: str = "1543.50",
) -> str:
    fields = [""] * 50
    fields[0] = "1"
    fields[1] = name
    fields[2] = bare_code
    fields[3] = price
    fields[4] = prev_close
    fields[5] = open_price
    fields[6] = volume
    fields[30] = ts
    fields[33] = high
    fields[34] = low
    fields[35] = f"{price}/{volume}/5451234500"
    fields[36] = volume
    fields[37] = amount_wan
    fields[47] = limit_up
    fields[48] = limit_down
    return f'v_{tc_code}="{"~".join(fields)}";'


def _make_bar(
    code: str,
    trade_date: str,
    raw_close: float,
    adj_factor: float = 1.0,
    volume: float = 10000.0,
) -> DailyBar:
    return DailyBar(
        code=code,
        trade_date=trade_date,
        raw_open=raw_close * 0.99,
        raw_high=raw_close * 1.01,
        raw_low=raw_close * 0.98,
        raw_close=raw_close,
        adj_open=raw_close * 0.99 * adj_factor,
        adj_high=raw_close * 1.01 * adj_factor,
        adj_low=raw_close * 0.98 * adj_factor,
        adj_close=raw_close * adj_factor,
        adj_factor=adj_factor,
        volume=volume,
        amount=volume * 100.0 * raw_close,
    )


# ---------- 1. Intraday U-Shaped Volume Curve ----------


def test_estimate_intraday_volume_scale_curve_points() -> None:
    # Pre-open -> (1.0, False)
    assert estimate_intraday_volume_scale("09:15:00") == (1.0, False)

    # Exact open & early morning -> capped at 5.0 and marked intraday preview
    scale_0930, preview_0930 = estimate_intraday_volume_scale("09:30:00")
    assert scale_0930 == 5.0
    assert preview_0930 is True

    scale_0935, preview_0935 = estimate_intraday_volume_scale("09:35:00")
    assert scale_0935 == 5.0
    assert preview_0935 is True

    # Morning anchor 10:00 -> 0.22 -> scale = 1/0.22 ≈ 4.5455
    scale_1000, preview_1000 = estimate_intraday_volume_scale("10:00:00")
    assert scale_1000 == pytest.approx(1.0 / 0.22, rel=1e-3)
    assert preview_1000 is True

    # Midday & lunch break stay flat at 0.55 -> scale = 1/0.55 ≈ 1.8182
    scale_1130, preview_1130 = estimate_intraday_volume_scale("11:30:00")
    scale_1215, preview_1215 = estimate_intraday_volume_scale("12:15:00")
    scale_1300, preview_1300 = estimate_intraday_volume_scale("13:00:00")
    assert scale_1130 == pytest.approx(1.0 / 0.55, rel=1e-3)
    assert scale_1215 == scale_1130
    assert scale_1300 == scale_1130
    assert preview_1130 is True and preview_1215 is True and preview_1300 is True

    # 14:30 boundary -> is_intraday_preview switches to False
    scale_1430, preview_1430 = estimate_intraday_volume_scale("14:30:00")
    assert scale_1430 == pytest.approx(1.0 / 0.83, rel=1e-3)
    assert preview_1430 is False

    # 14:40 pre-close -> linear interpolation between 14:30 (0.83) and 14:45 (0.90)
    expected_frac_1440 = 0.83 + (0.90 - 0.83) * (10.0 / 15.0)
    scale_1440, preview_1440 = estimate_intraday_volume_scale("14:40:00")
    assert scale_1440 == pytest.approx(1.0 / expected_frac_1440, rel=1e-3)
    assert preview_1440 is False

    # Close and post-close -> (1.0, False)
    assert estimate_intraday_volume_scale("15:00:00") == (1.0, False)
    assert estimate_intraday_volume_scale("15:30:00") == (1.0, False)


# ---------- 2. Quote Parsing (Tencent & Sina) ----------


def test_parse_tencent_quote_line_complete_and_fallback_limits() -> None:
    item = WatchlistItem(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
    )
    line = _build_tencent_line()
    q = parse_tencent_quote_line(line, item=item)
    assert q is not None
    assert q.code == "SH600519"
    assert q.name == "贵州茅台"
    assert q.trade_date == "2025-03-14"
    assert q.quote_time == "14:40:25"
    assert q.price == pytest.approx(1685.01)
    assert q.prev_close == pytest.approx(1715.00)
    assert q.open == pytest.approx(1710.00)
    assert q.high == pytest.approx(1718.19)
    assert q.low == pytest.approx(1678.10)
    assert q.volume == pytest.approx(32156.0)
    assert q.amount == pytest.approx(545123.45 * 10000.0)
    assert q.limit_up == pytest.approx(1886.50)
    assert q.limit_down == pytest.approx(1543.50)
    assert q.is_suspended is False
    assert q.source == "tencent"

    # Missing explicit limit_up/limit_down should fall back to calc_limit_prices
    etf_item = WatchlistItem(
        code="SZ159915",
        name="创业板ETF",
        asset_type=AssetType.ETF,
        limit_pct=0.20,
    )
    line_no_limits = _build_tencent_line(
        tc_code="sz159915",
        name="创业板ETF",
        bare_code="159915",
        price="2.100",
        prev_close="2.000",
        open_price="2.020",
        high="2.120",
        low="2.010",
        limit_up="",
        limit_down="0",
    )
    q_etf = parse_tencent_quote_line(line_no_limits, item=etf_item)
    assert q_etf is not None
    assert q_etf.limit_up == pytest.approx(2.400)
    assert q_etf.limit_down == pytest.approx(1.600)

    # Suspended stock (price=0, open=0, volume=0)
    line_susp = _build_tencent_line(
        price="0.00",
        prev_close="100.00",
        open_price="0.00",
        volume="0",
        high="0.00",
        low="0.00",
        amount_wan="0",
    )
    q_susp = parse_tencent_quote_line(line_susp, item=item)
    assert q_susp is not None
    assert q_susp.is_suspended is True
    assert q_susp.price == pytest.approx(100.0)

    # Malformed line returns None
    assert parse_tencent_quote_line('v_sh600519="";') is None
    assert parse_tencent_quote_line("invalid") is None


def test_parse_sina_quote_line_converts_shares_to_lots() -> None:
    item = WatchlistItem(
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
    )
    parts = ["0"] * 33
    parts[0] = "比亚迪"
    parts[1] = "250.00"
    parts[2] = "248.00"
    parts[3] = "255.00"
    parts[4] = "256.50"
    parts[5] = "249.00"
    parts[8] = "1234500"  # shares (股) -> 12345 lots (手)
    parts[9] = "312000000.00"
    parts[30] = "2025-03-14"
    parts[31] = "14:42:10"
    line = f'var hq_str_sz002594="{",".join(parts)}";'

    q = parse_sina_quote_line(line, item=item)
    assert q is not None
    assert q.code == "SZ002594"
    assert q.trade_date == "2025-03-14"
    assert q.quote_time == "14:42:10"
    assert q.volume == pytest.approx(12345.0)
    assert q.amount == pytest.approx(312000000.0)
    assert q.limit_up == pytest.approx(272.80)
    assert q.limit_down == pytest.approx(223.20)
    assert q.source == "sina"


# ---------- 3. Tencent HTTP History Chunking & Composite Fallback ----------


def test_tencent_history_chunking_and_merge_stock_etf_index() -> None:
    requested_params: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        qs = parse_qs(urlparse(str(request.url)).query)
        param = qs["param"][0]
        requested_params.append(param)
        tc_code, _, win_start, win_end, _, adjust = param.split(",")

        # Emit one bar per window start year to test multi-year chunking
        year = win_start[:4]
        sample_date = f"{year}-06-15"
        if not (win_start <= sample_date <= win_end):
            sample_date = win_start

        if adjust == "hfq":
            body = {
                "code": 0,
                "data": {
                    tc_code: {
                        "hfqday": [
                            [sample_date, "19.80", "20.00", "20.40", "19.60", "5000.00"],
                        ]
                    }
                },
            }
        else:
            body = {
                "code": 0,
                "data": {
                    tc_code: {
                        "day": [
                            [sample_date, "9.90", "10.00", "10.20", "9.80", "5000.00"],
                        ]
                    }
                },
            }
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = TencentHttpProvider(timeout_sec=5.0, request_delay_sec=0.0, client=client)

    # 5-year range should split into multiple ~2-year windows for both raw and hfq
    stock_bars = provider.fetch_history("SH600519", AssetType.STOCK, "2020-01-01", "2024-12-31")
    assert len(stock_bars) == 3
    assert all(b.adj_factor == pytest.approx(2.0) for b in stock_bars)
    assert all(b.volume == pytest.approx(5000.0) for b in stock_bars)
    assert all(b.amount == pytest.approx(5000.0 * 100.0 * 10.0) for b in stock_bars)

    # Index skips hfq fetch and sets adj_factor=1.0
    requested_params.clear()
    idx_bars = provider.fetch_history("SH000300", AssetType.INDEX, "2024-01-01", "2024-12-31")
    assert len(idx_bars) == 1
    assert idx_bars[0].adj_factor == pytest.approx(1.0)
    assert all(p.endswith(",") for p in requested_params)  # no hfq request for INDEX

    # ETF works cleanly
    etf_bars = provider.fetch_history("SH510300", AssetType.ETF, "2024-01-01", "2024-12-31")
    assert len(etf_bars) == 1
    assert etf_bars[0].adj_factor == pytest.approx(2.0)


def test_composite_provider_fallback_and_lookup_symbol_name() -> None:
    class FailingHistory:
        name = "akshare_mock"

        def fetch_history(self, **kwargs: Any) -> list[DailyBar]:
            raise ConnectionError("network timeout")

    class GoodHistory:
        name = "tencent_mock"

        def fetch_history(self, code: str, **kwargs: Any) -> list[DailyBar]:
            return [_make_bar(code, "2025-03-14", 100.0, adj_factor=1.5)]

    class FailingRealtime:
        name = "tencent_rt_mock"

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            raise RuntimeError("tencent blocked")

    class GoodRealtime:
        name = "sina_rt_mock"

        def fetch_realtime_quotes(self, items: list[WatchlistItem]) -> dict[str, RealtimeQuote]:
            return {
                it.code: RealtimeQuote(
                    code=it.code,
                    name="沪深300ETF",
                    trade_date="2025-03-14",
                    quote_time="14:45:00",
                    price=4.05,
                    open=4.00,
                    high=4.06,
                    low=3.99,
                    prev_close=4.00,
                    volume=200000.0,
                    amount=81000000.0,
                    limit_up=4.40,
                    limit_down=3.60,
                    source="sina",
                )
                for it in items
            }

    comp = CompositeMarketProvider(
        config=MarketConfig(request_delay_sec=0.0),
        history_providers=[FailingHistory(), GoodHistory()],
        realtime_providers=[FailingRealtime(), GoodRealtime()],
        max_retries=1,
    )

    bars = comp.fetch_history("510300", AssetType.ETF, "2025-03-01", "2025-03-14")
    assert len(bars) == 1
    assert bars[0].code == "SH510300"

    name = comp.lookup_symbol_name("510300")
    assert name == "沪深300ETF"


# ---------- 4. Realtime Bar Stitching (Dedup, Intraday Replace, Ex-Dividend) ----------


def test_stitch_realtime_bar_weekend_postclose_dedup(tmp_path) -> None:
    db = QuantDB(tmp_path / "test.db")
    svc = MarketDataService(db=db, config=AppConfig())

    bars = [
        _make_bar("SH600519", "2025-03-13", 1700.0, adj_factor=2.0, volume=20000.0),
        _make_bar("SH600519", "2025-03-14", 1720.0, adj_factor=2.0, volume=25000.0),
    ]
    db.upsert_bars(bars)
    cached = svc.get_bars("SH600519")

    # On Saturday/post-close, Tencent still returns Friday 2025-03-14 15:00:00
    weekend_quote = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2025-03-14",
        quote_time="15:00:00",
        price=1720.0,
        open=1705.0,
        high=1725.0,
        low=1700.0,
        prev_close=1700.0,
        volume=99999.0,  # different volume to verify finalized cached bar is NOT overwritten
        amount=100.0,
        limit_up=1870.0,
        limit_down=1530.0,
        source="tencent",
    )

    stitched, scale, is_preview = svc.stitch_realtime_bar(cached, weekend_quote)
    assert len(stitched) == 2
    assert scale == 1.0
    assert is_preview is False
    # Finalized bar must stay intact
    assert stitched.iloc[-1]["trade_date"] == "2025-03-14"
    assert float(stitched.iloc[-1]["volume"]) == pytest.approx(25000.0)


def test_stitch_realtime_bar_intraday_replace_and_ex_dividend_continuity(tmp_path) -> None:
    db = QuantDB(tmp_path / "test.db")
    svc = MarketDataService(db=db, config=AppConfig())

    # Yesterday closed at raw=100.0, adj_factor=2.0 -> adj_close=200.0
    db.upsert_bars(
        [
            _make_bar("SH600519", "2025-03-13", 98.0, adj_factor=2.0, volume=10000.0),
            _make_bar("SH600519", "2025-03-14", 100.0, adj_factor=2.0, volume=12000.0),
        ]
    )
    cached = svc.get_bars("SH600519")

    # Ex-dividend / 10-for-10 split on 2025-03-17: prev_close adjusted from 100.0 to 50.0 (>1.5% gap)
    # Stock trades flat at 50.0 at 14:40:00 -> adj_close should stay continuous at 200.0!
    ex_div_quote = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date="2025-03-17",
        quote_time="14:40:00",
        price=50.0,
        open=50.0,
        high=50.5,
        low=49.8,
        prev_close=50.0,
        volume=10000.0,
        amount=50000000.0,
        limit_up=55.0,
        limit_down=45.0,
        source="tencent",
    )

    stitched, scale, is_preview = svc.stitch_realtime_bar(cached, ex_div_quote)
    assert len(stitched) == 3
    assert is_preview is False
    expected_scale, _ = estimate_intraday_volume_scale("14:40:00")
    assert scale == pytest.approx(expected_scale)

    last = stitched.iloc[-1]
    assert last["trade_date"] == "2025-03-17"
    assert float(last["raw_close"]) == pytest.approx(50.0)
    assert float(last["adj_factor"]) == pytest.approx(4.0)  # 200.0 / 50.0
    assert float(last["adj_close"]) == pytest.approx(200.0)  # zero false gap-down!
    assert float(last["volume"]) == pytest.approx(10000.0 * expected_scale)

    # Now re-stitch same intraday date 2025-03-17 at 14:45:00 -> should replace cleanly, not duplicate
    updated_quote = ex_div_quote.model_copy(update={"quote_time": "14:45:00", "price": 51.0, "volume": 11000.0})
    stitched2, scale2, is_preview2 = svc.stitch_realtime_bar(stitched, updated_quote)
    assert len(stitched2) == 3
    assert is_preview2 is False
    assert scale2 == pytest.approx(1.0 / 0.90, rel=1e-3)
    assert float(stitched2.iloc[-1]["raw_close"]) == pytest.approx(51.0)
    assert float(stitched2.iloc[-1]["adj_close"]) == pytest.approx(204.0)


# ---------- 5. Incremental Sync & Ex-Dividend Full Refresh ----------


def test_sync_symbol_ex_dividend_drift_triggers_full_refresh(tmp_path) -> None:
    db = QuantDB(tmp_path / "sync.db")
    cfg = AppConfig(market=MarketConfig(history_start_date="2024-01-01", request_delay_sec=0.0))

    # Seed 5 cached bars with adj_factor=1.0
    initial_bars = [
        _make_bar("SH600519", f"2025-03-0{d}", 100.0 + d, adj_factor=1.0)
        for d in range(3, 8)
    ]
    db.upsert_bars(initial_bars)

    calls: list[tuple[str, str]] = []

    class DriftProvider:
        name = "drift_mock"

        def fetch_history(
            self,
            code: str,
            asset_type: AssetType,
            start_date: str,
            end_date: str,
        ) -> list[DailyBar]:
            calls.append((start_date, end_date))
            if start_date == "2024-01-01":
                # Full history with updated adj_factor=1.25
                return [
                    _make_bar(code, "2024-06-01", 90.0, adj_factor=1.25),
                    *[_make_bar(code, f"2025-03-0{d}", 100.0 + d, adj_factor=1.25) for d in range(3, 8)],
                    _make_bar(code, "2025-03-10", 108.0, adj_factor=1.25),
                ]
            # Overlap fetch returns drifted adj_factor=1.25 (> 0.1% drift vs cached 1.0)
            return [
                _make_bar(code, "2025-03-07", 107.0, adj_factor=1.25),
                _make_bar(code, "2025-03-10", 108.0, adj_factor=1.25),
            ]

    comp = CompositeMarketProvider(
        config=cfg.market,
        history_providers=[DriftProvider()],
        max_retries=1,
    )
    svc = MarketDataService(db=db, config=cfg, provider=comp)

    synced = svc.sync_symbol("SH600519", AssetType.STOCK, end_date="2025-03-10")
    assert synced == 7
    # First call was incremental overlap starting 2025-03-03; second call was full refresh from 2024-01-01
    assert calls[0][0] == "2025-03-03"
    assert calls[1][0] == "2024-01-01"

    df = svc.get_bars("SH600519")
    assert len(df) == 7
    assert df.iloc[0]["trade_date"] == "2024-06-01"
    assert (df["adj_factor"] == 1.25).all()


# ---------- 6. Webhook Markdown & Payload Tests ----------


def _sample_report(is_intraday_preview: bool = False) -> DecisionReport:
    regime = RegimeStatus(
        trade_date="2025-03-14",
        benchmark_code="SH000300",
        regime=MarketRegime.BULL,
        close=3980.25,
        ma20=3910.10,
        ma60=3850.50,
        ret_10d=0.025,
        ret_20d=0.048,
        max_total_exposure=1.0,
        buy_threshold=66.0,
        summary="沪深300站稳MA20与MA60上方，趋势偏强。",
    )
    summary = AccountSummary(
        account="paper",
        label="模拟盘 (对齐同花顺)",
        initial_capital=200000.0,
        cash=120000.0,
        market_value=86000.0,
        total_equity=206000.0,
        total_pnl=6000.0,
        total_pnl_pct=0.03,
        position_ratio=86000.0 / 206000.0,
        positions=[],
    )
    buy_order = OrderPlan(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        action=SignalAction.BUY,
        side=OrderSide.BUY,
        score=78.5,
        current_shares=0,
        available_shares=0,
        target_shares=10000,
        delta_shares=10000,
        ref_price=4.050,
        est_gross_amount=40500.0,
        est_fee=5.0,
        est_net_cash=-40505.0,
        current_weight=0.0,
        target_weight=0.1966,
        executable=True,
        reasons=["均线多头排列", "放量突破20日高点"],
        hard_stop_price=3.605,
    )
    hold_order = OrderPlan(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        action=SignalAction.HOLD,
        side=None,
        score=62.0,
        current_shares=100,
        available_shares=100,
        target_shares=100,
        delta_shares=0,
        ref_price=1685.00,
        est_gross_amount=0.0,
        est_fee=0.0,
        est_net_cash=0.0,
        current_weight=0.417,
        target_weight=0.417,
        executable=False,
        hard_stop_price=1500.0,
        trailing_stop_price=1610.0,
        next_buy_trigger_price=1725.0,
        next_sell_trigger_price=1610.0,
    )
    sig = SignalResult(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        trade_date="2025-03-14",
        mode="preclose",
        price=4.050,
        prev_close=4.000,
        change_pct=0.0125,
        action=SignalAction.BUY,
        score=78.5,
        breakdown=FactorBreakdown(
            trend_quality_score=75.0,
            tail_stability_score=70.0,
            volume_price_score=68.0,
            pullback_score=62.0,
            total_score=78.5,
        ),
        risk=RiskEvaluation(),
        atr_raw=0.06,
    )
    return DecisionReport(
        account="paper",
        mode="preclose",
        as_of_date="2025-03-14",
        generated_at="2025-03-14 14:42:00",
        is_intraday_preview=is_intraday_preview,
        regime=regime,
        summary=summary,
        signals=[sig],
        orders=[buy_order, hold_order],
        notes=["测试备注：执行前请核对盘口流动性"],
    )


def test_format_decision_markdown_and_webhook_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _sample_report(is_intraday_preview=True)
    md = format_decision_markdown(report)

    assert "AStock Quant 每日决策简报 (2025-03-14)" in md
    assert "盘中预览提示" in md
    assert "多头顺势 (BULL)" in md
    assert "¥206,000.00" in md
    assert "[买入·可执行] 沪深300ETF (`SH510300`)" in md
    assert "10000股" in md
    assert "[持有] 贵州茅台 (`SH600519`)" in md
    assert "买点参考 `1725.00`" in md
    assert "测试备注" in md

    # Payload schemas for feishu / wecom / generic
    feishu = build_webhook_payload("feishu", "每日简报", md)
    assert feishu["msg_type"] == "interactive"
    assert feishu["card"]["header"]["title"]["content"] == "每日简报"
    assert feishu["card"]["elements"][0]["content"] == md

    wecom = build_webhook_payload("wecom", "每日简报", md)
    assert wecom["msg_type"] == "markdown"
    assert "每日简报" in wecom["markdown"]["content"]

    generic = build_webhook_payload("generic", "每日简报", md)
    assert generic["title"] == "每日简报"
    assert generic["markdown"] == md

    # Disabled & empty URL short-circuit
    ok_disabled, msg_disabled = send_webhook(NotifyConfig(enabled=False, webhook_url="https://example.com"), "T", md)
    assert ok_disabled is False
    assert "未启用" in msg_disabled

    ok_empty, msg_empty = send_webhook(NotifyConfig(enabled=True, webhook_url=""), "T", md)
    assert ok_empty is False
    assert "webhook_url" in msg_empty

    # Mock successful & error webhook POSTs
    captured: dict[str, Any] = {}

    def fake_post(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        captured["url"] = url
        captured["json"] = json
        return httpx.Response(200, json={"code": 0, "msg": "ok"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post)
    ok, msg = send_webhook(
        NotifyConfig(enabled=True, provider="feishu", webhook_url="https://open.feishu.cn/hook/abc"),
        "每日简报",
        md,
    )
    assert ok is True
    assert "推送成功" in msg
    assert captured["json"]["msg_type"] == "interactive"

    def fake_post_err(url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        return httpx.Response(200, json={"errcode": 93000, "errmsg": "invalid webhook"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", fake_post_err)
    ok_err, msg_err = send_webhook(
        NotifyConfig(enabled=True, provider="wecom", webhook_url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send"),
        "每日简报",
        md,
    )
    assert ok_err is False
    assert "93000" in msg_err
