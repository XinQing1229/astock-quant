from __future__ import annotations

from pathlib import Path

import pytest

from astock_quant.config import FeeConfig, load_config
from astock_quant.models import AssetType, OrderSide
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.storage.db import QuantDB


@pytest.fixture()
def ledger(tmp_path: Path) -> LedgerManager:
    cfg = load_config()
    db = QuantDB(tmp_path / "test_quant.db")
    return LedgerManager(db=db, config=cfg)


class TestDualAccountIsolation:
    def test_default_accounts_and_fee_isolation(self, ledger: LedgerManager) -> None:
        assert ledger.db.get_account("live") is None
        ledger.db.ensure_account(
            account="paper_alt",
            label="模拟盘2",
            initial_capital=100000.0,
            fees=FeeConfig(),
            account_type="paper",
        )
        paper_sum = ledger.get_account_summary("paper", {})
        alt_sum = ledger.get_account_summary("paper_alt", {})

        assert paper_sum.initial_capital == 200000.0
        assert paper_sum.cash == 200000.0
        assert alt_sum.initial_capital == 100000.0
        assert alt_sum.cash == 100000.0

        # Updating paper_alt fee config must not affect paper
        alt_fees = FeeConfig(etf_commission_rate=0.00005, etf_exempt_min5=True)
        ledger.update_account_fees("paper_alt", alt_fees)

        assert ledger.get_account_fees("paper_alt").etf_exempt_min5 is True
        assert ledger.get_account_fees("paper_alt").etf_commission_rate == 0.00005
        assert ledger.get_account_fees("paper").etf_exempt_min5 is False

        # Trading in paper must not touch paper_alt
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-02",
            code="510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.BUY,
            shares=10000,
            price=4.0,
        )
        assert len(ledger.get_account_summary("paper", {"SH510300": 4.0}).positions) == 1
        assert len(ledger.get_account_summary("paper_alt", {"SH510300": 4.0}).positions) == 0
        assert ledger.get_account_summary("paper_alt", {}).cash == 100000.0


class TestTPlusOneAndTrades:
    def test_t_plus_1_lock_and_next_day_unlock(self, ledger: LedgerManager) -> None:
        buy = ledger.record_trade(
            account="paper",
            trade_date="2026-03-02",
            code="002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=200,
            price=250.0,
            entry_atr=8.0,
        )
        assert buy.id is not None
        assert buy.code == "SZ002594"
        assert buy.gross_amount == 50000.0
        # commission = 12.50, transfer = 0.50 -> total 13.00
        assert buy.total_fee == 13.00
        assert buy.net_cash_flow == -50013.00

        pos = ledger.db.get_position("paper", "SZ002594")
        assert pos is not None
        assert pos.total_shares == 200
        assert pos.available_shares == 0

        # Same-day sell must fail T+1 check
        with pytest.raises(ValueError, match="T\\+1"):
            ledger.record_trade(
                account="paper",
                trade_date="2026-03-02",
                code="002594",
                name="比亚迪",
                asset_type=AssetType.STOCK,
                side=OrderSide.SELL,
                shares=100,
                price=255.0,
            )

        # Next day: add 100 shares -> old 200 unlock first, new 100 remain locked
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-03",
            code="002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            side=OrderSide.BUY,
            shares=100,
            price=280.0,
            entry_atr=9.0,
        )
        pos2 = ledger.db.get_position("paper", "SZ002594")
        assert pos2 is not None
        assert pos2.total_shares == 300
        assert pos2.available_shares == 200
        # R0-8: BUY fees (13.00 + 7.28) are capitalized into avg_cost
        assert pos2.avg_cost == pytest.approx((200 * 250.0 + 13.0 + 100 * 280.0 + 7.28) / 300)
        assert pos2.peak_price == 280.0

        # Selling 200 unlocked shares on 03-03 succeeds; selling 300 fails
        with pytest.raises(ValueError, match="T\\+1"):
            ledger.record_trade(
                account="paper",
                trade_date="2026-03-03",
                code="002594",
                name="比亚迪",
                asset_type=AssetType.STOCK,
                side=OrderSide.SELL,
                shares=300,
                price=282.0,
            )

        sell1 = ledger.record_trade(
            account="paper",
            trade_date="2026-03-03",
            code="002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=200,
            price=282.0,
        )
        assert sell1.stamp_duty == round(56400.0 * 0.0005, 2)
        pos3 = ledger.db.get_position("paper", "SZ002594")
        assert pos3 is not None
        assert pos3.total_shares == 100
        assert pos3.available_shares == 0

        # Next day 03-04 unlocks remaining 100 and full exit deletes position
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-04",
            code="002594",
            name="比亚迪",
            asset_type=AssetType.STOCK,
            side=OrderSide.SELL,
            shares=100,
            price=285.0,
        )
        assert ledger.db.get_position("paper", "SZ002594") is None

    def test_buy_validations_and_override_t1(self, ledger: LedgerManager) -> None:
        with pytest.raises(ValueError, match="multiple of 100"):
            ledger.record_trade(
                account="paper",
                trade_date="2026-03-02",
                code="510300",
                name="沪深300ETF",
                asset_type=AssetType.ETF,
                side=OrderSide.BUY,
                shares=150,
                price=4.0,
            )

        with pytest.raises(ValueError, match="Insufficient cash"):
            ledger.record_trade(
                account="paper",
                trade_date="2026-03-02",
                code="600519",
                name="贵州茅台",
                asset_type=AssetType.STOCK,
                side=OrderSide.BUY,
                shares=200,
                price=1500.0,  # 300k > 200k paper capital
            )

        ledger.record_trade(
            account="paper",
            trade_date="2026-03-02",
            code="510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.BUY,
            shares=1000,
            price=4.0,
        )
        # override_t1 allows manual correction on same date
        ledger.record_trade(
            account="paper",
            trade_date="2026-03-02",
            code="510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            side=OrderSide.SELL,
            shares=1000,
            price=4.0,
            override_t1=True,
        )
        assert ledger.db.get_position("paper", "SH510300") is None


