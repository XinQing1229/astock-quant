from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from astock_quant.backtest import engine as backtest_engine_mod
from astock_quant.config import AppConfig, load_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.models import (
    AssetType,
    DailyBar,
    InstrumentMeta,
    OrderSide,
    Position,
    SecurityStatusRecord,
    WatchlistItem,
)
from astock_quant.portfolio.fill_kernel import apply_fill as real_apply_fill
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.strategy import alpha_engine as alpha_engine_mod
from astock_quant.strategy.alpha_engine import (
    AlphaEngine,
    PanelSpec,
    build_panel,
    clear_factor_matrix_cache,
)
from astock_quant.strategy.indicators import compute_indicators
from astock_quant.strategy.pipeline import DecisionPipeline

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_config(tmp_path: Path) -> AppConfig:
    cfg = load_config(REPO_ROOT / "config" / "default.yaml")
    cfg.database.path = str(tmp_path / "quant.db")
    cfg.database.backup_dir = str(tmp_path / "backups")
    cfg.strategy.scoring_mode = "alpha_static"
    cfg.strategy.min_history_bars = 40
    cfg.strategy.min_avg_daily_amount = 0.0
    cfg.universe.min_avg_daily_amount = 0.0
    return cfg


def _make_bars(
    code: str,
    *,
    closes: list[float] | None = None,
    n_days: int = 80,
    start_price: float = 10.0,
    drift: float = 0.002,
    seed: int = 42,
    source: str = "test",
) -> list[DailyBar]:
    dates = pd.bdate_range("2025-01-02", periods=len(closes) if closes is not None else n_days)
    if closes is None:
        rng = np.random.default_rng(seed)
        rets = drift + rng.normal(0.0, 0.01, size=len(dates))
        px = start_price * np.cumprod(1.0 + rets)
    else:
        px = np.asarray(closes, dtype=float)
    bars: list[DailyBar] = []
    for idx, dt in enumerate(dates):
        c = float(px[idx])
        o = c * 0.998
        h = c * 1.01
        l = c * 0.99
        vol = 2_000_000.0
        bars.append(
            DailyBar(
                code=code,
                trade_date=dt.strftime("%Y-%m-%d"),
                raw_open=o,
                raw_high=h,
                raw_low=l,
                raw_close=c,
                adj_open=o,
                adj_high=h,
                adj_low=l,
                adj_close=c,
                adj_factor=1.0,
                volume=vol,
                amount=c * vol * 100.0,
                is_suspended=False,
                source=source,
            )
        )
    return bars


def _bars_to_df(bars: list[DailyBar]) -> pd.DataFrame:
    return pd.DataFrame([b.model_dump() for b in bars])


def test_decision_pipeline_all_methods_end_to_end(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    pipeline = DecisionPipeline.from_config(cfg)
    profile = cfg.active_risk_profile

    bench_df = _bars_to_df(_make_bars("SH000300", start_price=3800.0, n_days=80, seed=1))
    items = [
        WatchlistItem(
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            limit_pct=0.10,
            use_market_regime=True,
        ),
        WatchlistItem(
            code="SZ000001",
            name="平安银行",
            asset_type=AssetType.STOCK,
            limit_pct=0.10,
            use_market_regime=True,
        ),
    ]
    bars_by_code = {
        it.code: _bars_to_df(_make_bars(it.code, start_price=20.0 + i * 5.0, n_days=80, seed=10 + i))
        for i, it in enumerate(items)
    }
    as_of_date = str(bars_by_code["SH600519"].iloc[-1]["trade_date"])

    regime = pipeline.evaluate_regime(bench_df, profile, benchmark_code="SH000300")
    assert regime.benchmark_code == "SH000300"

    comp_regime, style_regimes = pipeline.evaluate_style_regimes({"SH000300": bench_df}, profile)
    assert "SH000300" in style_regimes
    assert comp_regime.trade_date == regime.trade_date

    panel = pipeline.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
    )
    assert not panel.total_scores.empty

    cross = pipeline.score_cross_section(
        items=items,
        bars_by_code=bars_by_code,
        as_of_date=as_of_date,
        benchmark_df=bench_df,
    )
    assert set(cross.keys()) == {"SH600519", "SZ000001"}

    ind_df = compute_indicators(bars_by_code["SH600519"])
    sig = pipeline.score_single_symbol(
        items[0],
        ind_df,
        bench_df,
        regime,
        position=None,
        profile=profile,
    )
    assert sig.code == "SH600519"

    pos = Position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=20.0,
        entry_date="2025-02-01",
        entry_atr=0.4,
        peak_price=22.0,
    )
    risk = pipeline.evaluate_symbol_risk(
        item=items[0],
        latest_row=ind_df.iloc[-1],
        prev_row=ind_df.iloc[-2],
        position=pos,
        profile=profile,
        atr_raw=0.4,
    )
    assert risk.hard_stop_price is not None

    pretrade = pipeline.evaluate_pretrade(
        item=items[0],
        bars_df=bars_by_code["SH600519"],
        trade_date=as_of_date,
    )
    assert pretrade.passed is True


