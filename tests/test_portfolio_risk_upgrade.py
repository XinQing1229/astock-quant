from __future__ import annotations

import csv
import importlib
import io
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from astock_quant.backtest.engine import BacktestEngine
from astock_quant.backtest.metrics import compute_risk_attribution
from astock_quant.cli.app import app as cli_app
from astock_quant.config import AppConfig, FeeConfig, RiskProfile, StrategyConfig, load_config
from astock_quant.data.symbol import compute_style_weights, default_style_benchmark
from astock_quant.models import (
    AccountSummary,
    AssetType,
    BacktestResult,
    CashFlowRecord,
    ConditionalOrderSpec,
    CorporateAction,
    DailyBar,
    DecisionReport,
    DrawdownGuardState,
    FactorBreakdown,
    InstrumentMeta,
    MarketRegime,
    OrderPlan,
    OrderSide,
    PortfolioRiskSnapshot,
    Position,
    RegimeStatus,
    RiskAttributionSummary,
    RiskEvaluation,
    RiskEventRecord,
    RiskRuleAttribution,
    SignalAction,
    SignalResult,
    StopLossCooldown,
    WatchlistItem,
)
from astock_quant.notify.webhook import format_decision_markdown
from astock_quant.portfolio.allocator import allocate_orders
from astock_quant.portfolio.conditional_orders import (
    build_conditional_orders,
    export_conditional_orders_csv,
    export_conditional_orders_markdown,
)
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.portfolio.risk_model import (
    build_portfolio_risk_snapshot,
    compute_correlated_cluster_weight,
    compute_shrunk_cov_from_returns,
    compute_shrunk_covariance_matrix,
    compute_vol_target_scale,
    evaluate_drawdown_guard,
)
from astock_quant.service import QuantService
from astock_quant.storage.db import QuantDB
from astock_quant.storage.migrations import LATEST_SCHEMA_VERSION, apply_migrations
from astock_quant.strategy.pretrade_gate import PreTradeCheckResult, evaluate_pretrade_gate
from astock_quant.strategy.risk import evaluate_risk
from astock_quant.strategy.scorer import score_symbol
from astock_quant.web.dashboard import _build_nav_figure


# ============================================================
# Shared Test Builders
# ============================================================


def _biz_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_bars(
    code: str,
    dates: list[str],
    closes: list[float],
    *,
    amount_each: float = 8e7,
    volume_each: float = 500_000.0,
) -> pd.DataFrame:
    rows = []
    for dt, c in zip(dates, closes):
        rows.append(
            {
                "code": code,
                "trade_date": dt,
                "raw_open": round(c * 0.998, 4),
                "raw_high": round(c * 1.01, 4),
                "raw_low": round(c * 0.99, 4),
                "raw_close": round(c, 4),
                "adj_open": round(c * 0.998, 4),
                "adj_high": round(c * 1.01, 4),
                "adj_low": round(c * 0.99, 4),
                "adj_close": round(c, 4),
                "adj_factor": 1.0,
                "volume": float(volume_each),
                "amount": float(amount_each),
                "turnover_rate": 1.5,
                "is_suspended": False,
            }
        )
    return pd.DataFrame(rows)


def _upsert_bars_df(db: QuantDB, df: pd.DataFrame) -> None:
    bars = [DailyBar(**row) for row in df.to_dict("records")]
    db.upsert_bars(bars, source="test")


def _make_regime(
    regime: MarketRegime = MarketRegime.BULL,
    max_total_exposure: float = 1.0,
    buy_threshold: float = 66.0,
    benchmark_code: str = "SH000300",
) -> RegimeStatus:
    return RegimeStatus(
        trade_date="2026-03-05",
        benchmark_code=benchmark_code,
        regime=regime,
        close=4000.0,
        ma20=3950.0,
        ma60=3850.0,
        ret_10d=0.02,
        ret_20d=0.04,
        max_total_exposure=max_total_exposure,
        buy_threshold=buy_threshold,
        summary=f"Regime {regime.value}",
    )


def _make_signal(
    code: str,
    name: str,
    action: SignalAction,
    score: float,
    price: float,
    *,
    asset_type: AssetType = AssetType.STOCK,
    atr_raw: float = 0.0,
    use_market_regime: bool = True,
    benchmark_code: str = "",
    can_buy_today: bool = True,
    can_sell_today: bool = True,
    hard_stop_price: float | None = None,
    trailing_stop_price: float | None = None,
    next_buy_trigger_price: float | None = None,
    next_sell_trigger_price: float | None = None,
    pretrade_blocked: bool = False,
    block_reasons: list[str] | None = None,
) -> SignalResult:
    return SignalResult(
        code=code,
        name=name,
        asset_type=asset_type,
        trade_date="2026-03-05",
        mode="review",
        price=price,
        prev_close=price,
        change_pct=0.0,
        action=action,
        score=score,
        breakdown=FactorBreakdown(
            trend_quality_score=score,
            tail_stability_score=score,
            volume_price_score=score,
            pullback_score=score,
            total_score=score,
            reasons=[f"综合评分{score:.1f}"],
        ),
        risk=RiskEvaluation(
            can_buy_today=can_buy_today,
            can_sell_today=can_sell_today,
            hard_stop_price=hard_stop_price,
            trailing_stop_price=trailing_stop_price,
            pretrade_blocked=pretrade_blocked,
            block_reasons=block_reasons or [],
            warnings=[],
        ),
        atr_raw=atr_raw if atr_raw > 0 else round(price * 0.03, 4),
        use_market_regime=use_market_regime,
        benchmark_code=benchmark_code,
        next_buy_trigger_price=next_buy_trigger_price,
        next_sell_trigger_price=next_sell_trigger_price,
    )


def _make_summary(
    cash: float,
    positions: list[Position] | None = None,
    initial_capital: float = 200000.0,
) -> AccountSummary:
    pos_list = positions or []
    mv = round(sum(p.market_value for p in pos_list), 2)
    eq = round(cash + mv, 2)
    pnl = round(eq - initial_capital, 2)
    return AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=initial_capital,
        cash=cash,
        market_value=mv,
        total_equity=eq,
        total_pnl=pnl,
        total_pnl_pct=(pnl / initial_capital) if initial_capital > 0 else 0.0,
        position_ratio=(mv / eq) if eq > 0 else 0.0,
        total_shares=initial_capital,
        unit_nav=(eq / initial_capital) if initial_capital > 0 else 1.0,
        positions=pos_list,
    )


# ============================================================
# R1 & R2: Dependencies, Models, Config & Style Mapping
# ============================================================


