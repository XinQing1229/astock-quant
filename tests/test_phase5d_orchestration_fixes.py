from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import AppConfig, load_config
from astock_quant.models import (
    AssetType,
    CorporateAction,
    DailyBar,
    DataQualityReport,
    OrderSide,
    RealtimeQuote,
    WatchlistItem,
)
from astock_quant.service import QuantService
from astock_quant.strategy.alpha_engine import AlphaEngine

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_config(tmp_path: Path) -> AppConfig:
    cfg = load_config(REPO_ROOT / "config" / "default.yaml")
    cfg.database.path = str(tmp_path / "quant.db")
    cfg.database.backup_dir = str(tmp_path / "backups")
    cfg.strategy.scoring_mode = "alpha_static"
    cfg.strategy.min_history_bars = 40
    return cfg


def _make_daily_bars(
    code: str,
    *,
    start_price: float = 10.0,
    n_days: int = 80,
    drift: float = 0.002,
    vol_pct: float = 0.012,
    adj_factor: float = 1.0,
    seed: int = 42,
    end_price_override: float | None = None,
) -> list[DailyBar]:
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2025-01-02", periods=n_days)
    rets = drift + rng.normal(0.0, vol_pct, size=n_days)
    close = start_price * np.cumprod(1.0 + rets)
    if end_price_override is not None:
        close[-1] = float(end_price_override)
    open_px = close * (1.0 + rng.normal(0.0, 0.003, size=n_days))
    high = np.maximum(open_px, close) * 1.01
    low = np.minimum(open_px, close) * 0.99
    volume = np.full(n_days, 2_000_000.0)
    amount = close * volume * 100.0
    bars: list[DailyBar] = []
    for idx, dt in enumerate(dates):
        c = float(close[idx])
        o = float(open_px[idx])
        h = float(high[idx])
        l = float(low[idx])
        bars.append(
            DailyBar(
                code=code,
                trade_date=dt.strftime("%Y-%m-%d"),
                raw_open=o,
                raw_high=h,
                raw_low=l,
                raw_close=c,
                adj_open=o * adj_factor,
                adj_high=h * adj_factor,
                adj_low=l * adj_factor,
                adj_close=c * adj_factor,
                adj_factor=adj_factor,
                volume=float(volume[idx]),
                amount=float(amount[idx]),
                is_suspended=False,
                source="test",
            )
        )
    return bars


def _seed_basic_service(
    tmp_path: Path,
    cfg: AppConfig | None = None,
    *,
    n_days: int = 80,
    end_price_stock1: float | None = None,
) -> tuple[QuantService, list[str]]:
    eff_cfg = cfg or _make_config(tmp_path)
    svc = QuantService(config=eff_cfg)
    svc.init_workspace(seed_watchlist=False)

    b_bench = _make_daily_bars("SH000300", start_price=3800.0, n_days=n_days, drift=0.001, seed=1)
    b_s1 = _make_daily_bars(
        "SH600519",
        start_price=10.0,
        n_days=n_days,
        drift=0.002,
        seed=2,
        end_price_override=end_price_stock1,
    )
    b_s2 = _make_daily_bars("SZ000858", start_price=20.0, n_days=n_days, drift=0.0015, seed=3)

    dates = [b.trade_date for b in b_bench]
    svc.db.upsert_trading_calendar(dates)
    svc.db.upsert_bars(b_bench, source="test")
    svc.db.upsert_bars(b_s1, source="test")
    svc.db.upsert_bars(b_s2, source="test")

    svc.add_watchlist_symbol("SH600519", name="贵州茅台", lookup_name=False)
    svc.add_watchlist_symbol("SZ000858", name="五粮液", lookup_name=False)
    return svc, dates


# ---------------------------------------------------------------------------
# [R3-1] eff_config consistency across generate_decision / record_trade
# ---------------------------------------------------------------------------