def test_backtest_engine_routes_fills_through_apply_fill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.rebalance_frequency = "daily"
    cfg.strategy.min_holding_days = 0
    cfg.strategy.min_history_bars = 25
    cfg.strategy.min_listing_days = 0
    cfg.strategy.enable_price_anomaly_guard = False
    cfg.strategy.defensive_etf_buy_threshold = 40.0

    calls: list[OrderSide] = []

    def _spy_apply_fill(*args: Any, **kwargs: Any):
        calls.append(kwargs["side"])
        return real_apply_fill(*args, **kwargs)

    monkeypatch.setattr(backtest_engine_mod, "apply_fill", _spy_apply_fill)

    # Gentle uptrend with small alternation for warmup/entry, followed by -3.5%/day decline for hard stop sell
    up = [10.0 * (1.006 ** i) * (1.0 + 0.002 * ((-1) ** i)) for i in range(75)]
    down = [up[-1] * (0.965 ** j) for j in range(1, 21)]
    closes_a = up + down
    closes_bench = [3500.0 * (1.003 ** i) for i in range(len(closes_a))]

    item = WatchlistItem(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        limit_pct=0.10,
        use_market_regime=False,
    )
    bars_a = _make_bars("SH510300", closes=closes_a)
    bars_bm = _make_bars("SH000300", closes=closes_bench)

    res = backtest_engine_mod.BacktestEngine(cfg).run(
        items=[item],
        bars_by_code={"SH510300": _bars_to_df(bars_a)},
        benchmark_df=_bars_to_df(bars_bm),
        start_date=bars_a[65].trade_date,
        end_date=bars_a[-1].trade_date,
        initial_capital=100_000.0,
        fill_mode="next_open",
        profile_name="aggressive",
    )

    assert len(res.trades) >= 2
    assert OrderSide.BUY in calls
    assert OrderSide.SELL in calls


def test_alpha_engine_lru_factor_matrix_cache_hit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_factor_matrix_cache()
    cfg = _make_config(tmp_path)
    engine = AlphaEngine(cfg)

    items = [
        WatchlistItem(
            code="SH600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            limit_pct=0.10,
            use_market_regime=True,
        ),
        WatchlistItem(
            code="SZ000001",
            name="平安银行",
            asset_type=AssetType.STOCK,
            limit_pct=0.10,
            use_market_regime=True,
        ),
    ]
    bars_by_code = {
        it.code: _bars_to_df(_make_bars(it.code, start_price=15.0 + i, n_days=80, seed=20 + i))
        for i, it in enumerate(items)
    }
    bench_df = _bars_to_df(_make_bars("SH000300", start_price=3800.0, n_days=80, seed=2))

    real_compute = alpha_engine_mod.compute_factor_panels
    compute_calls = 0

    def _counting_compute(*args: Any, **kwargs: Any):
        nonlocal compute_calls
        compute_calls += 1
        return real_compute(*args, **kwargs)

    monkeypatch.setattr(alpha_engine_mod, "compute_factor_panels", _counting_compute)

    engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        dataset_hash="hash_lru_001",
    )
    engine.compute_panel_scores(
        items=items,
        bars_by_code=bars_by_code,
        benchmark_df=bench_df,
        dataset_hash="hash_lru_001",
    )
    assert compute_calls == 1

    # Without dataset_hash, synthetic calls do not use or collide in the shared cache
    engine.compute_panel_scores(items=items, bars_by_code=bars_by_code, benchmark_df=bench_df)
    assert compute_calls == 2


