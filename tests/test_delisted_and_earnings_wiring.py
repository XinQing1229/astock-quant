"""Unit tests for Task 2A (earnings_forecasts wiring) and Task 3 (delisted A-share backfill & PIT causality)."""

from __future__ import annotations

from datetime import date, timedelta

from astock_quant.config import load_config
from astock_quant.data.universe import (
    backfill_csi800_liq1000_pit_proxy,
    backfill_delisted_stocks_to_db,
)
from astock_quant.models import AssetType, DailyBar, UniverseSnapshotRow, WatchlistItem
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB


def _make_bars(code: str, start: str, n_days: int, base_price: float = 10.0) -> list[DailyBar]:
    d0 = date.fromisoformat(start)
    out: list[DailyBar] = []
    cur = d0
    while len(out) < n_days:
        if cur.weekday() < 5:
            px = round(base_price * (1.0 + 0.001 * len(out)), 3)
            out.append(
                DailyBar(
                    code=code,
                    trade_date=cur.isoformat(),
                    raw_open=px,
                    raw_high=px * 1.01,
                    raw_low=px * 0.99,
                    raw_close=px,
                    adj_open=px,
                    adj_high=px * 1.01,
                    adj_low=px * 0.99,
                    adj_close=px,
                    adj_factor=1.0,
                    volume=10000.0,
                    amount=px * 1_000_000.0,
                    turnover_rate=1.0,
                    is_suspended=False,
                    source="test",
                )
            )
        cur += timedelta(days=1)
    return out


def test_delisted_backfill_pit_causality_and_watchlist_isolation(tmp_path) -> None:
    db = QuantDB(str(tmp_path / "test_delist.db"))
    # Seed 1 active stock in watchlist + csi800 base snapshots
    active_wl = WatchlistItem(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
        enabled=True,
    )
    db.upsert_watchlist(active_wl)
    db.upsert_bars(_make_bars("SH600519", "2020-01-02", 40, base_price=1000.0))
    db.upsert_universe_snapshots(
        [
            UniverseSnapshotRow(
                as_of_date="2020-04-01",
                universe_name="csi800",
                code="SH600519",
                float_mv=1e12,
                float_mv_status="ok",
                is_st=False,
                fundamental_risk=False,
                industry="食品饮料",
            ),
            UniverseSnapshotRow(
                as_of_date="2021-07-01",
                universe_name="csi800",
                code="SH600519",
                float_mv=1e12,
                float_mv_status="ok",
                is_st=False,
                fundamental_risk=False,
                industry="食品饮料",
            ),
        ]
    )

    fake_roster = [
        {
            "code": "SH600145",
            "name": "*ST新亿退",
            "list_date": "1999-09-23",
            "delist_date": "2021-04-28",
            "exchange": "SSE",
        }
    ]
    fake_bars = _make_bars("SH600145", "2020-01-02", 80, base_price=5.0)

    res = backfill_delisted_stocks_to_db(
        db,
        start_date="2020-01-01",
        max_workers=1,
        roster_fetcher=lambda: fake_roster,
        bar_fetcher=lambda code, s, e: fake_bars if code == "SH600145" else [],
    )
    assert res["roster_count"] == 1
    assert res["bars_stocks_fetched"] == 1
    assert res["bars_rows_written"] == len(fake_bars)

    # 1. Watchlist must remain completely untouched
    wl_codes = [it.code for it in db.list_watchlist(enabled_only=False)]
    assert wl_codes == ["SH600519"]

    # 2. Instrument has delist_date and is_st=False (no retroactive ST taint)
    inst = db.get_instrument("SH600145")
    assert inst is not None
    assert inst.delist_date == "2021-04-28"
    assert inst.is_st is False

    # 3. Security status history has NORMAL (< delist_date) and DELISTED (>= delist_date)
    hist = [r for r in db.list_security_status_history() if r.code == "SH600145"]
    by_type = {r.status_type: r for r in hist}
    assert set(by_type.keys()) == {"NORMAL", "DELISTED"}
    assert by_type["NORMAL"].effective_to == "2021-04-27"
    assert by_type["DELISTED"].effective_from == "2021-04-28"

    # 4. PIT proxy rebuild includes SH600145 before delist_date (2020-04-01) and excludes on/after (2021-07-01)
    pit_res = backfill_csi800_liq1000_pit_proxy(db, start_date="2020-01-01")
    assert pit_res["snapshot_count"] == 2
    snaps = db.list_universe_snapshots_range(universe_name="csi800_liq1000")
    assert "SH600145" in snaps["2020-04-01"]
    assert snaps["2020-04-01"]["SH600145"].is_st is False
    assert "SH600145" not in snaps["2021-07-01"]

    # 5. ResearchServiceMixin discovers historical delisted PIT codes without mutating watchlist
    cfg = load_config()
    svc = QuantService(db=db, config=cfg)
    pit_delisted = svc._collect_pit_delisted_codes(snaps)
    assert pit_delisted == ["SH600145"]


def test_earnings_forecasts_loader_gate(tmp_path) -> None:
    from astock_quant.models import EarningsForecastEvent

    db = QuantDB(str(tmp_path / "test_ef.db"))
    db.upsert_earnings_forecasts(
        [
            EarningsForecastEvent(
                code="SH600519",
                name="贵州茅台",
                report_date="2025-12-31",
                announce_date="2026-01-15",
                forecast_type="预增",
                change_min_pct=25.0,
                change_max_pct=35.0,
                source="test",
            )
        ]
    )
    cfg = load_config()
    svc = QuantService(db=db, config=cfg)

    # Default config keeps earnings_surprise_pos in reserve -> loader returns None
    assert svc._load_earnings_forecasts_if_needed(["SH600519"], scoring_mode="alpha_static_pit") is None

    # Enabling earnings_surprise_pos in active_factors (and model_overrides) triggers PIT forecast loading
    af = dict(cfg.strategy.active_factors or {})
    af["fundamental_quality"] = ["cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm", "earnings_surprise_pos"]
    mov = dict(cfg.strategy.model_overrides or {})
    m_pit = dict(mov.get("alpha_static_pit") or {})
    m_af = dict(m_pit.get("active_factors") or {})
    m_af["fundamental_quality"] = ["cfo_to_ni_ttm", "ep_ttm", "div_yield_ttm", "earnings_surprise_pos"]
    m_pit["active_factors"] = m_af
    mov["alpha_static_pit"] = m_pit
    svc.config = cfg.model_copy(
        update={"strategy": cfg.strategy.model_copy(update={"active_factors": af, "model_overrides": mov})}
    )
    loaded = svc._load_earnings_forecasts_if_needed(
        ["SH600519"], scoring_mode="alpha_static_pit", end_date="2026-02-01"
    )
    assert loaded is not None
    assert len(loaded) == 1
    assert loaded[0]["code"] == "SH600519"