def test_r3_1_model_overrides_enable_corr_and_vol_matrices(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.enable_correlation_penalty = False
    cfg.strategy.enable_vol_targeting = False
    cfg.strategy.model_overrides = {
        "alpha_static": {
            "enable_correlation_penalty": True,
            "enable_vol_targeting": True,
        }
    }
    svc, _ = _seed_basic_service(tmp_path, cfg)

    import astock_quant.services.decision_service as decision_mod

    real_alloc = decision_mod.allocate_orders
    captured: dict[str, Any] = {}

    def _spy_alloc(*args: Any, **kwargs: Any) -> Any:
        captured["corr_matrix"] = kwargs.get("corr_matrix")
        captured["cov_matrix"] = kwargs.get("cov_matrix")
        return real_alloc(*args, **kwargs)

    monkeypatch.setattr(decision_mod, "allocate_orders", _spy_alloc)
    svc.generate_decision(account="paper", mode="review", save_report=False)

    assert captured["corr_matrix"] is not None
    assert not captured["corr_matrix"].empty
    assert captured["cov_matrix"] is not None
    assert not captured["cov_matrix"].empty


def test_r3_1_record_trade_honors_model_override_cooldown(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.strategy.stop_loss_cooldown_days = 0
    cfg.strategy.model_overrides = {
        "alpha_static": {
            "stop_loss_cooldown_days": 5,
        }
    }
    svc, dates = _seed_basic_service(tmp_path, cfg)
    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=1000,
        available_shares=1000,
        avg_cost=10.0,
        entry_date=dates[10],
    )
    svc.record_trade(
        account="paper",
        trade_date=dates[-1],
        code="SH600519",
        side=OrderSide.SELL,
        shares=1000,
        price=8.0,
        note="硬止损测试",
    )
    cooldowns = svc.db.list_stop_loss_cooldowns("paper")
    assert len(cooldowns) == 1
    assert cooldowns[0].code == "SH600519"


# ---------------------------------------------------------------------------
# [R3-2] Read-only isolation (save_report=False / preclose) & atomic review commit
# ---------------------------------------------------------------------------


def test_r3_2_save_report_false_and_preclose_do_not_mutate_db_state(tmp_path: Path) -> None:
    svc, dates = _seed_basic_service(tmp_path, end_price_stock1=12.8)
    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=1000,
        available_shares=0,
        avg_cost=10.0,
        entry_date=dates[20],
        peak_price=10.0,
    )

    # 1. review with save_report=False must not mutate DB
    rep_ro = svc.generate_decision(account="paper", mode="review", save_report=False)
    pos_db = svc.db.get_position("paper", "SH600519")
    assert pos_db is not None
    assert pos_db.available_shares == 0
    assert pos_db.peak_price == pytest.approx(10.0)
    assert pos_db.trailing_activated is False
    assert svc.db.get_meta("dd_guard_last_date:paper") is None
    # In-memory report summary reflects effective T+1 unlock & peak
    rep_pos = next(p for p in rep_ro.summary.positions if p.code == "SH600519")
    assert rep_pos.available_shares == 1000
    assert rep_pos.peak_price >= 12.8

    # 2. preclose with save_report=True saves signal report ONLY, never mutates position/dd_guard
    quote = RealtimeQuote(
        code="SH600519",
        name="贵州茅台",
        trade_date=dates[-1],
        quote_time="14:30:00",
        price=13.5,
        open=12.6,
        high=13.6,
        low=12.5,
        prev_close=12.5,
        volume=1_500_000.0,
        amount=13.5 * 1_500_000.0 * 100.0,
        limit_up=13.75,
        limit_down=11.25,
        source="test",
    )
    rep_pre = svc.generate_decision(
        account="paper",
        mode="preclose",
        save_report=True,
        prefetched_quotes={"SH600519": quote},
        auto_sync_stale=False,
        record_snapshots=False,
    )
    pos_after_pre = svc.db.get_position("paper", "SH600519")
    assert pos_after_pre is not None
    assert pos_after_pre.available_shares == 0
    assert pos_after_pre.peak_price == pytest.approx(10.0)
    assert pos_after_pre.trailing_activated is False
    assert svc.db.get_meta("dd_guard_last_date:paper") is None
    assert rep_pre.summary.positions[0].peak_price >= 13.5
    assert svc.db.get_latest_signal_report("paper", mode="preclose") is not None


def test_r3_2_review_save_report_atomic_rollback_and_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, dates = _seed_basic_service(tmp_path, end_price_stock1=12.8)
    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=1000,
        available_shares=0,
        avg_cost=10.0,
        entry_date=dates[20],
        peak_price=10.0,
    )

    real_save = svc.db.save_signal_report

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated report persistence failure")

    monkeypatch.setattr(svc.db, "save_signal_report", _boom)
    with pytest.raises(RuntimeError, match="simulated report persistence failure"):
        svc.generate_decision(account="paper", mode="review", save_report=True)

    # All preceding writes (T+1 unlock, peak_price, dd_guard_*) must be rolled back
    pos_rb = svc.db.get_position("paper", "SH600519")
    assert pos_rb is not None
    assert pos_rb.available_shares == 0
    assert pos_rb.peak_price == pytest.approx(10.0)
    assert pos_rb.trailing_activated is False
    assert svc.db.get_meta("dd_guard_last_date:paper") is None

    # Restore and verify atomic commit succeeds + cache fingerprint matches
    monkeypatch.setattr(svc.db, "save_signal_report", real_save)
    rep_ok = svc.generate_decision(account="paper", mode="review", save_report=True)
    pos_ok = svc.db.get_position("paper", "SH600519")
    assert pos_ok is not None
    assert pos_ok.available_shares == 1000
    assert pos_ok.peak_price >= 12.8
    assert svc.db.get_meta("dd_guard_last_date:paper") == dates[-1]
    cached = svc.get_cached_decision("paper", mode="review")
    assert cached is not None
    assert cached.state_fingerprint == rep_ok.state_fingerprint