def test_market_data_source_health_demotion_and_reset(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = QuantDB(tmp_path / "mds_health.db")
    mds = MarketDataService(db, cfg)

    seed_bars = _make_bars("SH600000", n_days=5, source="tencent")
    db.upsert_bars(seed_bars, source="tencent")
    mds._record_sync_success("SH600000", AssetType.STOCK, "tencent")
    db.upsert_trading_calendar([b.trade_date for b in seed_bars] + ["2025-01-10"])

    seen_preferred: list[str | None] = []
    next_day_bar = _make_bars("SH600000", n_days=6, source="akshare")[-1]

    def _fallback_fetch(
        code: str,
        asset_type: AssetType,
        start_date: str,
        end_date: str,
        preferred_source: str | None = None,
        **kwargs: Any,
    ) -> list[DailyBar]:
        seen_preferred.append(preferred_source)
        # Return bar from fallback source "akshare" even when preferred_source="tencent"
        return [next_day_bar]

    mds.provider.fetch_history = _fallback_fetch  # type: ignore[method-assign]

    # Trigger 3 fallback occurrences while preferred_source="tencent" (via stickiness)
    for _ in range(3):
        mds.db.upsert_sync_state(
            mds.db.get_sync_state("SH600000").model_copy(update={"last_source": "tencent"})  # type: ignore[union-attr]
        )
        mds.sync_symbol("SH600000", AssetType.STOCK, end_date="2025-01-10")

    assert seen_preferred[:3] == ["tencent", "tencent", "tencent"]
    assert mds._source_failure_counts["tencent"] == 3

    # 4th call demotes tencent -> preferred_source is None
    mds.db.upsert_sync_state(
        mds.db.get_sync_state("SH600000").model_copy(update={"last_source": "tencent"})  # type: ignore[union-attr]
    )
    mds.sync_symbol("SH600000", AssetType.STOCK, end_date="2025-01-10")
    assert seen_preferred[3] is None

    # Explicit successful sync from tencent resets its failure counter to 0
    tencent_bar = next_day_bar.model_copy(update={"source": "tencent"})
    mds.provider.fetch_history = lambda *a, **kw: [tencent_bar]  # type: ignore[method-assign]
    mds.sync_symbol("SH600000", AssetType.STOCK, preferred_source="tencent", end_date="2025-01-10")
    assert mds._source_failure_counts["tencent"] == 0


def test_service_cached_decision_as_of_date_and_model_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.model_overrides = {
        "alpha_static": {
            "enable_continuous_regime": False,
        }
    }
    svc = QuantService(config=cfg, db_path=cfg.database.path)
    svc.add_watchlist_symbol("SH600519", name="贵州茅台", lookup_name=False)

    bm_bars = _make_bars("SH000300", start_price=3800.0, n_days=80, source="test")
    sym_bars = _make_bars("SH600519", start_price=18.0, n_days=80, source="test")
    svc.db.upsert_trading_calendar([b.trade_date for b in bm_bars])
    svc.db.upsert_bars(bm_bars, source="test")
    svc.db.upsert_bars(sym_bars, source="test")

    rep = svc.generate_decision(account="paper", mode="review")
    assert rep.state_fingerprint == svc.compute_decision_fingerprint(
        "paper", rep.profile_name, as_of_date=rep.as_of_date
    )
    assert svc.get_cached_decision("paper", mode="review", as_of_date=rep.as_of_date) is not None
    assert svc.get_cached_decision("paper", mode="review", as_of_date="1999-01-01") is None

    seen_cont_flags: list[bool] = []
    real_from_config = DecisionPipeline.from_config

    def _spy_from_config(cls: type[DecisionPipeline], eff_cfg: AppConfig) -> DecisionPipeline:
        seen_cont_flags.append(bool(eff_cfg.strategy.enable_continuous_regime))
        return real_from_config(eff_cfg)

    monkeypatch.setattr(DecisionPipeline, "from_config", classmethod(_spy_from_config))

    # diagnose_symbol & compute_positions_hard_stops respect model_overrides via resolve_effective_config()
    _, sig, _ = svc.diagnose_symbol("SH600519", account="paper")
    assert sig is not None

    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=100,
        available_shares=100,
        avg_cost=18.0,
        entry_date=sym_bars[-10].trade_date,
        entry_atr=0.3,
    )
    pos_list = svc.list_positions("paper")
    stops = svc.compute_positions_hard_stops(pos_list)
    assert stops["SH600519"] is not None and stops["SH600519"] > 0.0
    assert len(seen_cont_flags) >= 2
    assert all(flag is False for flag in seen_cont_flags)


