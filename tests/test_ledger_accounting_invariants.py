"""Randomized stateful property/fuzz tests for Ledger, FillKernel, Fees, and Event-Sourcing Integrity."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.models import AssetType, CorporateAction, OrderSide, Position
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.portfolio.fill_kernel import apply_fill
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.storage.db import QuantDB
from astock_quant.storage.ledger_integrity import verify_account_ledger_integrity


@pytest.mark.parametrize("seed", [101, 202, 303, 404])
def test_ledger_randomized_multiday_accounting_and_event_replay_invariants(
    tmp_path: Path,
    seed: int,
) -> None:
    """Fuzz 50 trading days of random BUYs, SELLs, T+1 unlocks, cash flows, and corporate actions.

    After EVERY step asserts:
    - total_equity == cash + sum(total_shares * price)
    - cash >= 0, total_shares >= 0, 0 <= available_shares <= total_shares
    - T+1 discipline (same-day BUY shares stay frozen until next trading day)
    - At end of run, full event-sourcing replay (`verify_account_ledger_integrity`) matches DB with 0 drift!
    """
    rng = np.random.default_rng(seed)
    cfg = load_config()
    db = QuantDB(tmp_path / f"fuzz_{seed}.db")
    fees = FeeConfig(
        stock_commission_rate=0.00025,
        stock_min_commission=5.0,
        stock_stamp_duty_sell=0.0005,
        stock_transfer_fee_rate=0.00001,
        etf_commission_rate=0.00015,
        etf_min_commission=5.0,
        etf_exempt_min5=False,
    )
    initial_capital = 300000.0
    db.ensure_account("paper", label="FuzzAccount", initial_capital=initial_capital, fees=fees)
    ledger = LedgerManager(db=db, config=cfg)

    universe = [
        ("SH600519", "贵州茅台", AssetType.STOCK, 100, 100),
        ("SZ300750", "宁德时代", AssetType.STOCK, 100, 100),
        ("SH688001", "科创样本", AssetType.STOCK, 200, 1),  # STAR board: >=200, step 1
        ("SH510300", "沪深300ETF", AssetType.ETF, 100, 100),
        ("SH518880", "黄金ETF", AssetType.ETF, 100, 100),
    ]
    prices: dict[str, float] = {
        "SH600519": 120.0,
        "SZ300750": 85.0,
        "SH688001": 40.0,
        "SH510300": 4.0,
        "SH518880": 6.5,
    }
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-06-02", periods=50)]

    for day_idx, td in enumerate(dates):
        # Evolve prices randomly (-6% .. +6%)
        for code in prices:
            prices[code] = round(max(1.0, prices[code] * (1.0 + float(rng.uniform(-0.06, 0.06)))), 3)

        # Start of day: refresh T+1 -> all previously held shares become available
        ledger.refresh_t_plus_1("paper", td)
        for p in db.list_positions("paper"):
            assert p.available_shares == p.total_shares

        # Occasional corporate action on a held symbol (pre-open, priority 0)
        held = [p for p in db.list_positions("paper") if p.total_shares > 0]
        if held and day_idx > 3 and rng.random() < 0.18:
            target_pos = held[int(rng.integers(0, len(held)))]
            cash_div = round(float(rng.choice([0.0, 0.05, 0.20, 0.50])), 2)
            bonus_ratio = float(rng.choice([0.0, 0.0, 0.10, 0.20]))
            if cash_div > 0 or bonus_ratio > 0:
                ca = CorporateAction(
                    code=target_pos.code,
                    ex_date=td,
                    cash_dividend_per_share=cash_div,
                    bonus_shares_ratio=bonus_ratio,
                    source="provider",
                    note="fuzz_ca",
                )
                db.upsert_corporate_actions([ca])
                # Apply once and record in applied_corporate_actions for event replay
                pre_cash = float(db.get_account("paper")["cash"])
                pre_sh = target_pos.total_shares
                updated = ledger.apply_corporate_action(
                    "paper",
                    target_pos.code,
                    cash_dividend_per_share=cash_div,
                    bonus_shares_ratio=bonus_ratio,
                    trade_date=td,
                )
                db.mark_corporate_action_applied("paper", target_pos.code, td)
                assert updated is not None
                assert updated.total_shares == int(round(pre_sh * (1.0 + bonus_ratio)))
                post_cash = float(db.get_account("paper")["cash"])
                assert post_cash == pytest.approx(round(pre_cash + round(pre_sh * cash_div, 2), 2), abs=0.02)

        # Occasional deposit / withdrawal (priority 1)
        if rng.random() < 0.15:
            cur_cash = float(db.get_account("paper")["cash"])
            if rng.random() < 0.6 or cur_cash < 5000.0:
                amt = round(float(rng.uniform(2000.0, 30000.0)), 2)
            else:
                amt = -round(float(rng.uniform(1000.0, min(20000.0, cur_cash * 0.5))), 2)
            pre_summary = ledger.get_account_summary("paper", prices)
            ledger.record_cash_flow("paper", td, amt, latest_prices=prices, note="fuzz_cf")
            post_summary = ledger.get_account_summary("paper", prices)
            # Unit NAV continuity across cash flow
            assert post_summary.unit_nav == pytest.approx(pre_summary.unit_nav, rel=1e-4, abs=1e-4)

        # 2..4 random BUY/SELL actions on day `td`
        n_actions = int(rng.integers(2, 5))
        for _ in range(n_actions):
            code, name, atype, min_lot, step = universe[int(rng.integers(0, len(universe)))]
            px = prices[code]
            pos = db.get_position("paper", code)
            cur_cash = float(db.get_account("paper")["cash"])

            do_buy = (pos is None or pos.available_shares <= 0) or (rng.random() < 0.55)
            if do_buy:
                # Size an affordable valid lot
                max_budget = cur_cash * float(rng.uniform(0.05, 0.35))
                raw_sh = int(max_budget // (px * 1.002))
                if raw_sh < min_lot:
                    continue
                if step == 100:
                    shares = (raw_sh // 100) * 100
                else:
                    shares = min_lot + ((raw_sh - min_lot) // step) * step
                if shares < min_lot:
                    continue
                fee_est = calculate_fees(atype, OrderSide.BUY, round(shares * px, 2), fees).total_fee
                if shares * px + fee_est > cur_cash:
                    continue

                prev_avail = pos.available_shares if pos else 0
                ledger.record_trade(
                    account="paper",
                    trade_date=td,
                    code=code,
                    name=name,
                    asset_type=atype,
                    side=OrderSide.BUY,
                    shares=shares,
                    price=px,
                )
                # T+1 invariant: newly bought shares are frozen on trade date `td`
                after_pos = db.get_position("paper", code)
                assert after_pos is not None
                assert after_pos.available_shares == prev_avail
                assert after_pos.total_shares >= after_pos.available_shares
            else:
                assert pos is not None and pos.available_shares > 0
                if rng.random() < 0.4 or pos.available_shares <= 100:
                    sell_sh = pos.available_shares  # Full available sell
                else:
                    sell_sh = int(rng.integers(1, pos.available_shares))
                    if sell_sh >= 100:
                        sell_sh = (sell_sh // 100) * 100 or pos.available_shares
                ledger.record_trade(
                    account="paper",
                    trade_date=td,
                    code=code,
                    name=name,
                    asset_type=atype,
                    side=OrderSide.SELL,
                    shares=sell_sh,
                    price=px,
                )

            # Check strict accounting invariants after EVERY single trade
            summary = ledger.get_account_summary("paper", prices)
            assert summary.cash >= -1e-6
            calc_mv = sum(p.total_shares * prices[p.code] for p in summary.positions)
            assert summary.total_equity == pytest.approx(summary.cash + calc_mv, abs=0.05)
            for p in summary.positions:
                assert p.total_shares > 0
                assert 0 <= p.available_shares <= p.total_shares
                assert p.avg_cost > 0

    # End-of-fuzz event-sourcing replay verification: zero silent ledger drift!
    integrity = verify_account_ledger_integrity(db, "paper", cash_tol=0.02, share_tol=0)
    assert integrity.ok is True, f"Ledger integrity failed (seed={seed}): {integrity.issues}, diff={integrity.cash_diff}"
    assert integrity.position_diffs == []
    assert integrity.events_replayed > 0


def test_fill_kernel_pure_accounting_and_lot_rule_fuzz_invariants() -> None:
    """Fuzz pure apply_fill over 300 transitions checking cash conservation, T+1, and board lot guards."""
    rng = np.random.default_rng(777)
    cash = 500000.0
    pos: Position | None = None
    code = "SH688001"  # STAR board: min 200, step 1

    # Invalid inputs must ALWAYS reject cleanly
    with pytest.raises(ValueError, match="must be >= 200"):
        apply_fill(
            cash,
            None,
            account="paper",
            trade_date="2026-01-05",
            code=code,
            name="STAR",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=20.0,
            total_fee=5.0,
        )
    with pytest.raises(ValueError, match="multiple of 100"):
        apply_fill(
            cash,
            None,
            account="paper",
            trade_date="2026-01-05",
            code="SH600519",
            name="Main",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=150,
            price=20.0,
            total_fee=5.0,
        )

    for step in range(300):
        px = round(float(rng.uniform(10.0, 60.0)), 2)
        day = f"2026-02-{(step // 10) + 1:02d}"
        # Every 10 steps simulate next day T+1 unlock
        if step % 10 == 0 and pos is not None:
            pos = pos.model_copy(update={"available_shares": pos.total_shares})

        if pos is None or pos.available_shares == 0 or rng.random() < 0.5:
            sh = int(rng.integers(200, 600))
            fee = round(max(5.0, sh * px * 0.00025), 2)
            if sh * px + fee > cash:
                with pytest.raises(ValueError, match="Insufficient cash"):
                    apply_fill(
                        cash,
                        pos,
                        account="paper",
                        trade_date=day,
                        code=code,
                        name="STAR",
                        asset_type=AssetType.STOCK,
                        side=OrderSide.BUY,
                        shares=sh,
                        price=px,
                        total_fee=fee,
                    )
                continue
            out = apply_fill(
                cash,
                pos,
                account="paper",
                trade_date=day,
                code=code,
                name="STAR",
                asset_type=AssetType.STOCK,
                side=OrderSide.BUY,
                shares=sh,
                price=px,
                total_fee=fee,
            )
            assert out.new_cash == pytest.approx(round(cash + out.net_cash_flow, 2), abs=0.01)
            assert out.new_cash >= 0.0
            assert out.new_position is not None
            assert out.new_position.total_shares == (pos.total_shares if pos else 0) + sh
            assert out.new_position.available_shares == (pos.available_shares if pos else 0)
            cash = out.new_cash
            pos = out.new_position
        else:
            # Test T+1 oversell rejection whenever frozen shares exist
            if pos.total_shares > pos.available_shares:
                with pytest.raises(ValueError):
                    apply_fill(
                        cash,
                        pos,
                        account="paper",
                        trade_date=day,
                        code=code,
                        name="STAR",
                        asset_type=AssetType.STOCK,
                        side=OrderSide.SELL,
                        shares=pos.available_shares + 1,
                        price=px,
                        total_fee=5.0,
                    )
            sell_sh = int(rng.integers(1, pos.available_shares + 1))
            fee = round(max(5.0, sell_sh * px * 0.00075), 2)
            prev_cost = pos.avg_cost
            prev_tot = pos.total_shares
            out = apply_fill(
                cash,
                pos,
                account="paper",
                trade_date=day,
                code=code,
                name="STAR",
                asset_type=AssetType.STOCK,
                side=OrderSide.SELL,
                shares=sell_sh,
                price=px,
                total_fee=fee,
            )
            assert out.new_cash == pytest.approx(round(cash + out.net_cash_flow, 2), abs=0.01)
            expected_rpnl = round((out.gross_amount - out.total_fee) - prev_cost * sell_sh, 2)
            assert out.realized_pnl == pytest.approx(expected_rpnl, abs=0.05)
            if sell_sh == prev_tot:
                assert out.new_position is None
            else:
                assert out.new_position is not None
                assert out.new_position.total_shares == prev_tot - sell_sh
                assert 0 <= out.new_position.available_shares <= out.new_position.total_shares
            cash = out.new_cash
            pos = out.new_position


def test_fees_monotonicity_stamp_duty_and_rounding_fuzz_invariants() -> None:
    """Fuzz calculate_fees across 400 sorted amounts verifying non-negativity, additivity, and monotonicity."""
    fees = FeeConfig()
    amounts = sorted(np.geomspace(10.0, 5_000_000.0, 100).tolist())

    for asset_type in (AssetType.STOCK, AssetType.ETF):
        for side in (OrderSide.BUY, OrderSide.SELL):
            prev_total = -1.0
            for gross in amounts:
                bd = calculate_fees(asset_type, side, round(gross, 2), fees)
                assert bd.commission >= 0.0
                assert bd.stamp_duty >= 0.0
                assert bd.transfer_fee >= 0.0
                assert bd.total_fee == pytest.approx(
                    round(bd.commission + bd.stamp_duty + bd.transfer_fee, 2),
                    abs=1e-9,
                )
                assert bd.total_fee >= prev_total - 1e-9  # Monotonically non-decreasing
                prev_total = bd.total_fee

                if asset_type == AssetType.ETF or side == OrderSide.BUY:
                    assert bd.stamp_duty == 0.0
                else:
                    assert bd.stamp_duty >= 0.0
