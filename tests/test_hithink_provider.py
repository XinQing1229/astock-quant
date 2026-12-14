from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pandas as pd
import pytest

from astock_quant.config import MarketConfig
from astock_quant.data.providers import CompositeMarketProvider, HithinkProvider
from astock_quant.data.symbol import to_hithink_code
from astock_quant.models import AssetType, WatchlistItem

CST = timezone(timedelta(hours=8))


def _date_ms(yyyy_mm_dd: str) -> int:
    dt = datetime.strptime(yyyy_mm_dd, "%Y-%m-%d").replace(tzinfo=CST)
    return int(dt.timestamp() * 1000)


def _ts_ms(yyyy_mm_dd_hh_mm_ss: str) -> int:
    dt = datetime.strptime(yyyy_mm_dd_hh_mm_ss, "%Y-%m-%d %H:%M:%S").replace(tzinfo=CST)
    return int(dt.timestamp() * 1000)


def _parquet_bytes(df: pd.DataFrame, tmp_path: Path, name: str) -> bytes:
    p = tmp_path / name
    df.to_parquet(p, index=False)
    return p.read_bytes()


def test_to_hithink_code() -> None:
    assert to_hithink_code("SH600519") == "600519.SH"
    assert to_hithink_code("SZ002384") == "002384.SZ"
    assert to_hithink_code("BJ830799") == "830799.BJ"


def test_hithink_market_dumps_history_and_corporate_actions(tmp_path: Path) -> None:
    daily_10d_df = pd.DataFrame(
        [
            {
                "thscode": "600519.SH",
                "currency": "CNY",
                "interval": "1d",
                "adjusted": "none",
                "date_ms": _date_ms("2026-12-10"),
                "open_price": 1500.0,
                "high_price": 1520.0,
                "low_price": 1490.0,
                "close_price": 1510.0,
                "volume": 3500000.0,  # 35,000 lots
                "turnover": 5285000000.0,
            },
            {
                "thscode": "600519.SH",
                "currency": "CNY",
                "interval": "1d",
                "adjusted": "none",
                "date_ms": _date_ms("2026-12-11"),
                "open_price": 1485.0,
                "high_price": 1505.0,
                "low_price": 1480.0,
                "close_price": 1500.0,
                "volume": 4000000.0,  # 40,000 lots
                "turnover": 6000000000.0,
            },
            {
                "thscode": "002384.SZ",
                "currency": "CNY",
                "interval": "1d",
                "adjusted": "none",
                "date_ms": _date_ms("2026-12-11"),
                "open_price": 70.0,
                "high_price": 73.0,
                "low_price": 69.5,
                "close_price": 72.75,
                "volume": 91043600.0,
                "turnover": 6482057000.0,
            },
        ]
    )
    # Include duplicate same-day rows for 600519.SH on 2026-12-11 to verify Issue #99 aggregation
    adj_df = pd.DataFrame(
        [
            {
                "thscode": "600519.SH",
                "ticker": "600519",
                "ex_date_ms": _date_ms("2026-12-11"),
                "dividend_per_share": 20.0,
                "per_share_bonus": 0.0,
                "allotment_ratio": 0.0,
                "allotment_price": 0.0,
                "currency": "CNY",
            },
            {
                "thscode": "600519.SH",
                "ticker": "600519",
                "ex_date_ms": _date_ms("2026-12-11"),
                "dividend_per_share": 5.6,
                "per_share_bonus": 0.0,
                "allotment_ratio": 0.0,
                "allotment_price": 0.0,
                "currency": "CNY",
            },
        ]
    )

    daily_bytes = _parquet_bytes(daily_10d_df, tmp_path, "src_10d.parquet")
    adj_bytes = _parquet_bytes(adj_df, tmp_path, "src_adj.parquet")
    call_counts: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        call_counts[path] = call_counts.get(path, 0) + 1
        if path == "/api/dump/market-dumps/daily-k-10d/download-url":
            assert request.headers.get("X-api-key") == "test-key"
            return httpx.Response(200, json={"code": 0, "message": "success", "data": {"presigned_url": "https://mock.local/daily10d.parquet"}})
        if path == "/api/dump/market-dumps/adjustment-factors/download-url":
            return httpx.Response(200, json={"code": 0, "message": "success", "data": {"presigned_url": "https://mock.local/adj.parquet"}})
        if path == "/daily10d.parquet":
            return httpx.Response(200, content=daily_bytes)
        if path == "/adj.parquet":
            return httpx.Response(200, content=adj_bytes)
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    prov = HithinkProvider(
        api_key="test-key",
        base_url="https://mock.local",
        cache_dir=tmp_path / "cache",
        cache_ttl_sec=3600,
        client=client,
        allow_dotenv=False,
    )

    # 1. Corporate actions should aggregate same-day events (20.0 + 5.6 = 25.6)
    cas = prov.fetch_corporate_actions("SH600519", AssetType.STOCK, start_date="2026-01-01", end_date="2026-12-31")
    assert len(cas) == 1
    assert cas[0].ex_date == "2026-12-11"
    assert cas[0].cash_dividend_per_share == pytest.approx(25.6)
    assert cas[0].source == "provider"

    # 2. Raw-only history converts shares -> lots (/100) and reuses cached Parquet across symbols
    bars_raw = prov.fetch_history("SH600519", AssetType.STOCK, "2026-12-10", "2026-12-11", raw_only=True)
    assert len(bars_raw) == 2
    assert bars_raw[0].raw_close == pytest.approx(1510.0)
    assert bars_raw[0].volume == pytest.approx(35000.0)
    assert bars_raw[0].amount == pytest.approx(5285000000.0)
    assert bars_raw[0].source == "hithink"

    bars_sz = prov.fetch_history("SZ002384", AssetType.STOCK, "2026-12-10", "2026-12-11", raw_only=True)
    assert len(bars_sz) == 1
    assert bars_sz[0].raw_close == pytest.approx(72.75)
    assert call_counts["/api/dump/market-dumps/daily-k-10d/download-url"] == 1

    # 3. Adjusted history applies multiplicative adjustment from cached Hithink CA
    bars_adj = prov.fetch_history("SH600519", AssetType.STOCK, "2026-12-10", "2026-12-11", raw_only=False)
    assert len(bars_adj) == 2
    assert bars_adj[1].adj_factor > bars_adj[0].adj_factor

    # 4. ETFs return [] cleanly so CompositeMarketProvider falls through to Tencent/AKShare
    assert prov.fetch_history("SH510300", AssetType.ETF, "2026-12-10", "2026-12-11") == []