def test_r1_zero_new_external_dependencies() -> None:
    root = Path(__file__).resolve().parents[1]
    pyproject_txt = (root / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "scipy" not in pyproject_txt

    for py_file in (root / "src" / "astock_quant").rglob("*.py"):
        content = py_file.read_text(encoding="utf-8")
        assert "import scipy" not in content
        assert "from scipy" not in content
        if py_file.name != "ml_alpha.py":
            assert "sklearn" not in content


def test_r2_models_config_and_style_mapping() -> None:
    pos = Position(
        account="paper",
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        total_shares=100,
        available_shares=100,
        avg_cost=100.0,
        entry_date="2026-03-01",
    )
    assert pos.trailing_activated is False

    ev = RiskEvaluation()
    assert ev.time_stop_triggered is False
    assert ev.trailing_activated is False
    assert ev.pending_ex_adjusted is False
    assert ev.pretrade_blocked is False

    summary = AccountSummary(
        account="paper",
        label="模拟盘",
        initial_capital=100000.0,
        cash=100000.0,
        market_value=0.0,
        total_equity=100000.0,
        total_pnl=0.0,
        total_pnl_pct=0.0,
        position_ratio=0.0,
    )
    assert summary.total_shares == 0.0
    assert summary.unit_nav == 1.0
    assert summary.net_cash_flow == 0.0

    guard = DrawdownGuardState()
    assert guard.peak_unit_nav == 1.0
    assert guard.current_unit_nav == 1.0
    assert guard.probation_anchor_drawdown is None

    # Smoke construct newly introduced models
    _ = CashFlowRecord(account="paper", flow_date="2026-03-05", amount=10000.0)
    _ = StopLossCooldown(account="paper", code="SH600519", trigger_date="2026-03-05", cooldown_until="2026-03-12")
    _ = PortfolioRiskSnapshot(as_of_date="2026-03-05")
    _ = ConditionalOrderSpec(
        code="SH600519",
        name="贵州茅台",
        asset_type=AssetType.STOCK,
        order_kind="HARD_STOP",
        side=OrderSide.SELL,
        trigger_price=1400.0,
        limit_price=1386.0,
        shares=100,
    )
    _ = RiskEventRecord(trade_date="2026-03-05", code="SH600519", rule_name="HARD_STOP", action_taken="FORCE_SELL")
    _ = RiskRuleAttribution(rule_name="HARD_STOP")
    _ = RiskAttributionSummary()

    cfg = load_config()
    st = cfg.strategy
    assert st.etf_rebalance_deadband is None
    assert st.rebalance_deadband == pytest.approx(0.06)
    assert st.trim_deadband == pytest.approx(0.03)
    assert st.enable_single_weight_trim is True
    assert st.enable_style_bucket_caps is True
    assert st.max_correlated_cluster_mult == pytest.approx(1.25)
    assert st.max_industry_weight == pytest.approx(0.30)
    assert st.max_positions == 8
    assert st.max_positions_per_industry == 2
    assert st.enable_rank_hysteresis is True
    assert st.enter_rank_top_k == 12
    assert st.exit_rank_top_k == 85
    assert st.max_daily_turnover == pytest.approx(0.60)
    assert st.enable_pretrade_gate is True
    assert st.block_st_buy is True
    assert st.min_listing_days == 60
    assert st.min_avg_daily_amount == pytest.approx(30_000_000.0)
    assert st.max_order_adv_ratio == pytest.approx(0.02)
    assert st.enable_price_anomaly_guard is True
    assert st.stop_loss_cooldown_days == 5
    assert st.enable_time_stop is False
    assert st.time_stop_days == 25
    assert st.time_stop_min_pnl == pytest.approx(0.02)
    assert st.time_stop_max_score == pytest.approx(60.0)
    assert st.drawdown_second_halt_extra_pct == pytest.approx(0.05)
    assert st.enable_vol_targeting is True
    assert st.vol_lookback_days == 60

    assert cfg.profiles["aggressive"].max_single_weight == pytest.approx(0.25)
    assert cfg.profiles["balanced"].max_single_weight == pytest.approx(0.20)
    assert cfg.profiles["defensive"].max_single_weight == pytest.approx(0.15)
    assert cfg.profiles["aggressive"].target_annual_vol == pytest.approx(0.24)
    assert cfg.profiles["balanced"].target_annual_vol == pytest.approx(0.16)
    assert cfg.profiles["defensive"].target_annual_vol == pytest.approx(0.11)

    # Style mapping for BJ & small-cap ETFs + shared compute_style_weights
    sb = cfg.market.style_benchmarks
    assert default_style_benchmark("BJ430047", AssetType.STOCK, "诺思兰德", sb) == "SH000852"
    assert default_style_benchmark("SH512100", AssetType.ETF, "中证1000ETF", sb) == "SH000852"
    assert default_style_benchmark("SZ159845", AssetType.ETF, "中证1000", sb) == "SH000852"
    assert default_style_benchmark("SH560000", AssetType.ETF, "某小盘指基", sb) == "SH000852"
    assert default_style_benchmark("SH688981", AssetType.STOCK, "中芯国际", sb) == "SZ399006"
    assert default_style_benchmark("SH600519", AssetType.STOCK, "贵州茅台", sb) == "SH000300"

    items = [
        WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, use_market_regime=True),
        WatchlistItem(code="BJ430047", name="诺思兰德", asset_type=AssetType.STOCK, use_market_regime=True),
        WatchlistItem(code="SH518880", name="黄金ETF", asset_type=AssetType.ETF, use_market_regime=False),
        WatchlistItem(code="SH000300", name="沪深300", asset_type=AssetType.INDEX, use_market_regime=True),
        WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, use_market_regime=True, benchmark_code="SH000688"),
    ]
    weights = compute_style_weights(items, sb)
    assert weights == {"SH000300": 1.0, "SH000852": 1.0, "SH000688": 1.0}


# ============================================================
# R3: SQLite v2 -> v3 Migration & Share-based Ledger
# ============================================================


