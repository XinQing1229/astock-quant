from __future__ import annotations

import pytest

from astock_quant.config import BacktestConfig, FeeConfig
from astock_quant.data.symbol import (
    calc_limit_prices,
    default_limit_pct,
    default_style_benchmark,
    default_use_market_regime,
    detect_asset_type,
    normalize_code,
    resolve_slippage_rate,
    to_baostock_code,
    to_bare_code,
    to_tencent_code,
)
from astock_quant.models import AssetType, OrderSide
from astock_quant.portfolio.fees import calculate_fees, max_affordable_shares


class TestSymbolUtilities:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("600519", "SH600519"),
            ("sh600519", "SH600519"),
            ("600519.SH", "SH600519"),
            ("sh.600519", "SH600519"),
            ("002594", "SZ002594"),
            ("sz_002594", "SZ002594"),
            ("002594.sz", "SZ002594"),
            ("300750", "SZ300750"),
            ("510300", "SH510300"),
            ("159915", "SZ159915"),
            ("588000", "SH588000"),
            ("830799", "BJ830799"),
        ],
    )
    def test_normalize_code_variants(self, raw: str, expected: str) -> None:
        assert normalize_code(raw) == expected

    def test_normalize_index_codes(self) -> None:
        assert normalize_code("000300", is_index=True) == "SH000300"
        assert normalize_code("000001", is_index=True) == "SH000001"
        assert normalize_code("399006", is_index=True) == "SZ399006"

    @pytest.mark.parametrize("bad", ["", "   ", "12345", "USAAPL", "700001"])
    def test_normalize_code_invalid(self, bad: str) -> None:
        with pytest.raises(ValueError):
            normalize_code(bad)

    def test_provider_code_helpers(self) -> None:
        assert to_bare_code("SH600519") == "600519"
        assert to_tencent_code("600519") == "sh600519"
        assert to_baostock_code("002594") == "sz.002594"

    @pytest.mark.parametrize(
        ("code", "is_index", "expected_type"),
        [
            ("600519", False, AssetType.STOCK),
            ("002594", False, AssetType.STOCK),
            ("300750", False, AssetType.STOCK),
            ("688981", False, AssetType.STOCK),
            ("510300", False, AssetType.ETF),
            ("518880", False, AssetType.ETF),
            ("588000", False, AssetType.ETF),
            ("159915", False, AssetType.ETF),
            ("SH000300", False, AssetType.INDEX),
            ("SZ399006", False, AssetType.INDEX),
            ("000300", True, AssetType.INDEX),
        ],
    )
    def test_detect_asset_type(
        self, code: str, is_index: bool, expected_type: AssetType
    ) -> None:
        assert detect_asset_type(code, is_index=is_index) == expected_type

    def test_default_limit_pct_by_board(self) -> None:
        assert default_limit_pct("SH600519", AssetType.STOCK) == 0.10
        assert default_limit_pct("SZ002594", AssetType.STOCK, name="*ST样例") == 0.05
        assert default_limit_pct("SZ300750", AssetType.STOCK) == 0.20
        assert default_limit_pct("SH688981", AssetType.STOCK) == 0.20
        assert default_limit_pct("BJ830799", AssetType.STOCK) == 0.30
        assert default_limit_pct("SH510300", AssetType.ETF) == 0.10
        assert default_limit_pct("SZ159915", AssetType.ETF) == 0.20
        assert default_limit_pct("SZ159363", AssetType.ETF) == 0.20
        assert default_limit_pct("SZ159999", AssetType.ETF, name="某创业板人工智能ETF") == 0.20
        assert default_limit_pct("SH588000", AssetType.ETF) == 0.20
        assert default_limit_pct("SH589010", AssetType.ETF) == 0.20

    def test_style_benchmark_and_differentiated_slippage(self) -> None:
        assert default_style_benchmark("SH600519", AssetType.STOCK) == "SH000300"
        assert default_style_benchmark("SZ300502", AssetType.STOCK) == "SZ399006"
        assert default_style_benchmark("SH688981", AssetType.STOCK) == "SZ399006"
        assert default_style_benchmark("SZ159363", AssetType.ETF, name="创业板人工智能ETF") == "SZ399006"
        assert default_style_benchmark("SH510300", AssetType.ETF, name="沪深300ETF") == "SH000300"

        bt = BacktestConfig()
        assert resolve_slippage_rate("SH510300", AssetType.ETF, 0.10, bt) == pytest.approx(0.0004)
        assert resolve_slippage_rate("SH600519", AssetType.STOCK, 0.10, bt) == pytest.approx(0.0010)
        assert resolve_slippage_rate("SZ300502", AssetType.STOCK, 0.20, bt) == pytest.approx(0.0018)

    def test_default_use_market_regime(self) -> None:
        assert default_use_market_regime("SH518880", AssetType.ETF) is False
        assert default_use_market_regime("SH513100", AssetType.ETF) is False
        assert default_use_market_regime("SH510300", AssetType.ETF) is True
        assert default_use_market_regime("SH600519", AssetType.STOCK) is True

    def test_calc_limit_prices(self) -> None:
        up, down = calc_limit_prices(100.0, 0.10)
        assert up == 110.0
        assert down == 90.0
        etf_up, etf_down = calc_limit_prices(4.0, 0.10)
        assert etf_up == 4.4
        assert etf_down == 3.6