# ---------------------------------------------------------------------------
# [R3-3] Complete decision fingerprint & unified data readiness gate
# ---------------------------------------------------------------------------


def test_r3_3_fingerprint_invalidates_across_new_dimensions(tmp_path: Path) -> None:
    svc, dates = _seed_basic_service(tmp_path)
    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=1000,
        available_shares=1000,
        avg_cost=10.0,
        entry_date=dates[20],
        entry_atr=0.25,
    )

    fp_base = svc.compute_decision_fingerprint("paper")
    assert svc.compute_decision_fingerprint("paper", as_of_date=dates[-1]) != fp_base

    # 1. fundamental_risk change
    inst = svc.db.get_instrument("SH600519")
    assert inst is not None
    svc.db.upsert_instrument(inst.model_copy(update={"fundamental_risk": True}), overwrite_manual_fields=True)
    fp_fr = svc.compute_decision_fingerprint("paper")
    assert fp_fr != fp_base

    # 2. position entry_atr change
    svc.import_position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        shares=1000,
        available_shares=1000,
        avg_cost=10.0,
        entry_date=dates[20],
        entry_atr=0.95,
    )
    fp_atr = svc.compute_decision_fingerprint("paper")
    assert fp_atr != fp_fr

    # 3. config.universe change
    svc.config.universe.min_avg_daily_amount += 1_000_000.0
    fp_uni = svc.compute_decision_fingerprint("paper")
    assert fp_uni != fp_atr

    # 4. corporate_actions version change
    svc.db.upsert_corporate_actions(
        [
            CorporateAction(
                code="SH600519",
                ex_date=dates[-2],
                cash_dividend_per_share=0.5,
                bonus_shares_ratio=0.0,
                source="manual",
            )
        ]
    )
    fp_ca = svc.compute_decision_fingerprint("paper")
    assert fp_ca != fp_uni

    # 5. peak_unit_nav change
    svc.ledger.record_nav_snapshot("paper", dates[-2], {"SH600519": 25.0})
    fp_nav = svc.compute_decision_fingerprint("paper")
    assert fp_nav != fp_ca


def test_r3_3_small_pool_enforces_benchmark_and_allow_degraded_data_bypass(tmp_path: Path) -> None:
    svc, dates = _seed_basic_service(tmp_path)
    # Remove the latest bar of benchmark SH000300 so benchmark is stale even though pool has only 2 stocks (< 20)
    with svc.db._conn() as conn:
        conn.execute("DELETE FROM daily_bars WHERE code = 'SH000300' AND trade_date = ?", (dates[-1],))

    with pytest.raises(RuntimeError, match="数据质量门禁拦截复盘"):
        svc.generate_decision(account="paper", mode="review", save_report=False)

    # allow_degraded_data=True bypasses the gate and stamps a warning note
    rep = svc.generate_decision(
        account="paper",
        mode="review",
        save_report=False,
        allow_degraded_data=True,
    )
    assert any("--force" in n for n in rep.notes)


# ---------------------------------------------------------------------------
# [R3-4] Dual-ledger shared MarketContext & real snapshot_scales
# ---------------------------------------------------------------------------