def test_r3_sqlite_v2_to_v3_lossless_migration_and_backfill(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v2.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE accounts (
            account TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            initial_capital REAL NOT NULL,
            cash REAL NOT NULL,
            fees_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE positions (
            account TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            total_shares INTEGER NOT NULL,
            available_shares INTEGER NOT NULL,
            avg_cost REAL NOT NULL,
            entry_date TEXT NOT NULL,
            entry_atr REAL NOT NULL DEFAULT 0.0,
            peak_price REAL NOT NULL DEFAULT 0.0,
            last_trade_date TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (account, code)
        );
        CREATE TABLE trades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            code TEXT NOT NULL,
            name TEXT NOT NULL,
            asset_type TEXT NOT NULL,
            side TEXT NOT NULL,
            shares INTEGER NOT NULL,
            price REAL NOT NULL,
            gross_amount REAL NOT NULL,
            commission REAL NOT NULL,
            stamp_duty REAL NOT NULL,
            transfer_fee REAL NOT NULL,
            total_fee REAL NOT NULL,
            net_cash_flow REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        );
        CREATE TABLE nav_history (
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            cash REAL NOT NULL,
            market_value REAL NOT NULL,
            total_equity REAL NOT NULL,
            daily_return REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (account, trade_date)
        );
        CREATE TABLE signal_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            mode TEXT NOT NULL,
            profile_name TEXT NOT NULL DEFAULT 'balanced',
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (account, trade_date, mode, profile_name)
        );
        CREATE TABLE app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        INSERT INTO accounts VALUES ('paper', '模拟盘', 200000.0, 100000.0, '{}', '2026-01-01T00:00:00', '2026-01-01T00:00:00');
        INSERT INTO positions VALUES ('paper', 'SH600519', '贵州茅台', 'STOCK', 100, 100, 1000.0, '2026-01-02', 20.0, 1200.0, '2026-01-02');
        INSERT INTO nav_history VALUES ('paper', '2026-01-05', 100000.0, 120000.0, 220000.0, 0.0);
        PRAGMA user_version = 2;
        """
    )
    conn.commit()
    conn.close()

    db = QuantDB(db_path)
    assert db.get_schema_version() == LATEST_SCHEMA_VERSION >= 4

    acct = db.get_account("paper")
    assert acct is not None
    assert acct["total_shares"] == pytest.approx(200000.0)

    pos = db.get_position("paper", "SH600519")
    assert pos is not None
    assert pos.trailing_activated is False

    nav_df = db.list_nav("paper")
    assert len(nav_df) == 1
    assert float(nav_df.iloc[0]["shares"]) == pytest.approx(200000.0)
    assert float(nav_df.iloc[0]["unit_nav"]) == pytest.approx(1.1)
    assert db.get_nav_peak_unit_nav("paper") == pytest.approx(1.1)

    # Legacy 6-arg upsert_nav fallback still populates shares/unit_nav
    db.upsert_nav("paper", "2026-01-06", 100000.0, 140000.0, 240000.0, 0.0909)
    nav_df2 = db.list_nav("paper")
    assert float(nav_df2.iloc[-1]["shares"]) == pytest.approx(200000.0)
    assert float(nav_df2.iloc[-1]["unit_nav"]) == pytest.approx(1.2)

    # Idempotent re-migration
    with db._conn() as raw_c:
        ver = apply_migrations(raw_c)
        assert ver == LATEST_SCHEMA_VERSION >= 4


def test_r3_cash_flow_unit_nav_invariance_twr_and_trailing_ratchet(tmp_path: Path) -> None:
    cfg = load_config()
    db = QuantDB(tmp_path / "ledger_v3.db")
    ledger = LedgerManager(db, cfg)
    ledger.init_default_accounts()

    # Create an all-cash account with positive shares and unit_nav = 1.50 (!= 1.0)
    db.update_account_cash_and_shares("paper", cash=300000.0, total_shares=200000.0)
    before = ledger.get_account_summary("paper")
    assert before.unit_nav == pytest.approx(1.5)
    assert before.total_shares == pytest.approx(200000.0)

    # Deposit +30,000 -> must issue 20,000 shares @ 1.50, keeping unit_nav strictly 1.50
    rec_in = ledger.record_cash_flow("paper", "2026-03-05", 30000.0, note="入金")
    assert rec_in.unit_nav == pytest.approx(1.5)
    assert rec_in.shares_delta == pytest.approx(20000.0)
    after_in = ledger.get_account_summary("paper")
    assert after_in.unit_nav == pytest.approx(1.5, abs=1e-6)
    assert after_in.total_shares == pytest.approx(220000.0, abs=1e-6)
    assert after_in.net_cash_flow == pytest.approx(30000.0)
    assert after_in.total_pnl == pytest.approx(100000.0)
    assert after_in.total_pnl_pct == pytest.approx(0.5, abs=1e-6)

    # Withdraw -15,000 -> must redeem 10,000 shares @ 1.50, keeping unit_nav strictly 1.50
    rec_out = ledger.record_cash_flow("paper", "2026-03-06", -15000.0, note="出金")
    assert rec_out.unit_nav == pytest.approx(1.5)
    assert rec_out.shares_delta == pytest.approx(-10000.0)
    after_out = ledger.get_account_summary("paper")
    assert after_out.unit_nav == pytest.approx(1.5, abs=1e-6)
    assert after_out.total_shares == pytest.approx(210000.0, abs=1e-6)
    assert after_out.net_cash_flow == pytest.approx(15000.0)

    # Over-withdrawal rejected
    with pytest.raises(ValueError, match="可用现金不足"):
        ledger.record_cash_flow("paper", "2026-03-06", -500000.0)

    # TWR daily_return stays 0.0 across pure cash flow day
    ledger.record_nav_snapshot("paper", "2026-03-05", {})
    ledger.record_nav_snapshot("paper", "2026-03-06", {})
    nav_df = db.list_nav("paper")
    assert float(nav_df.iloc[-1]["daily_return"]) == pytest.approx(0.0, abs=1e-6)

    # Full redemption clamps total_shares to 0.0
    ledger.record_cash_flow("paper", "2026-03-07", -after_out.cash)
    zeroed = ledger.get_account_summary("paper")
    assert zeroed.total_shares == 0.0
    assert zeroed.cash == 0.0

    # trailing_activated ratchet & BUY add inheritance
    ledger.reset_account("paper", initial_capital=200000.0)
    ledger.record_trade("paper", "2026-03-02", "SH600519", "贵州茅台", AssetType.STOCK, OrderSide.BUY, 100, 100.0)
    # Price spikes to 112 (+12% >= 10%), then update_position_peaks called later at 108 (below peak)
    pos = db.get_position("paper", "SH600519")
    assert pos is not None
    pos.peak_price = 112.0  # simulate migrated v2 position with high peak but trailing_activated=False
    db.upsert_position(pos)
    ledger.update_position_peaks("paper", {"SH600519": 108.0}, trailing_activate_pct=0.10)
    ratcheted = db.get_position("paper", "SH600519")
    assert ratcheted is not None and ratcheted.trailing_activated is True

    # Adding to position inherits trailing_activated=True
    ledger.record_trade("paper", "2026-03-03", "SH600519", "贵州茅台", AssetType.STOCK, OrderSide.BUY, 100, 108.0)
    added = db.get_position("paper", "SH600519")
    assert added is not None and added.trailing_activated is True

    # reset_account cleans up cash_flows, stop_loss_cooldowns & dd_guard_probation_anchor
    ledger.record_cash_flow("paper", "2026-03-04", 5000.0)
    db.upsert_stop_loss_cooldown(
        StopLossCooldown(account="paper", code="SH600519", trigger_date="2026-03-04", cooldown_until="2026-03-11")
    )
    db.set_meta("dd_guard_probation_anchor:paper", "0.16")
    ledger.reset_account("paper", initial_capital=150000.0)
    assert db.list_cash_flows("paper") == []
    assert db.list_stop_loss_cooldowns("paper") == []
    assert db.get_meta("dd_guard_probation_anchor:paper") is None
    acct_after_reset = db.get_account("paper")
    assert acct_after_reset is not None and acct_after_reset["total_shares"] == pytest.approx(150000.0)


# ============================================================
# R4: Risk Model, PreTrade Gate & Single-Symbol Risk
# ============================================================


def test_r4_ledoit_wolf_vol_targeting_and_risk_snapshot() -> None:
    rng = np.random.default_rng(42)
    # T < p case: T=6 observations, p=12 assets
    ret_mat = rng.normal(0.001, 0.02, size=(6, 12))
    codes = [f"SH6000{i:02d}" for i in range(12)]
    cov_df, delta = compute_shrunk_cov_from_returns(ret_mat, codes, min_obs=5)
    assert cov_df.shape == (12, 12)
    assert 0.0 < delta <= 1.0
    arr = cov_df.to_numpy()
    assert np.allclose(arr, arr.T, atol=1e-12)
    eigvals = np.linalg.eigvalsh(arr)
    assert np.all(eigvals >= -1e-12)
    assert np.all(np.diag(arr) >= 1e-10)

    # p = 1 case
    cov_1, delta_1 = compute_shrunk_cov_from_returns(ret_mat[:, :1], ["SH600000"], min_obs=5)
    assert cov_1.shape == (1, 1)
    assert delta_1 == 0.0

    # Causal slicing: future anomaly after as_of_date must not affect shrunk covariance
    dates = _biz_dates(date(2025, 1, 2), 40)
    closes_a = [100.0 * (1.002 + 0.005 * np.sin(i)) for i in range(40)]
    closes_b = [50.0 * (1.001 + 0.006 * np.cos(i)) for i in range(40)]
    df_a = _make_bars("SH600519", dates, closes_a)
    df_b = _make_bars("SZ000858", dates, closes_b)
    as_of = dates[29]
    cov_causal, d_causal = compute_shrunk_covariance_matrix({"SH600519": df_a, "SZ000858": df_b}, as_of_date=as_of, lookback=30)

    df_a_future = df_a.copy()
    df_b_future = df_b.copy()
    df_a_future.loc[df_a_future["trade_date"] > as_of, "adj_close"] *= 3.5
    df_b_future.loc[df_b_future["trade_date"] > as_of, "adj_close"] *= 0.2
    cov_poisoned, d_poisoned = compute_shrunk_covariance_matrix(
        {"SH600519": df_a_future, "SZ000858": df_b_future}, as_of_date=as_of, lookback=30
    )
    assert d_causal == pytest.approx(d_poisoned)
    assert np.allclose(cov_causal.to_numpy(), cov_poisoned.to_numpy())

    # Vol targeting scaling
    high_cov = pd.DataFrame([[0.0009, 0.0004], [0.0004, 0.0009]], index=["A", "B"], columns=["A", "B"])
    scale_lo, ann_vol = compute_vol_target_scale({"A": 0.5, "B": 0.5}, high_cov, target_annual_vol=0.16)
    assert ann_vol > 0.16
    assert scale_lo == pytest.approx(0.16 / ann_vol, rel=1e-6)
    scale_hi, _ = compute_vol_target_scale({"A": 0.5, "B": 0.5}, high_cov, target_annual_vol=0.90)
    assert scale_hi == 1.0

    # Correlated cluster weight
    corr_df = pd.DataFrame(
        [[1.0, 0.85, 0.20], [0.85, 1.0, 0.10], [0.20, 0.10, 1.0]],
        index=["A", "B", "C"],
        columns=["A", "B", "C"],
    )
    cw = compute_correlated_cluster_weight("A", {"A": 0.20, "B": 0.30, "C": 0.25}, corr_df, threshold=0.75)
    assert cw == pytest.approx(0.50)

    # PortfolioRiskSnapshot: HHI, Effective N, Top1/Top3, style/industry, VaR/CVaR, -5% stress
    bench_closes = [3500.0 * (1.001 + 0.004 * np.sin(i)) for i in range(40)]
    bench_df = _make_bars("SH000300", dates, bench_closes)
    positions = [
        Position(account="paper", code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, total_shares=100, available_shares=100, avg_cost=100.0, last_price=100.0, market_value=50000.0, entry_date=dates[0]),
        Position(account="paper", code="SZ000858", name="五粮液", asset_type=AssetType.STOCK, total_shares=100, available_shares=100, avg_cost=50.0, last_price=50.0, market_value=50000.0, entry_date=dates[0]),
    ]
    snap = build_portfolio_risk_snapshot(
        positions=positions,
        total_equity=200000.0,
        as_of_date=as_of,
        target_annual_vol=0.16,
        cov_matrix=cov_causal,
        bars_by_code={"SH600519": df_a, "SZ000858": df_b},
        benchmark_df=bench_df,
        industries={"SH600519": "消费", "SZ000858": ""},
    )
    assert snap.position_count == 2
    assert snap.hhi == pytest.approx(0.5)
    assert snap.effective_n == pytest.approx(2.0)
    assert snap.top1_weight == pytest.approx(0.25)
    assert snap.top3_weight == pytest.approx(0.50)
    assert snap.industry_exposure == {"消费": pytest.approx(0.25)}
    assert snap.var_95_1d_pct > 0.0
    assert snap.cvar_95_1d_pct > snap.var_95_1d_pct
    assert snap.stress_bench_drop_5pct_pnl_pct < 0.0
    assert snap.stress_bench_drop_5pct_amount < 0.0


def test_r4_drawdown_guard_second_halt_and_6_arg_compat() -> None:
    cfg = load_config()
    cfg.strategy.drawdown_warn_pct = 0.10
    cfg.strategy.drawdown_halt_pct = 0.16
    cfg.strategy.drawdown_recover_pct = 0.06
    cfg.strategy.drawdown_halt_cooldown_days = 15
    cfg.strategy.drawdown_second_halt_extra_pct = 0.05

    # 6-positional-arg compatibility
    st_normal = evaluate_drawdown_guard(195000.0, 200000.0, "aggressive", "NORMAL", cfg, 0)
    assert st_normal.active_level == "NORMAL"

    # Cooldown completes at halted_days=15 -> DOWNGRADED defensive probation with anchor
    st_prob = evaluate_drawdown_guard(0.84, 1.0, "aggressive", "HALTED", cfg, 15)
    assert st_prob.active_level == "DOWNGRADED"
    assert st_prob.effective_profile == "defensive"
    assert st_prob.halt_new_buys is False
    assert st_prob.probation_anchor_drawdown == pytest.approx(0.16)

    # Stay in probation while dd=0.18 < 0.16 + 0.05 = 0.21
    st_stay = evaluate_drawdown_guard(
        0.82, 1.0, "aggressive", "DOWNGRADED", cfg, halted_days=0, probation_anchor_drawdown=st_prob.probation_anchor_drawdown
    )
    assert st_stay.active_level == "DOWNGRADED"
    assert st_stay.effective_profile == "defensive"
    assert st_stay.probation_anchor_drawdown == pytest.approx(0.16)

    # Second deep drop dd=0.22 >= 0.16 + 0.05 -> re-trigger HALTED with full cooldown reset
    st_rehalt = evaluate_drawdown_guard(
        0.78, 1.0, "aggressive", "DOWNGRADED", cfg, halted_days=99, probation_anchor_drawdown=st_prob.probation_anchor_drawdown
    )
    assert st_rehalt.active_level == "HALTED"
    assert st_rehalt.effective_profile == "defensive"
    assert st_rehalt.halt_new_buys is True
    assert st_rehalt.cooldown_remaining == 15
    assert st_rehalt.probation_anchor_drawdown is None


def test_r4_pretrade_gate_causal_and_all_five_rules() -> None:
    cfg = load_config()
    dates = _biz_dates(date(2025, 1, 2), 80)
    closes = [20.0 * (1.002 ** i) for i in range(80)]
    bars = _make_bars("SZ002594", dates, closes, amount_each=80_000_000.0)
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10)
    meta_ok = InstrumentMeta(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, list_date="2011-06-30")
    as_of = dates[65]

    # Causal check: poisoning future bars after as_of must NOT trigger anomaly or ADV block
    bars_poison = bars.copy()
    bars_poison.loc[bars_poison["trade_date"] > as_of, "raw_close"] = 1.0
    bars_poison.loc[bars_poison["trade_date"] > as_of, "amount"] = 100.0
    res_ok = evaluate_pretrade_gate(item, bars_poison, as_of, cfg, instrument=meta_ok)
    assert res_ok.can_buy is True
    assert res_ok.adv20 == pytest.approx(80_000_000.0)
    assert res_ok.max_order_notional == pytest.approx(1_600_000.0)

    # 1. ST / Delist block
    st_meta = meta_ok.model_copy(update={"is_st": True})
    res_st = evaluate_pretrade_gate(item, bars, as_of, cfg, instrument=st_meta)
    assert res_st.can_buy is False and "ST_BLOCK" in res_st.triggered_rules

    delist_meta = meta_ok.model_copy(update={"delist_date": as_of})
    res_delist = evaluate_pretrade_gate(item, bars, as_of, cfg, instrument=delist_meta)
    assert res_delist.can_buy is False and "ST_BLOCK" in res_delist.triggered_rules

    # 2. New listing block (< 60 days)
    new_meta = meta_ok.model_copy(update={"list_date": dates[55]})
    res_new = evaluate_pretrade_gate(item, bars, as_of, cfg, instrument=new_meta)
    assert res_new.can_buy is False and "NEW_LISTING_BLOCK" in res_new.triggered_rules

    # 3. Price anomaly kill switch (ex_action=None blocks; ex_action present passes)
    bars_gap = bars.copy()
    idx_as_of = bars_gap.index[bars_gap["trade_date"] == as_of][0]
    bars_gap.loc[idx_as_of, "raw_close"] = bars_gap.loc[idx_as_of - 1, "raw_close"] * 0.50
    res_gap_block = evaluate_pretrade_gate(item, bars_gap, as_of, cfg, instrument=meta_ok, ex_action=None)
    assert res_gap_block.can_buy is False and "PRICE_ANOMALY_KILL_SWITCH" in res_gap_block.triggered_rules

    ca = CorporateAction(code="SZ002594", ex_date=as_of, bonus_shares_ratio=1.0)
    res_gap_pass = evaluate_pretrade_gate(item, bars_gap, as_of, cfg, instrument=meta_ok, ex_action=ca)
    assert res_gap_pass.can_buy is True

    # 4. MIN_ADV_BLOCK
    bars_illiquid = _make_bars("SZ002594", dates, closes, amount_each=5_000_000.0)
    res_adv = evaluate_pretrade_gate(item, bars_illiquid, as_of, cfg, instrument=meta_ok)
    assert res_adv.can_buy is False and "MIN_ADV_BLOCK" in res_adv.triggered_rules

    # 5. COOLDOWN_BLOCK
    cd = StopLossCooldown(account="paper", code="SZ002594", trigger_date=dates[60], cooldown_until=as_of)
    res_cd = evaluate_pretrade_gate(item, bars, as_of, cfg, instrument=meta_ok, active_cooldown=cd)
    assert res_cd.can_buy is False and "COOLDOWN_BLOCK" in res_cd.triggered_rules


def test_r4_risk_pending_ex_trailing_and_time_stop() -> None:
    cfg = load_config()
    profile = cfg.profiles["balanced"]
    item = WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10)

    # Pending ex-action equivalent cost & peak protection + next-day trigger propagation
    dates = _biz_dates(date(2025, 1, 2), 90)
    closes = [40.0 * (1.003 ** i) for i in range(90)]
    df = _make_bars("SZ002594", dates, closes, amount_each=80_000_000.0)
    ex_dt = dates[-1]
    # Simulate raw price halved on ex_dt due to 10-for-10 split, while adj_close remains smooth
    df.loc[df.index[-1], "raw_close"] = round(closes[-2] / 2.0, 4)
    df.loc[df.index[-1], "raw_open"] = round(closes[-2] / 2.0, 4)
    df.loc[df.index[-1], "raw_high"] = round(closes[-2] / 2.0 * 1.01, 4)
    df.loc[df.index[-1], "raw_low"] = round(closes[-2] / 2.0 * 0.99, 4)

    bench_df = _make_bars("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(90)])
    pos = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=closes[-2],
        entry_date=dates[70],
        entry_atr=1.5,
        peak_price=closes[-2] * 1.02,
    )
    pending_ca = [CorporateAction(code="SZ002594", ex_date=ex_dt, bonus_shares_ratio=1.0, source="manual")]

    sig = score_symbol(
        item=item,
        bars_df=df,
        benchmark_df=bench_df,
        regime=_make_regime(),
        position=pos,
        config=cfg,
        profile=profile,
        mode="review",
        compute_triggers=True,
        ex_action=pending_ca[0],
        pending_ex_actions=pending_ca,
    )
    assert sig.risk.pending_ex_adjusted is True
    assert sig.risk.hard_stop_triggered is False
    assert sig.action != SignalAction.SELL
    # Next-day sell trigger must be in post-split raw price scale (~half of pre-split cost)
    assert sig.next_sell_trigger_price is not None
    assert sig.next_sell_trigger_price < pos.avg_cost * 0.65

    # Persistent trailing_activated=True activates trailing stop even without re-crossing threshold
    prev_row = pd.Series({"raw_open": 100.0, "raw_high": 101.0, "raw_low": 99.0, "raw_close": 100.0, "volume": 100_000.0})
    row_pullback = pd.Series({"trade_date": dates[-1], "raw_open": 102.0, "raw_high": 102.5, "raw_low": 97.0, "raw_close": 97.5, "volume": 120_000.0})
    pos_persisted = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=100.0,
        entry_date=dates[70],
        entry_atr=2.0,
        peak_price=105.0,  # +5% < 10%, yet trailing_activated=True was persisted from prior add
        trailing_activated=True,
    )
    ev_tr = evaluate_risk(item, row_pullback, prev_row, pos_persisted, profile, atr_raw=2.0)
    assert ev_tr.trailing_activated is True
    assert ev_tr.trailing_stop_price is not None
    assert ev_tr.trailing_stop_triggered is True

    # Time stop when enabled
    row_flat = pd.Series({"trade_date": dates[-1], "raw_open": 100.5, "raw_high": 101.0, "raw_low": 100.0, "raw_close": 100.5, "volume": 100_000.0})
    pos_stale = Position(
        account="paper",
        code="SZ002594",
        name="比亚迪",
        asset_type=AssetType.STOCK,
        total_shares=1000,
        available_shares=1000,
        avg_cost=100.0,
        entry_date=dates[50],
        entry_atr=2.0,
        peak_price=101.0,
    )
    ev_ts = evaluate_risk(
        item,
        row_flat,
        prev_row,
        pos_stale,
        profile,
        atr_raw=2.0,
        enable_time_stop=True,
        time_stop_days=25,
        time_stop_min_pnl=0.02,
        time_stop_max_score=60.0,
        current_score=55.0,
        holding_trading_days=26,
    )
    assert ev_ts.time_stop_triggered is True


# ============================================================
# R5: Allocator 6-Step Loop & Conditional Orders
# ============================================================


def test_r5_allocator_crash_enum_trim_vol_etf_deadband_and_no_double_discount() -> None:
    cfg = load_config()
    fee_cfg = FeeConfig()

    # 1. CRASH: 0.25 enum deleveraging & buy block + exempt gold ETF
    crash_regime = _make_regime(regime=MarketRegime.CRASH, max_total_exposure=0.25, buy_threshold=999.0)
    pos_a = Position(account="paper", code="SH600000", name="浦发银行", asset_type=AssetType.STOCK, total_shares=4000, available_shares=4000, avg_cost=10.0, last_price=10.0, market_value=40000.0, entry_date="2026-02-01")
    pos_b = Position(account="paper", code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, total_shares=4000, available_shares=4000, avg_cost=10.0, last_price=10.0, market_value=40000.0, entry_date="2026-02-01")
    summary_crash = _make_summary(cash=120000.0, positions=[pos_a, pos_b])  # 40% held > 25% CRASH cap
    sigs_crash = [
        _make_signal("SH600000", "浦发银行", SignalAction.HOLD, score=50.0, price=10.0),
        _make_signal("SZ002594", "比亚迪", SignalAction.BUY, score=85.0, price=10.0),  # CRASH must block BUY
        _make_signal("SH518880", "黄金ETF", SignalAction.BUY, score=85.0, price=6.0, asset_type=AssetType.ETF, use_market_regime=False),
    ]
    events_crash: list[RiskEventRecord] = []
    # 9-positional-arg compatibility
    plans_crash = allocate_orders(sigs_crash, summary_crash, crash_regime, cfg, fee_cfg, None, None, None, None, risk_events=events_crash)
    by_code = {p.code: p for p in plans_crash}
    assert by_code["SH600000"].action == SignalAction.SELL
    assert by_code["SZ002594"].action != SignalAction.BUY
    assert by_code["SH518880"].action == SignalAction.BUY
    assert any(e.rule_name == "REGIME_DELEVERAGE" for e in events_crash)

    # 2. Step 1.6 single-weight trim (60% > 25% + 3% -> trim back to 25%)
    pos_over = Position(account="paper", code="SH600036", name="招商银行", asset_type=AssetType.STOCK, total_shares=3000, available_shares=3000, avg_cost=40.0, last_price=40.0, market_value=120000.0, entry_date="2026-02-01")
    summary_trim = _make_summary(cash=80000.0, positions=[pos_over])
    sigs_trim = [_make_signal("SH600036", "招商银行", SignalAction.HOLD, score=70.0, price=40.0)]
    events_trim: list[RiskEventRecord] = []
    plans_trim = allocate_orders(sigs_trim, summary_trim, _make_regime(), cfg, fee_cfg, risk_events=events_trim)
    assert plans_trim[0].action == SignalAction.SELL
    assert plans_trim[0].target_weight <= 0.25 + 1e-6
    assert any(e.rule_name == "SINGLE_WEIGHT_TRIM" for e in events_trim)

    # 3. Step 1.7 vol targeting + single correlation discount (no disc^2)
    cov_df = pd.DataFrame([[0.0016, 0.0], [0.0, 0.0016]], index=["SH600036", "SZ002594"], columns=["SH600036", "SZ002594"])
    # daily var = 0.0016 -> annual single std = sqrt(0.0016*252) = 0.635; 2 equal weights -> ann_vol = 0.449 > 0.24
    summary_vol = _make_summary(cash=200000.0, positions=[])
    sigs_vol = [
        _make_signal("SH600036", "招商银行", SignalAction.BUY, score=85.0, price=10.0),
        _make_signal("SZ002594", "比亚迪", SignalAction.BUY, score=85.0, price=10.0),
    ]
    events_vol: list[RiskEventRecord] = []
    plans_vol = allocate_orders(sigs_vol, summary_vol, _make_regime(), cfg, fee_cfg, cov_matrix=cov_df, risk_events=events_vol)
    total_buy_weight = sum(p.target_weight for p in plans_vol if p.action == SignalAction.BUY)
    assert total_buy_weight < 0.65
    assert any(e.rule_name == "VOL_TARGETING" for e in events_vol)

    # Single correlation discount: no double discount
    cfg_nodisc_vol = load_config()
    cfg_nodisc_vol.strategy.enable_vol_targeting = False
    cfg_nodisc_vol.strategy.max_daily_turnover = 1.0
    cfg_nodisc_vol.profiles["aggressive"].max_single_weight = 0.45
    pos_held = Position(account="paper", code="SH600036", name="招商银行", asset_type=AssetType.STOCK, total_shares=2000, available_shares=2000, avg_cost=10.0, last_price=10.0, market_value=20000.0, entry_date="2026-02-01")
    corr_df = pd.DataFrame([[1.0, 0.90], [0.90, 1.0]], index=["SH600036", "SZ002594"], columns=["SH600036", "SZ002594"])
    plans_corr = allocate_orders(
        [_make_signal("SH600036", "招商银行", SignalAction.HOLD, score=65.0, price=10.0), _make_signal("SZ002594", "比亚迪", SignalAction.BUY, score=90.0, price=10.0)],
        _make_summary(cash=180000.0, positions=[pos_held]),
        _make_regime(),
        cfg_nodisc_vol,
        fee_cfg,
        corr_matrix=corr_df,
    )
    # Single discount factor for corr=0.90 is 1 - (0.90-0.75)/0.25 = 0.40 on max_single_weight=0.45 -> 0.18 (NOT 0.45*0.40^2 = 0.072)
    buy_w = next(p.target_weight for p in plans_corr if p.code == "SZ002594")
    assert buy_w == pytest.approx(0.18, abs=0.01)

    # 4. ETF-aware deadband + 2nd-pass reflow
    cfg_etf = load_config()
    cfg_etf.strategy.etf_rebalance_deadband = 0.03
    cfg_etf.strategy.max_daily_turnover = 1.0
    cfg_etf.profiles["aggressive"].max_single_weight = 0.45
    # SH510300 held at 43% (diff to 45% is 2% < 3% ETF deadband) -> suppressed to HOLD, budget reflows to SZ159915
    pos_etf = Position(account="paper", code="SH510300", name="沪深300ETF", asset_type=AssetType.ETF, total_shares=21500, available_shares=21500, avg_cost=4.0, last_price=4.0, market_value=86000.0, entry_date="2026-02-01")
    plans_etf = allocate_orders(
        [
            _make_signal("SH510300", "沪深300ETF", SignalAction.BUY, score=88.0, price=4.0, asset_type=AssetType.ETF),
            _make_signal("SZ159915", "创业板ETF", SignalAction.BUY, score=84.0, price=2.0, asset_type=AssetType.ETF),
        ],
        _make_summary(cash=114000.0, positions=[pos_etf]),
        _make_regime(),
        cfg_etf,
        fee_cfg,
    )
    by_etf = {p.code: p for p in plans_etf}
    assert by_etf["SH510300"].action == SignalAction.HOLD
    assert by_etf["SZ159915"].action == SignalAction.BUY and by_etf["SZ159915"].target_weight > 0.40


def test_r5_dynamic_anchor_industry_adv_turnover_and_wait_reasons() -> None:
    cfg = load_config()
    fee_cfg = FeeConfig()

    # Dynamic anchor isolation: unaffordable high-priced stock (SH600519 @ 1500 -> 150k/lot > 90k single cap)
    # must NOT enter active_weights and must NOT block correlated SH000858 via CORR_CLUSTER_CAP
    corr_df = pd.DataFrame([[1.0, 0.92], [0.92, 1.0]], index=["SH600519", "SZ000858"], columns=["SH600519", "SZ000858"])
    plans_anchor = allocate_orders(
        [
            _make_signal("SH600519", "贵州茅台", SignalAction.BUY, score=95.0, price=1500.0),
            _make_signal("SZ000858", "五粮液", SignalAction.BUY, score=85.0, price=100.0),
        ],
        _make_summary(cash=200000.0, positions=[]),
        _make_regime(),
        cfg,
        fee_cfg,
        corr_matrix=corr_df,
    )
    by_anchor = {p.code: p for p in plans_anchor}
    assert by_anchor["SH600519"].action == SignalAction.WAIT
    assert any("1手金额超出单标的/组合仓位上限" in w for w in by_anchor["SH600519"].warnings)
    assert by_anchor["SZ000858"].action == SignalAction.BUY
    assert by_anchor["SZ000858"].executable is True

    # Industry cap applies ONLY to annotated symbols; unlabeled symbols remain independent
    cfg_ind = load_config()
    cfg_ind.strategy.max_daily_turnover = 1.0
    events_ind: list[RiskEventRecord] = []
    plans_ind = allocate_orders(
        [
            _make_signal("SH600519", "白酒A", SignalAction.BUY, score=90.0, price=20.0),
            _make_signal("SZ000858", "白酒B", SignalAction.BUY, score=85.0, price=20.0),
            _make_signal("SH600036", "未标注C", SignalAction.BUY, score=80.0, price=20.0),
        ],
        _make_summary(cash=200000.0, positions=[]),
        _make_regime(),
        cfg_ind,
        fee_cfg,
        industries={"SH600519": "食品饮料", "SZ000858": "食品饮料", "SH600036": ""},
        risk_events=events_ind,
    )
    by_ind = {p.code: p for p in plans_ind}
    assert by_ind["SH600519"].target_weight <= 0.25 + 1e-6
    assert by_ind["SH600519"].target_weight + by_ind["SZ000858"].target_weight <= 0.30 + 1e-6
    assert by_ind["SH600036"].action == SignalAction.BUY

    # ADV notional cap & daily turnover cap
    plans_adv = allocate_orders(
        [_make_signal("SH600036", "招商银行", SignalAction.BUY, score=90.0, price=50.0)],
        _make_summary(cash=200000.0, positions=[]),
        _make_regime(),
        cfg_ind,
        fee_cfg,
        max_order_notionals={"SH600036": 12000.0},  # max 200 shares @ 50 = 10,000
    )
    assert plans_adv[0].delta_shares == 200

    # Conditional orders + CSV / Markdown export
    pos_hold = Position(account="paper", code="SH600036", name="招商银行", asset_type=AssetType.STOCK, total_shares=1000, available_shares=1000, avg_cost=40.0, last_price=45.0, market_value=45000.0, entry_date="2026-02-01")
    cond_sigs = [
        _make_signal("SH600036", "招商银行", SignalAction.HOLD, score=70.0, price=45.0, hard_stop_price=36.8, trailing_stop_price=42.3),
        _make_signal("SZ002594", "比亚迪", SignalAction.WAIT, score=72.0, price=100.0, next_buy_trigger_price=103.5),
    ]
    cond_summary = _make_summary(cash=155000.0, positions=[pos_hold])
    cond_orders = build_conditional_orders(cond_sigs, cond_summary, [], "2026-03-05", cfg)
    kinds = {c.order_kind for c in cond_orders}
    assert kinds == {"HARD_STOP", "TRAILING_STOP", "WATCH_BUY"}

    csv_str = export_conditional_orders_csv(cond_orders)
    rows = list(csv.DictReader(io.StringIO(csv_str)))
    assert len(rows) == 3
    md_str = export_conditional_orders_markdown(cond_orders, as_of_date="2026-03-05")
    assert "HARD_STOP" in md_str and "TRAILING_STOP" in md_str and "WATCH_BUY" in md_str


# ============================================================
# R6: QuantService & BacktestEngine + Risk Attribution
# ============================================================


def test_r6_service_preclose_vs_review_cashflow_industry_and_cooldown(tmp_path: Path) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "svc.db")
    cfg.database.auto_backup_enabled = False
    cfg.strategy.enable_pretrade_gate = False  # isolate service state checks on short synthetic history
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2025, 1, 2), 90)
    bench_df = _make_bars("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(90)])
    sym_df = _make_bars("SH600519", dates, [100.0 * (1.002 ** i) for i in range(90)])
    _upsert_bars_df(svc.db, bench_df)
    _upsert_bars_df(svc.db, sym_df)
    svc.db.upsert_trading_calendar(dates)
    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10))

    # Open position & market appreciation so unit_nav != 1.0
    svc.record_trade("paper", dates[80], "SH600519", OrderSide.BUY, 500, 100.0)
    latest_px = float(sym_df.iloc[-1]["raw_close"])
    summary_before = svc.get_account_summary("paper")
    assert summary_before.unit_nav > 1.0

    # service.record_cash_flow must mark open positions to market price, keeping unit_nav invariant
    cf = svc.record_cash_flow("paper", dates[-1], 20000.0, note="实盘追加")
    assert cf.unit_nav == pytest.approx(summary_before.unit_nav, abs=1e-5)
    summary_after = svc.get_account_summary("paper")
    assert summary_after.unit_nav == pytest.approx(summary_before.unit_nav, abs=1e-5)
    assert latest_px > 100.0

    # preclose mode must NOT mutate dd_guard_* metadata
    svc.market_data.fetch_realtime_quotes = lambda *_a, **_kw: {}  # offline deterministic
    svc.db.set_meta("dd_guard_level:paper", "NORMAL")
    svc.db.set_meta("dd_guard_halted_days:paper", "0")
    svc.db.upsert_nav("paper", dates[-2], 150000.0, 60000.0, 210000.0, 0.0, shares=200000.0, unit_nav=1.50)
    # Current unit_nav ~1.04 vs peak 1.50 (~30% dd >= 15% halt)
    rep_pre = svc.generate_decision("paper", mode="preclose", save_report=True, update_nav=False)
    assert rep_pre.drawdown_guard.active_level == "HALTED"
    assert svc.db.get_meta("dd_guard_level:paper") == "NORMAL"

    # review + save_report=True DOES persist dd_guard_* metadata
    rep_rev = svc.generate_decision("paper", mode="review", save_report=True, update_nav=False)
    assert rep_rev.drawdown_guard.active_level == "HALTED"
    assert svc.db.get_meta("dd_guard_level:paper") == "HALTED"
    assert svc.db.get_meta("dd_guard_halted_days:paper") == "1"

    # update_watchlist_industry invalidates fingerprint & cached decision
    fp_before = svc.compute_decision_fingerprint("paper", "balanced")
    svc.update_watchlist_industry("SH600519", "食品饮料")
    fp_after = svc.compute_decision_fingerprint("paper", "balanced")
    assert fp_after != fp_before
    assert svc.get_cached_decision("paper", mode="review", profile_name="balanced") is None

    # record_trade hard stop sell automatically registers StopLossCooldown
    svc.record_trade("paper", dates[-1], "SH600519", OrderSide.SELL, 500, 80.0, note="触发硬止损卖出", override_t1=True)
    cds = svc.db.list_stop_loss_cooldowns("paper", active_on=dates[-1])
    assert len(cds) == 1 and cds[0].code == "SH600519"


def test_r6_backtest_parity_and_risk_attribution() -> None:
    dates = _biz_dates(date(2024, 1, 2), 110)
    # 10-day forward attribution unit test (including final-day exclusion)
    closes = [10.0 * (0.99 ** i) if i < 20 else 10.0 * (1.01 ** (i - 20)) for i in range(40)]
    df_attr = _make_bars("SZ002594", dates[:40], closes)
    events = [
        RiskEventRecord(trade_date=dates[5], code="SZ002594", rule_name="MIN_ADV_BLOCK", action_taken="BLOCK_BUY", ref_price=closes[5], notional_amount=10000.0),
        RiskEventRecord(trade_date=dates[25], code="SZ002594", rule_name="MIN_ADV_BLOCK", action_taken="BLOCK_BUY", ref_price=closes[25], notional_amount=10000.0),
        RiskEventRecord(trade_date=dates[39], code="SZ002594", rule_name="MIN_ADV_BLOCK", action_taken="BLOCK_BUY", ref_price=closes[39], notional_amount=10000.0),
    ]
    attr = compute_risk_attribution(events, {"SZ002594": df_attr}, dates[:40], horizon_days=10)
    assert attr.total_events == 3
    assert len(attr.rules) == 1
    rule = attr.rules[0]
    assert rule.trigger_count == 3
    assert rule.evaluated_count == 2  # final-day event excluded!
    assert rule.avoided_loss_amount > 0.0
    assert rule.missed_gain_amount > 0.0
    assert rule.win_rate == pytest.approx(0.5)

    # Full BacktestEngine run with instruments_by_code & risk_attribution output
    cfg = load_config()
    engine = BacktestEngine(cfg)
    bench_df = _make_bars("SH000300", dates, [3500.0 * (1.0015 ** i) for i in range(len(dates))])
    rally_then_drop = [20.0 * (1.002 ** i) if i < 70 else (20.0 * (1.002 ** 70) * (1.015 ** (i - 70)) if i < 90 else 20.0 * (1.002 ** 70) * (1.015 ** 20) * (0.96 ** (i - 90))) for i in range(len(dates))]
    df_a = _make_bars("SZ002594", dates, rally_then_drop, amount_each=9e7)
    df_st = _make_bars("SH600000", dates, rally_then_drop, amount_each=9e7)
    items = [
        WatchlistItem(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, limit_pct=0.10, use_market_regime=True),
        WatchlistItem(code="SH600000", name="*ST测试", asset_type=AssetType.STOCK, limit_pct=0.05, use_market_regime=True),
    ]
    instruments = {
        "SZ002594": InstrumentMeta(code="SZ002594", name="比亚迪", asset_type=AssetType.STOCK, industry="汽车", list_date="2011-06-30"),
        "SH600000": InstrumentMeta(code="SH600000", name="*ST测试", asset_type=AssetType.STOCK, is_st=True, list_date="2000-01-01"),
    }
    res = engine.run(
        items=items,
        bars_by_code={"SZ002594": df_a, "SH600000": df_st},
        benchmark_df=bench_df,
        start_date=dates[68],
        initial_capital=200000.0,
        fill_mode="close",
        instruments_by_code=instruments,
    )
    assert isinstance(res, BacktestResult)
    assert res.risk_attribution is not None
    assert res.risk_attribution.total_events > 0
    assert all(t.code != "SH600000" for t in res.trades)


# ============================================================
# R7: CLI, Webhook Markdown & Dashboard Chart
# ============================================================


def test_r7_cli_webhook_and_dashboard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config()
    cfg.database.path = str(tmp_path / "cli.db")
    cfg.database.auto_backup_enabled = False
    cfg.strategy.enable_pretrade_gate = False
    svc = QuantService(cfg)
    svc.init_workspace()

    dates = _biz_dates(date(2025, 1, 2), 90)
    _upsert_bars_df(svc.db, _make_bars("SH000300", dates, [3500.0 * (1.001 ** i) for i in range(90)]))
    _upsert_bars_df(svc.db, _make_bars("SH600519", dates, [100.0 * (1.002 ** i) for i in range(90)]))
    svc.db.upsert_trading_calendar(dates)
    svc.db.upsert_watchlist(WatchlistItem(code="SH600519", name="贵州茅台", asset_type=AssetType.STOCK, limit_pct=0.10))
    svc.record_trade("paper", dates[75], "SH600519", OrderSide.BUY, 500, 100.0)

    cli_mod = importlib.import_module("astock_quant.cli.app")
    monkeypatch.setattr(cli_mod, "_get_service", lambda: svc)
    runner = CliRunner()

    res_cf = runner.invoke(cli_app, ["account", "cashflow", "--account", "paper", "--amount", "25000", "--date", dates[-1], "--note", "cli_test"])
    assert res_cf.exit_code == 0, res_cf.output
    assert "出入金登记成功" in res_cf.output

    csv_out = tmp_path / "cond.csv"
    md_out = tmp_path / "cond.md"
    res_co = runner.invoke(cli_app, ["conditional-orders", "--account", "paper", "--export", str(csv_out), "--md-export", str(md_out)])
    assert res_co.exit_code == 0, res_co.output
    assert csv_out.exists() and "HARD_STOP" in csv_out.read_text(encoding="utf-8")
    assert md_out.exists() and "HARD_STOP" in md_out.read_text(encoding="utf-8")

    # Webhook Markdown summary + conditional order reminders
    rep = svc.get_cached_decision("paper", mode="review")
    assert rep is not None
    md = format_decision_markdown(rep)
    assert "## 组合风险摘要" in md
    assert "## 关键止损条件单提醒" in md

    # Dashboard _build_nav_figure unit_nav vs legacy total_equity
    df_unit = pd.DataFrame(
        {
            "trade_date": ["2026-03-04", "2026-03-05"],
            "total_equity": [200000.0, 220000.0],
            "unit_nav": [1.0, 1.1],
        }
    )
    fig_unit = _build_nav_figure(df_unit, 200000.0)
    assert fig_unit.data[0].name == "单位净值 (Unit NAV)"
    assert list(fig_unit.data[0].y) == [1.0, 1.1]

    df_legacy = pd.DataFrame(
        {
            "trade_date": ["2026-03-04", "2026-03-05"],
            "total_equity": [200000.0, 210000.0],
        }
    )
    fig_legacy = _build_nav_figure(df_legacy, 200000.0)
    assert fig_legacy.data[0].name == "总资产 (元)"
    assert list(fig_legacy.data[0].y) == [200000.0, 210000.0]