class TestFeeCalculations:
    def test_zero_or_negative_gross(self) -> None:
        cfg = FeeConfig()
        for amt in (0.0, -500.0):
            res = calculate_fees(AssetType.STOCK, OrderSide.BUY, amt, cfg)
            assert res.commission == 0.0
            assert res.stamp_duty == 0.0
            assert res.transfer_fee == 0.0
            assert res.total_fee == 0.0

    def test_stock_buy_min_commission_floor(self) -> None:
        cfg = FeeConfig()
        # 10,000 * 0.00025 = 2.50 -> floored to 5.00; transfer = 0.10; no stamp duty on buy
        res = calculate_fees(AssetType.STOCK, OrderSide.BUY, 10000.0, cfg)
        assert res.commission == 5.00
        assert res.stamp_duty == 0.00
        assert res.transfer_fee == 0.10
        assert res.total_fee == 5.10

    def test_stock_buy_and_sell_above_min(self) -> None:
        cfg = FeeConfig()
        buy = calculate_fees(AssetType.STOCK, OrderSide.BUY, 100000.0, cfg)
        assert buy.commission == 25.00
        assert buy.stamp_duty == 0.00
        assert buy.transfer_fee == 1.00
        assert buy.total_fee == 26.00

        sell = calculate_fees(AssetType.STOCK, OrderSide.SELL, 100000.0, cfg)
        assert sell.commission == 25.00
        assert sell.stamp_duty == 50.00
        assert sell.transfer_fee == 1.00
        assert sell.total_fee == 76.00

    def test_etf_min5_vs_exempt_min5(self) -> None:
        cfg_min5 = FeeConfig(etf_commission_rate=0.0001, etf_min_commission=5.0, etf_exempt_min5=False)
        res_min5 = calculate_fees(AssetType.ETF, OrderSide.SELL, 10000.0, cfg_min5)
        assert res_min5.commission == 5.00
        assert res_min5.stamp_duty == 0.00
        assert res_min5.transfer_fee == 0.00
        assert res_min5.total_fee == 5.00

        cfg_exempt = FeeConfig(etf_commission_rate=0.0001, etf_min_commission=5.0, etf_exempt_min5=True)
        res_exempt = calculate_fees(AssetType.ETF, OrderSide.SELL, 10000.0, cfg_exempt)
        assert res_exempt.commission == 1.00
        assert res_exempt.stamp_duty == 0.00
        assert res_exempt.transfer_fee == 0.00
        assert res_exempt.total_fee == 1.00

    def test_max_affordable_shares_respects_lots_buffer_and_fee(self) -> None:
        cfg = FeeConfig()
        # Price 10.0 -> 100 shares = 1000; buffered = 1005.0; fee = 5.01 -> total 1010.01
        assert max_affordable_shares(1010.00, 10.0, AssetType.STOCK, cfg, buffer_ratio=0.005) == 0
        assert max_affordable_shares(1010.01, 10.0, AssetType.STOCK, cfg, buffer_ratio=0.005) == 100

        # 20,000 cash at price 10.0 -> 1900 shares: 19000 * 1.005 + 5.19 = 19100.19 <= 20000
        # 2000 shares: 20000 * 1.005 + 5.20 = 20105.20 > 20000
        shares = max_affordable_shares(20000.0, 10.0, AssetType.STOCK, cfg, buffer_ratio=0.005)
        assert shares == 1900
        assert shares % 100 == 0
        fee = calculate_fees(AssetType.STOCK, OrderSide.BUY, shares * 10.0, cfg).total_fee
        assert shares * 10.0 * 1.005 + fee <= 20000.0