def test_r3_4_dual_decisions_score_once_and_record_real_snapshot_scales(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, dates = _seed_basic_service(tmp_path)
    next_td = (pd.Timestamp(dates[-1]) + pd.offsets.BDay(1)).strftime("%Y-%m-%d")
    svc.db.upsert_trading_calendar([*dates, next_td])

    quotes = {
        "SH000300": RealtimeQuote(
            code="SH000300",
            name="沪深300",
            trade_date=next_td,
            quote_time="11:00:00",
            price=4000.0,
            open=3990.0,
            high=4010.0,
            low=3980.0,
            prev_close=3990.0,
            volume=1_000_000.0,
            amount=4_000_000_000.0,
            limit_up=4389.0,
            limit_down=3591.0,
            source="test",
        ),
        "SH600519": RealtimeQuote(
            code="SH600519",
            name="贵州茅台",
            trade_date=next_td,
            quote_time="11:00:00",
            price=12.0,
            open=11.9,
            high=12.1,
            low=11.8,
            prev_close=11.9,
            volume=800_000.0,
            amount=12.0 * 800_000.0 * 100.0,
            limit_up=13.09,
            limit_down=10.71,
            source="test",
        ),
        "SZ000858": RealtimeQuote(
            code="SZ000858",
            name="五粮液",
            trade_date=next_td,
            quote_time="11:00:00",
            price=22.0,
            open=21.9,
            high=22.1,
            low=21.8,
            prev_close=21.9,
            volume=900_000.0,
            amount=22.0 * 900_000.0 * 100.0,
            limit_up=24.09,
            limit_down=19.71,
            source="test",
        ),
    }
    monkeypatch.setattr(svc.market_data, "fetch_realtime_quotes", lambda _items: quotes)

    real_score = AlphaEngine.score_cross_section
    score_calls = 0

    def _counted_score(self: AlphaEngine, *args: Any, **kwargs: Any) -> Any:
        nonlocal score_calls
        score_calls += 1
        return real_score(self, *args, **kwargs)

    monkeypatch.setattr(AlphaEngine, "score_cross_section", _counted_score)

    svc.create_paper_account(
        account="paper_alt",
        label="模拟盘2",
        initial_capital=100000.0,
    )
    reports = svc.generate_dual_decisions(
        accounts=["paper", "paper_alt"],
        mode="preclose",
        save_report=True,
        auto_sync=False,
    )
    assert set(reports.keys()) == {"paper", "paper_alt"}
    assert score_calls == 1

    with svc.db._conn() as conn:
        rows = conn.execute(
            "SELECT code, volume_scale FROM intraday_snapshots WHERE trade_date = ?",
            (next_td,),
        ).fetchall()
    scales = {str(r["code"]): float(r["volume_scale"]) for r in rows}
    assert "SH600519" in scales
    assert scales["SH600519"] > 1.0


# ---------------------------------------------------------------------------
# [R3-5] Forced backup on reset_account, atomic confirm_preclose_orders,
#        historical BUY ATR no-lookahead, reload_config, daily_runner failure
# ---------------------------------------------------------------------------


def test_r3_5_reset_account_forces_backup_bypassing_same_day_cooldown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, _ = _seed_basic_service(tmp_path)
    real_backup = svc.db.create_ledger_backup
    backup_calls = 0

    def _spy_backup(*args: Any, **kwargs: Any) -> Path:
        nonlocal backup_calls
        backup_calls += 1
        return real_backup(*args, **kwargs)

    monkeypatch.setattr(svc.db, "create_ledger_backup", _spy_backup)

    # First write triggers automatic backup
    svc.adjust_cash("paper", 180_000.0)
    assert backup_calls == 1

    # Second normal write on the same day respects same-day cooldown
    svc.adjust_cash("paper", 175_000.0)
    assert backup_calls == 1

    # reset_account forces immediate backup regardless of same-day cooldown
    svc.reset_account("paper", initial_capital=200_000.0)
    assert backup_calls == 2
    assert list((tmp_path / "backups").glob("ledger_*.db"))


def test_r3_5_confirm_preclose_orders_atomic_rollback(tmp_path: Path) -> None:
    svc, dates = _seed_basic_service(tmp_path)
    svc.adjust_cash("paper", 50_000.0)

    res = svc.confirm_preclose_orders(
        account="paper",
        entries=[
            {"code": "SH600519", "side": "BUY", "shares": 100, "price": 10.0},
            # Second trade exceeds available cash -> entire batch must roll back
            {"code": "SZ000858", "side": "BUY", "shares": 100_000, "price": 100.0},
        ],
        trade_date=dates[-1],
    )
    assert res["recorded"] == []
    assert res["skipped"] == []
    assert len(res["errors"]) == 1

    acct = svc.db.get_account("paper")
    assert acct is not None
    assert acct["cash"] == pytest.approx(50_000.0)
    assert svc.db.list_positions("paper") == []
    assert svc.db.list_trades("paper") == []


def test_r3_5_historical_buy_entry_atr_no_lookahead(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    svc = QuantService(config=cfg)
    svc.init_workspace(seed_watchlist=False)
    svc.add_watchlist_symbol("SH600519", name="贵州茅台", lookup_name=False)

    dates = pd.bdate_range("2025-01-02", periods=40)
    bars: list[DailyBar] = []
    for idx, dt in enumerate(dates):
        if idx < 25:
            # Calm regime: daily range ~0.2
            px = 10.0 + idx * 0.02
            hi, lo = px + 0.1, px - 0.1
        else:
            # Future extreme volatility: daily range ~20.0
            px = 100.0 + (idx - 25) * 5.0
            hi, lo = px + 10.0, px - 10.0
        bars.append(
            DailyBar(
                code="SH600519",
                trade_date=dt.strftime("%Y-%m-%d"),
                raw_open=px,
                raw_high=hi,
                raw_low=lo,
                raw_close=px,
                adj_open=px,
                adj_high=hi,
                adj_low=lo,
                adj_close=px,
                adj_factor=1.0,
                volume=1_000_000.0,
                amount=px * 1_000_000.0 * 100.0,
                is_suspended=False,
                source="test",
            )
        )
    svc.db.upsert_bars(bars, source="test")

    hist_buy_date = dates[24].strftime("%Y-%m-%d")
    svc.record_trade(
        account="paper",
        trade_date=hist_buy_date,
        code="SH600519",
        side=OrderSide.BUY,
        shares=100,
        price=10.48,
    )
    pos = svc.db.get_position("paper", "SH600519")
    assert pos is not None
    assert 0.0 < pos.entry_atr < 1.0


def test_r3_5_reload_config_refreshes_market_data_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_yaml = tmp_path / "user.yaml"
    monkeypatch.setattr("astock_quant.config.USER_CONFIG_PATH", user_yaml)
    cfg = _make_config(tmp_path)
    svc = QuantService(config=cfg)

    svc.update_user_settings({"market": {"sync_max_workers": 4, "request_timeout_sec": 18.0}})
    assert svc.market_data.config.market.sync_max_workers == 4
    assert svc.market_data.provider.config.request_timeout_sec == pytest.approx(18.0)


def test_r3_5_daily_runner_catches_exception_persists_failed_and_notifies(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svc, dates = _seed_basic_service(tmp_path)
    run_dt = dates[-1]

    monkeypatch.setattr(svc.market_data, "ensure_trading_calendar", lambda **_kw: (False, []))
    monkeypatch.setattr(svc.market_data, "reconcile_batch", lambda *_a, **_kw: {"mismatched_symbols": []})
    monkeypatch.setattr(svc, "sync_market_data", lambda **_kw: ({}, {}))
    monkeypatch.setattr(
        svc,
        "audit_data_quality",
        lambda **_kw: DataQualityReport(checked_at=run_dt, schema_version=7, total_symbols=2, total_bars=160),
    )

    def _raise_decision(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom_in_decision")

    monkeypatch.setattr(svc, "generate_dual_decisions", _raise_decision)

    import astock_quant.scheduler.daily_runner as runner_mod

    sent_alerts: list[tuple[str, str]] = []

    def _fake_webhook(_cfg: Any, title: str, body: str, **_kw: Any) -> tuple[bool, str]:
        sent_alerts.append((title, body))
        return True, "ok"

    monkeypatch.setattr(runner_mod, "send_webhook", _fake_webhook)

    res = svc.run_daily_workflow("review", run_date=run_dt, notify=True, force=True)
    assert res.status == "failed"
    assert res.notified is True
    assert any("boom_in_decision" in w for w in res.warnings)
    assert len(sent_alerts) == 1
    assert "执行异常" in sent_alerts[0][0]

    raw_meta = svc.db.get_meta(f"daily_workflow:review:{run_dt}")
    assert raw_meta is not None
    state = json.loads(raw_meta)
    assert state["status"] == "failed"
    assert "boom_in_decision" in state["error"]


# ---------------------------------------------------------------------------
# [R3-6] run_sensitivity_check default initial_capital & PnL corrupt report guard
# ---------------------------------------------------------------------------


def test_r3_6_sensitivity_default_capital_and_corrupt_report_tolerance(tmp_path: Path) -> None:
    sig = inspect.signature(QuantService.run_sensitivity_check)
    assert sig.parameters["initial_capital"].default is None

    svc, dates = _seed_basic_service(tmp_path)
    # Seed a corrupted legacy review report before dates[-1]
    with svc.db._conn() as conn:
        conn.execute(
            """
            INSERT INTO daily_signals(account, trade_date, mode, profile_name, payload_json, created_at)
            VALUES ('paper', ?, 'review', 'balanced', '{"broken": true}', '2025-01-01 15:40:00')
            """,
            (dates[-2],),
        )

    pnl = svc.get_daily_pnl_breakdown("paper", trade_date=dates[-1])
    assert pnl.trade_date == dates[-1]