def test_security_status_history_pit_governs_alpha_and_backtest(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.min_history_bars = 25
    cfg.strategy.rebalance_frequency = "daily"
    cfg.strategy.min_holding_days = 0

    bars_a = _make_bars("SH600001", closes=[10.0 * (1.01 ** i) for i in range(70)])
    bars_bm = _make_bars("SH000300", closes=[3500.0 * (1.002 ** i) for i in range(70)])
    df_a = _bars_to_df(bars_a)
    df_bm = _bars_to_df(bars_bm)

    st_from = bars_a[30].trade_date
    st_to = bars_a[49].trade_date
    normal_from = bars_a[50].trade_date
    status_history = [
        SecurityStatusRecord(
            code="SH600001",
            status_type="ST",
            effective_from=st_from,
            effective_to=st_to,
        ),
        SecurityStatusRecord(
            code="SH600001",
            status_type="NORMAL",
            effective_from=normal_from,
        ),
    ]
    item = WatchlistItem(
        code="SH600001",
        name="测试股",
        asset_type=AssetType.STOCK,
        limit_pct=0.10,
        use_market_regime=True,
    )
    inst = InstrumentMeta(code="SH600001", name="测试股", asset_type=AssetType.STOCK, is_st=False)

    panel = build_panel(
        PanelSpec(
            items=[item],
            bars_by_code={"SH600001": df_a},
            benchmark_df=df_bm,
            instruments_by_code={"SH600001": inst},
            config=cfg,
            security_status_history=status_history,
        )
    )
    assert bool(panel.valid_mask.at[st_from, "SH600001"]) is False
    assert bool(panel.valid_mask.at[st_to, "SH600001"]) is False
    assert bool(panel.valid_mask.at[normal_from, "SH600001"]) is True

    # In BacktestEngine, DELISTED status during [bars_a[30], bars_a[-1]] blocks all buys
    delist_history = [
        SecurityStatusRecord(
            code="SH600001",
            status_type="DELISTED",
            effective_from=bars_a[25].trade_date,
        )
    ]
    res = backtest_engine_mod.BacktestEngine(cfg, security_status_history=delist_history).run(
        items=[item],
        bars_by_code={"SH600001": df_a},
        benchmark_df=df_bm,
        start_date=bars_a[30].trade_date,
        end_date=bars_a[-1].trade_date,
        initial_capital=100_000.0,
        fill_mode="next_open",
        instruments_by_code={"SH600001": inst},
    )
    assert res.trades == []


def test_facade_isolation_and_config_defaults() -> None:
    from astock_quant.models import BacktestMetrics

    web_server_files = sorted((REPO_ROOT / "src" / "astock_quant" / "web_server").glob("*.py"))
    cli_src = (REPO_ROOT / "src" / "astock_quant" / "cli" / "app.py").read_text(encoding="utf-8")

    checks: list[tuple[str, set[str]]] = [
        (p.read_text(encoding="utf-8"), {"db", "ledger"} if p.name == "routes_front.py" else set())
        for p in web_server_files
    ]
    checks.append((cli_src, {"ledger"}))

    for src, forbidden_attrs in checks:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                if node.value.id == "service":
                    assert node.attr not in forbidden_attrs, f"Forbidden service.{node.attr}"
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("astock_quant.strategy"), f"Forbidden strategy import: {node.module}"

    fields = set(BacktestMetrics.model_fields.keys())
    assert "price_excess_return" in fields
    assert "estimated_dividend_gap" in fields
    assert "estimated_tr_excess_return" in fields

    cfg = load_config(REPO_ROOT / "config" / "default.yaml")
    assert cfg.market.reconcile_max_pool_symbols is None