def test_hithink_realtime_snapshot_skips_etf_for_tencent_fallback(tmp_path: Path) -> None:
    ts = _ts_ms("2026-12-11 14:45:00")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/a-share/prices/snapshot":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "success",
                    "data": {
                        "timestamp": ts,
                        "total": 1,
                        "item": [
                            {
                                "thscode": "600519.SH",
                                "ticker": "600519",
                                "last_price": 1542.0,
                                "open_price": 1538.68,
                                "high_price": 1550.0,
                                "low_price": 1530.0,
                                "prev_price": 1535.0,
                                "volume": 4968400,
                                "turnover": 7631113400.0,
                            }
                        ],
                    },
                },
            )
        if request.url.path == "/api/a-share-index/prices/snapshot":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "message": "success",
                    "data": {
                        "timestamp": ts,
                        "total": 1,
                        "item": [
                            {
                                "thscode": "000300.SH",
                                "ticker": "1B0300",
                                "last_price": 3989.75,
                                "open_price": 3976.23,
                                "high_price": 3995.91,
                                "low_price": 3970.0,
                                "prev_price": 4016.95,
                                "volume": 22779754000,
                                "turnover": 469911560000.0,
                            }
                        ],
                    },
                },
            )
        return httpx.Response(404)

    prov = HithinkProvider(
        api_key="test-key",
        base_url="https://mock.local",
        cache_dir=tmp_path / "cache",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        allow_dotenv=False,
    )
    items = [
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10),
        WatchlistItem(code="SH000300", name="沪深300", asset_type=AssetType.INDEX, limit_pct=0.10),
        WatchlistItem(code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF, limit_pct=0.10),
    ]
    quotes = prov.fetch_realtime_quotes(items)
    assert set(quotes.keys()) == {"SH600519", "SH000300"}
    assert quotes["SH600519"].price == pytest.approx(1542.0)
    assert quotes["SH600519"].prev_close == pytest.approx(1535.0)
    assert quotes["SH600519"].volume == pytest.approx(49684.0)
    assert quotes["SH600519"].trade_date == "2026-12-11"
    assert quotes["SH600519"].quote_time == "14:45:00"
    assert quotes["SH600519"].source == "hithink"
    assert quotes["SH000300"].price == pytest.approx(3989.75)


def test_composite_provider_prioritizes_hithink_only_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HITHINK_FINANCE_API_KEY", raising=False)

    comp_no_key = CompositeMarketProvider(MarketConfig(hithink_api_key=""))
    assert [p.name for p in comp_no_key.history_providers] == ["tencent", "akshare", "baostock"]
    assert [p.name for p in comp_no_key.realtime_providers] == ["tencent", "sina"]

    comp_with_key = CompositeMarketProvider(MarketConfig(hithink_api_key="sk-test-123"))
    assert [p.name for p in comp_with_key.history_providers] == ["hithink", "tencent", "akshare", "baostock"]
    assert [p.name for p in comp_with_key.realtime_providers] == ["tencent", "sina", "hithink"]
