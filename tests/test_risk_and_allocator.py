from __future__ import annotations

import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.models import (
    AccountSummary,
    AssetType,
    FactorBreakdown,
    MarketRegime,
    OrderSide,
    Position,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
)
from astock_quant.portfolio.allocator import allocate_orders


def _make_regime(
    regime: MarketRegime = MarketRegime.BULL,
    max_total_exposure: float = 1.0,
    buy_threshold: float = 66.0,
) -> RegimeStatus:
    return RegimeStatus(
        trade_date="2026-03-05",
        benchmark_code="SH000300",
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
    asset_type: AssetType = AssetType.STOCK,
    atr_raw: float = 0.0,
    use_market_regime: bool = True,
    can_buy_today: bool = True,
    can_sell_today: bool = True,
    block_reasons: list[str] | None = None,
    warnings: list[str] | None = None,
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
            block_reasons=block_reasons or [],
            warnings=warnings or [],
        ),
        atr_raw=atr_raw if atr_raw > 0 else round(price * 0.03, 4),
        use_market_regime=use_market_regime,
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
        total_pnl_pct=pnl / initial_capital if initial_capital else 0.0,
        position_ratio=mv / eq if eq else 0.0,
        positions=pos_list,
    )


class TestAllocatorRiskAndRules:
    def test_blocked_sell_limit_down_or_t1_does_not_credit_cash(self) -> None:
        cfg = load_config()
        fee_cfg = FeeConfig()
        # Hold 100k in SH600000 (limit-down blocked sell), 100k in SZ000001 (T+1 locked), 300 cash (< 1 lot ETF)
        pos_limit_down = Position(
            account="paper",
            code="SH600000",
            name="浦发银行",
            asset_type=AssetType.STOCK,
            total_shares=10000,
            available_shares=10000,
            avg_cost=10.0,
            entry_date="2026-03-01",
            last_price=10.0,
            market_value=100000.0,
        )
        pos_t1_locked = Position(
            account="paper",
            code="SZ000001",
            name="平安银行",
            asset_type=AssetType.STOCK,
            total_shares=10000,
            available_shares=0,  # T+1 locked
            avg_cost=10.0,
            entry_date="2026-03-05",
            last_price=10.0,
            market_value=100000.0,
        )
        summary = _make_summary(cash=300.0, positions=[pos_limit_down, pos_t1_locked])

        signals = [
            _make_signal(
                "SH600000",
                "浦发银行",
                SignalAction.SELL,
                score=30.0,
                price=10.0,
                can_sell_today=False,
                block_reasons=["跌停封死无法卖出"],
            ),
            _make_signal(
                "SZ000001",
                "平安银行",
                SignalAction.SELL,
                score=28.0,
                price=10.0,
                can_sell_today=True,
            ),
            _make_signal(
                "SH510300",
                "沪深300ETF",
                SignalAction.BUY,
                score=85.0,
                price=4.0,
                asset_type=AssetType.ETF,
            ),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        by_code = {p.code: p for p in plans}

        assert by_code["SH600000"].action == SignalAction.SELL
        assert by_code["SH600000"].executable is False
        assert by_code["SH600000"].delta_shares == 0
        assert by_code["SH600000"].est_net_cash == 0.0
        assert any("跌停" in w for w in by_code["SH600000"].warnings)

        assert by_code["SZ000001"].action == SignalAction.SELL
        assert by_code["SZ000001"].executable is False
        assert by_code["SZ000001"].delta_shares == 0
        assert by_code["SZ000001"].est_net_cash == 0.0
        assert any("T+1" in w for w in by_code["SZ000001"].warnings)

        # Because blocked sells freed 0 cash AND kept 100% weight, ETF cannot be bought
        assert by_code["SH510300"].action == SignalAction.WAIT
        assert by_code["SH510300"].executable is False

    def test_executable_sell_credits_cash_to_new_buy(self) -> None:
        cfg = load_config()
        cfg.strategy.max_daily_turnover = 2.0  # isolate cash-credit behavior from R0-6 two-sided turnover cap
        fee_cfg = FeeConfig()
        pos_sell = Position(
            account="paper",
            code="SH600000",
            name="浦发银行",
            asset_type=AssetType.STOCK,
            total_shares=10000,
            available_shares=10000,
            avg_cost=10.0,
            entry_date="2026-03-01",
            last_price=10.0,
            market_value=100000.0,
        )
        summary = _make_summary(cash=0.0, positions=[pos_sell], initial_capital=100000.0)
        signals = [
            _make_signal("SH600000", "浦发银行", SignalAction.SELL, score=30.0, price=10.0),
            _make_signal(
                "SH510300",
                "沪深300ETF",
                SignalAction.BUY,
                score=85.0,
                price=4.0,
                asset_type=AssetType.ETF,
            ),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        assert plans[0].code == "SH600000"
        assert plans[0].action == SignalAction.SELL
        assert plans[0].executable is True
        assert plans[0].est_net_cash > 99000.0

        assert plans[1].code == "SH510300"
        assert plans[1].action == SignalAction.BUY
        assert plans[1].executable is True
        assert plans[1].delta_shares > 0
        assert plans[1].delta_shares % 100 == 0

    def test_no_average_down_guardrail(self) -> None:
        cfg = load_config()
        fee_cfg = FeeConfig()
        # Down 5% (< -3% guardrail)
        pos_losing = Position(
            account="paper",
            code="SZ002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            total_shares=200,
            available_shares=200,
            avg_cost=200.0,
            entry_date="2026-03-01",
            last_price=190.0,
            market_value=38000.0,
            unrealized_pnl=-2000.0,
            unrealized_pnl_pct=-0.05,
        )
        summary = _make_summary(cash=162000.0, positions=[pos_losing])
        signals = [
            _make_signal("SZ002594", "比亚迪", SignalAction.BUY, score=88.0, price=190.0),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        assert len(plans) == 1
        assert plans[0].action == SignalAction.HOLD
        assert plans[0].executable is False
        assert plans[0].delta_shares == 0
        assert plans[0].target_shares == 200
        assert any("触发浮亏禁补仓护栏" in r for r in plans[0].reasons)

    def test_single_symbol_45pct_cap_and_100_share_rounding(self) -> None:
        cfg = load_config()
        fee_cfg = FeeConfig()
        summary = _make_summary(cash=200000.0)
        signals = [
            _make_signal(
                "SH510300",
                "沪深300ETF",
                SignalAction.BUY,
                score=90.0,
                price=4.13,
                asset_type=AssetType.ETF,
            ),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        buy = plans[0]
        assert buy.action == SignalAction.BUY
        assert buy.executable is True
        assert buy.delta_shares % 100 == 0
        # 25% of 200,000 = 50,000 -> floor(50000 / 413) * 100 = 12100 shares
        assert buy.delta_shares == 12100
        assert buy.target_weight <= 0.25 + 1e-9

    def test_score_priority_when_cash_constrained(self) -> None:
        cfg = load_config()
        cfg.profiles["aggressive"].max_single_weight = 0.45
        fee_cfg = FeeConfig()
        # Only 10,000 cash available while equity is 200,000 (rest in a non-signaled hold or cash constrained)
        # Use 50,010 total equity, 8,010 cash (with 0.5% buffer + fee, enough for 1 lot @ 40.0, not 2 lots)
        hold_pos = Position(
            account="paper",
            code="SH601318",
            name="中国平安",
            asset_type=AssetType.STOCK,
            total_shares=500,
            available_shares=500,
            avg_cost=40.0,
            entry_date="2026-02-01",
            last_price=40.0,
            market_value=20000.0,
        )
        hold_pos_2 = Position(
            account="paper",
            code="SH601628",
            name="中国人寿",
            asset_type=AssetType.STOCK,
            total_shares=1000,
            available_shares=1000,
            avg_cost=22.0,
            entry_date="2026-02-01",
            last_price=22.0,
            market_value=22000.0,
        )
        summary = _make_summary(cash=8010.0, positions=[hold_pos, hold_pos_2], initial_capital=50010.0)
        signals = [
            _make_signal("SH601318", "中国平安", SignalAction.HOLD, score=65.0, price=40.0),
            _make_signal("SH601628", "中国人寿", SignalAction.HOLD, score=65.0, price=22.0),
            _make_signal("SH600036", "招商银行", SignalAction.BUY, score=75.0, price=40.0),
            _make_signal("SZ002594", "比亚迪", SignalAction.BUY, score=92.0, price=40.0),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        by_code = {p.code: p for p in plans}

        # Higher-score SZ002594 gets the cash first (100 shares @ 40.0 = 4000)
        assert by_code["SZ002594"].action == SignalAction.BUY
        assert by_code["SZ002594"].executable is True
        assert by_code["SZ002594"].delta_shares == 100

        # Lower-score SH600036 runs out of cash -> WAIT with clear warning
        assert by_code["SH600036"].action == SignalAction.WAIT
        assert by_code["SH600036"].executable is False
        assert any("可用现金不足买入1手(100股)" in w for w in by_code["SH600036"].warnings)

    def test_rebalance_deadband_8pct_suppression(self) -> None:
        cfg = load_config()
        cfg.strategy.rebalance_deadband = 0.08
        cfg.profiles["aggressive"].max_single_weight = 0.45
        fee_cfg = FeeConfig()
        # Hold 40% weight (80,000 / 200,000); single-symbol cap is 45% -> diff is 5% < 8% deadband!
        pos_held = Position(
            account="paper",
            code="SH510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            total_shares=20000,
            available_shares=20000,
            avg_cost=3.8,
            entry_date="2026-02-01",
            last_price=4.0,
            market_value=80000.0,
            unrealized_pnl=4000.0,
            unrealized_pnl_pct=0.0526,
        )
        summary = _make_summary(cash=120000.0, positions=[pos_held])
        signals = [
            _make_signal(
                "SH510300",
                "沪深300ETF",
                SignalAction.BUY,
                score=88.0,
                price=4.0,
                asset_type=AssetType.ETF,
            ),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        assert len(plans) == 1
        assert plans[0].action == SignalAction.HOLD
        assert plans[0].executable is False
        assert plans[0].delta_shares == 0
        assert any("防抖阈值" in r for r in plans[0].reasons)

    def test_gold_etf_exempt_during_ashare_crash(self) -> None:
        cfg = load_config()
        cfg.strategy.defensive_etf_max_single_weight = 0.25
        fee_cfg = FeeConfig()
        summary = _make_summary(cash=200000.0)
        crash_regime = _make_regime(
            regime=MarketRegime.CRASH,
            max_total_exposure=0.0,
            buy_threshold=999.0,
        )
        signals = [
            _make_signal(
                "SH510300",
                "沪深300ETF",
                SignalAction.BUY,
                score=82.0,
                price=4.0,
                asset_type=AssetType.ETF,
                use_market_regime=True,
            ),
            _make_signal(
                "SH518880",
                "黄金ETF",
                SignalAction.BUY,
                score=84.0,
                price=6.0,
                asset_type=AssetType.ETF,
                use_market_regime=False,
            ),
        ]

        plans = allocate_orders(signals, summary, crash_regime, cfg, fee_cfg)
        by_code = {p.code: p for p in plans}

        # A-share regime-bound ETF gets 0 exposure in CRASH
        assert by_code["SH510300"].action == SignalAction.WAIT
        assert by_code["SH510300"].executable is False

        # Gold ETF bypasses A-share CRASH cap and gets up to 25% (50,000 / 6.0 = 8,300 shares)
        assert by_code["SH518880"].action == SignalAction.BUY
        assert by_code["SH518880"].executable is True
        assert by_code["SH518880"].delta_shares == 8300
        assert by_code["SH518880"].target_weight <= 0.25 + 1e-9

    def test_output_ordering_and_watchlist_completeness(self) -> None:
        cfg = load_config()
        fee_cfg = FeeConfig()
        positions = [
            Position(
                account="paper",
                code="SH600000",
                name="可卖股",
                asset_type=AssetType.STOCK,
                total_shares=2000,
                available_shares=2000,
                avg_cost=10.0,
                entry_date="2026-03-01",
                last_price=10.0,
                market_value=20000.0,
            ),
            Position(
                account="paper",
                code="SZ000001",
                name="锁定卖股",
                asset_type=AssetType.STOCK,
                total_shares=2000,
                available_shares=0,
                avg_cost=10.0,
                entry_date="2026-03-05",
                last_price=10.0,
                market_value=20000.0,
            ),
            Position(
                account="paper",
                code="SH600036",
                name="持有股",
                asset_type=AssetType.STOCK,
                total_shares=2000,
                available_shares=2000,
                avg_cost=10.0,
                entry_date="2026-03-01",
                last_price=10.0,
                market_value=20000.0,
            ),
        ]
        summary = _make_summary(cash=140000.0, positions=positions)
        signals = [
            _make_signal("SH518880", "观望标的", SignalAction.WAIT, score=55.0, price=6.0, asset_type=AssetType.ETF),
            _make_signal("SZ159915", "买入低分", SignalAction.BUY, score=72.0, price=2.0, asset_type=AssetType.ETF),
            _make_signal("SH600036", "持有股", SignalAction.HOLD, score=66.0, price=10.0),
            _make_signal("SZ000001", "锁定卖股", SignalAction.SELL, score=30.0, price=10.0),
            _make_signal("SH510300", "买入高分", SignalAction.BUY, score=88.0, price=4.0, asset_type=AssetType.ETF),
            _make_signal("SH600000", "可卖股", SignalAction.SELL, score=25.0, price=10.0),
        ]

        plans = allocate_orders(signals, summary, _make_regime(), cfg, fee_cfg)
        assert [p.code for p in plans] == [
            "SH600000",  # executable SELL
            "SZ000001",  # blocked SELL
            "SH510300",  # executable BUY (88.0)
            "SZ159915",  # executable BUY (72.0)
            "SH600036",  # HOLD
            "SH518880",  # WAIT
        ]
        assert plans[0].side == OrderSide.SELL and plans[0].executable is True
        assert plans[1].side == OrderSide.SELL and plans[1].executable is False
        assert plans[2].side == OrderSide.BUY and plans[2].executable is True
        assert plans[3].side == OrderSide.BUY and plans[3].executable is True
        assert plans[4].action == SignalAction.HOLD
        assert plans[5].action == SignalAction.WAIT

    def test_bear_crash_active_deleverage_and_soft_corr_and_dd_guard(self) -> None:
        from astock_quant.portfolio.risk_model import evaluate_drawdown_guard

        cfg = load_config()
        cfg.profiles["aggressive"].max_single_weight = 0.45
        fee_cfg = FeeConfig()
        positions = [
            Position(
                account="paper",
                code="SH600000",
                name="弱势股",
                asset_type=AssetType.STOCK,
                total_shares=6000,
                available_shares=6000,
                avg_cost=10.0,
                entry_date="2026-03-01",
                last_price=10.0,
                market_value=60000.0,
            ),
            Position(
                account="paper",
                code="SZ002594",
                name="强势股",
                asset_type=AssetType.STOCK,
                total_shares=4500,
                available_shares=4500,
                avg_cost=20.0,
                entry_date="2026-03-01",
                last_price=20.0,
                market_value=90000.0,
            ),
            Position(
                account="paper",
                code="SH518880",
                name="黄金ETF",
                asset_type=AssetType.ETF,
                total_shares=5000,
                available_shares=5000,
                avg_cost=6.0,
                entry_date="2026-03-01",
                last_price=6.0,
                market_value=30000.0,
            ),
        ]
        # Total equity = 180k MV + 20k cash = 200k; regime-bound held = 75% > 50% BEAR cap (excess 25% > 5%)
        summary = _make_summary(cash=20000.0, positions=positions)
        bear_regime = _make_regime(regime=MarketRegime.BEAR, max_total_exposure=0.50, buy_threshold=76.0)
        signals = [
            _make_signal("SH600000", "弱势股", SignalAction.HOLD, score=52.0, price=10.0, use_market_regime=True),
            _make_signal("SZ002594", "强势股", SignalAction.HOLD, score=74.0, price=20.0, use_market_regime=True),
            _make_signal("SH518880", "黄金ETF", SignalAction.HOLD, score=68.0, price=6.0, asset_type=AssetType.ETF, use_market_regime=False),
        ]
        plans = allocate_orders(signals, summary, bear_regime, cfg, fee_cfg)
        by_code = {p.code: p for p in plans}
        # Weakest regime-bound stock SH600000 is actively trimmed down first; exempt gold ETF is untouched
        assert by_code["SH600000"].action == SignalAction.SELL
        assert by_code["SH600000"].executable is True
        assert by_code["SH600000"].delta_shares == -5000
        assert by_code["SZ002594"].action == SignalAction.HOLD
        assert by_code["SH518880"].action == SignalAction.HOLD

        # Drawdown guard hysteresis: 10% -> DOWNGRADED, 15% -> HALTED, 9% -> DOWNGRADED, 7% -> NORMAL
        cfg.strategy.drawdown_warn_pct = 0.10
        cfg.strategy.drawdown_halt_pct = 0.16
        cfg.strategy.drawdown_recover_pct = 0.06
        st1 = evaluate_drawdown_guard(178000.0, 200000.0, "aggressive", "NORMAL", cfg)
        assert st1.active_level == "DOWNGRADED"
        assert st1.effective_profile == "balanced"
        assert st1.halt_new_buys is False

        st2 = evaluate_drawdown_guard(168000.0, 200000.0, "aggressive", st1.active_level, cfg)
        assert st2.active_level == "HALTED"
        assert st2.effective_profile == "defensive"
        assert st2.halt_new_buys is True

        st3 = evaluate_drawdown_guard(182000.0, 200000.0, "aggressive", st2.active_level, cfg)
        assert st3.active_level == "DOWNGRADED"  # 9% >= 6% recover threshold

        st4 = evaluate_drawdown_guard(190000.0, 200000.0, "aggressive", st3.active_level, cfg)
        assert st4.active_level == "NORMAL"
        assert st4.effective_profile == "aggressive"

        # Cooldown completion transitions HALTED -> DOWNGRADED (defensive probation) to prevent cash deadlock
        st_cooled = evaluate_drawdown_guard(
            160000.0,
            200000.0,
            "aggressive",
            "HALTED",
            cfg,
            halted_days=cfg.strategy.drawdown_halt_cooldown_days,
        )
        assert st_cooled.active_level == "DOWNGRADED"
        assert st_cooled.effective_profile == "defensive"
        assert st_cooled.halt_new_buys is False
        assert st_cooled.cooldown_remaining == 0

        # Empty secondary style benchmarks must not dilute primary benchmark exposure
        from astock_quant.strategy.regime import evaluate_market_regime, evaluate_style_regimes

        dates_b = [f"2025-01-{d:02d}" for d in range(1, 29)] + [f"2025-02-{d:02d}" for d in range(1, 29)] + [f"2025-03-{d:02d}" for d in range(1, 20)]
        bear_df = pd.DataFrame(
            [
                {
                    "trade_date": dt,
                    "raw_open": 4000.0 - i * 10.0,
                    "raw_high": 4010.0 - i * 10.0,
                    "raw_low": 3990.0 - i * 10.0,
                    "raw_close": 4000.0 - i * 10.0,
                    "adj_open": 4000.0 - i * 10.0,
                    "adj_high": 4010.0 - i * 10.0,
                    "adj_low": 3990.0 - i * 10.0,
                    "adj_close": 4000.0 - i * 10.0,
                    "volume": 1e8,
                }
                for i, dt in enumerate(dates_b)
            ]
        )
        solo_reg = evaluate_market_regime(
            bear_df,
            profile=cfg.profiles["aggressive"],
            benchmark_code="SH000300",
        )
        comp_reg, style_map = evaluate_style_regimes(
            benchmark_dfs={"SH000300": bear_df, "SZ399006": pd.DataFrame()},
            profile=cfg.profiles["aggressive"],
            primary_benchmark="SH000300",
        )
        assert "SZ399006" not in style_map
        assert comp_reg.max_total_exposure == pytest.approx(solo_reg.max_total_exposure)
        assert comp_reg.max_total_exposure < 0.40

        # When HALTED, BUY candidates are suppressed to WAIT
        buy_sig = [_make_signal("SH510300", "沪深300ETF", SignalAction.BUY, score=85.0, price=4.0, asset_type=AssetType.ETF)]
        halted_plans = allocate_orders(buy_sig, _make_summary(cash=200000.0), _make_regime(), cfg, fee_cfg, drawdown_guard=st2)
        assert halted_plans[0].action == SignalAction.WAIT
        assert halted_plans[0].executable is False

        # Soft correlation discount reduces weight without blocking when corr = 0.90
        corr_df = pd.DataFrame(
            [[1.0, 0.90], [0.90, 1.0]],
            index=["SZ002594", "SH600000"],
            columns=["SZ002594", "SH600000"],
        )
        pos_held = [
            Position(
                account="paper",
                code="SZ002594",
                name="强势股",
                asset_type=AssetType.STOCK,
                total_shares=2000,
                available_shares=2000,
                avg_cost=20.0,
                entry_date="2026-03-01",
                last_price=20.0,
                market_value=40000.0,
            )
        ]
        corr_summary = _make_summary(cash=160000.0, positions=pos_held)
        corr_sigs = [
            _make_signal("SZ002594", "强势股", SignalAction.HOLD, score=72.0, price=20.0),
            _make_signal("SH600000", "高相关股", SignalAction.BUY, score=85.0, price=10.0),
        ]
        p_no_corr = allocate_orders(corr_sigs, corr_summary, _make_regime(), cfg, fee_cfg, corr_matrix=None)
        p_with_corr = allocate_orders(corr_sigs, corr_summary, _make_regime(), cfg, fee_cfg, corr_matrix=corr_df)
        w_no = next(p for p in p_no_corr if p.code == "SH600000").target_weight
        w_yes = next(p for p in p_with_corr if p.code == "SH600000").target_weight
        assert 0.0 < w_yes < w_no