class TestImportCorporateActionAndNav:
    def test_import_position_peaks_and_summary(self, ledger: LedgerManager) -> None:
        pos = ledger.import_position(
            account="paper",
            code="518880",
            name="黄金ETF",
            asset_type=AssetType.ETF,
            shares=10000,
            avg_cost=6.0,
            entry_date="2026-02-20",
            set_cash=140000.0,
            entry_atr=0.12,
            peak_price=6.2,
        )
        assert pos.code == "SH518880"
        assert pos.available_shares == 10000

        # Peak ratchets upward only
        ledger.update_position_peaks("paper", {"518880": 6.5})
        assert ledger.db.get_position("paper", "SH518880").peak_price == 6.5
        ledger.update_position_peaks("paper", {"SH518880": 6.1})
        assert ledger.db.get_position("paper", "SH518880").peak_price == 6.5

        summary = ledger.get_account_summary("paper", {"SH518880": 6.6})
        assert summary.cash == 140000.0
        assert summary.market_value == 66000.0
        assert summary.total_equity == 206000.0
        assert summary.total_pnl == 6000.0
        assert summary.total_pnl_pct == pytest.approx(0.03)
        assert summary.position_ratio == pytest.approx(66000.0 / 206000.0)
        assert summary.positions[0].unrealized_pnl == 6000.0
        assert summary.positions[0].unrealized_pnl_pct == pytest.approx(0.10)

        # Fallback to avg_cost when price missing
        fallback_sum = ledger.get_account_summary("paper", {})
        assert fallback_sum.market_value == 60000.0
        assert fallback_sum.positions[0].unrealized_pnl == 0.0

    def test_corporate_action_ex_dividend_and_bonus_shares(self, ledger: LedgerManager) -> None:
        ledger.import_position(
            account="paper",
            code="600519",
            name="贵州茅台",
            asset_type=AssetType.STOCK,
            shares=100,
            avg_cost=100.0,
            entry_date="2026-02-01",
            set_cash=90000.0,
            entry_atr=3.0,
            peak_price=110.0,
        )
        # 10派10元 (cash_dividend=1.0? Here ¥10/share) + 10送10股 (bonus_shares_ratio=1.0)
        updated = ledger.apply_corporate_action(
            account="paper",
            code="600519",
            cash_dividend_per_share=10.0,
            bonus_shares_ratio=1.0,
            trade_date="2026-03-05",
        )
        assert updated is not None
        assert updated.total_shares == 200
        assert updated.available_shares == 200
        assert updated.avg_cost == pytest.approx(45.0)
        assert updated.peak_price == pytest.approx(50.0)
        assert updated.entry_atr == pytest.approx(1.5)

        # Cash credited with 100 * 10 = 1000
        summary = ledger.get_account_summary("paper", {"SH600519": 45.0})
        assert summary.cash == 91000.0
        assert summary.market_value == 9000.0
        assert summary.total_equity == 100000.0
        # No false stop-loss: unrealized PnL at ex-right price is 0%
        assert summary.positions[0].unrealized_pnl_pct == pytest.approx(0.0)

    def test_nav_snapshots_and_reset(self, ledger: LedgerManager) -> None:
        ledger.import_position(
            account="paper",
            code="510300",
            name="沪深300ETF",
            asset_type=AssetType.ETF,
            shares=25000,
            avg_cost=4.0,
            entry_date="2026-03-01",
            set_cash=100000.0,
        )
        ledger.record_nav_snapshot("paper", "2026-03-02", {"SH510300": 4.2})
        ledger.record_nav_snapshot("paper", "2026-03-03", {"SH510300": 4.4})

        nav_df = ledger.db.list_nav("paper")
        assert len(nav_df) == 2
        assert nav_df.iloc[0]["total_equity"] == 205000.0
        assert nav_df.iloc[0]["daily_return"] == pytest.approx(5000.0 / 200000.0)
        assert nav_df.iloc[1]["total_equity"] == 210000.0
        assert nav_df.iloc[1]["daily_return"] == pytest.approx(5000.0 / 205000.0)

        ledger.adjust_cash("paper", 120000.0)
        assert ledger.db.get_account("paper")["cash"] == 120000.0

        ledger.reset_account("paper")
        reset_sum = ledger.get_account_summary("paper", {})
        assert reset_sum.cash == 200000.0
        assert reset_sum.positions == []
        assert ledger.db.list_nav("paper").empty
