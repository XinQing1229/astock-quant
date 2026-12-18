from __future__ import annotations

from astock_quant.models import AssetType, FactorBreakdown, RiskEvaluation, SignalAction, SignalResult
from astock_quant.services.diagnostics_service import _build_etf_pool_overview


def _make_signal(
    *,
    code: str,
    name: str,
    engine_code: float,
    price: float = 2.0,
    change_pct: float = 0.005,
    metrics: dict[str, float] | None = None,
    reasons: list[str] | None = None,
    block_reasons: list[str] | None = None,
    warnings: list[str] | None = None,
    can_buy_today: bool = True,
    premium_rate: float | None = None,
) -> SignalResult:
    m = {"engine_code": engine_code, **(metrics or {})}
    return SignalResult(
        code=code,
        name=name,
        asset_type=AssetType.ETF,
        trade_date="2026-12-18",
        mode="preclose",
        price=price,
        prev_close=price / (1.0 + change_pct),
        change_pct=change_pct,
        action=SignalAction.WAIT,
        score=70.0,
        breakdown=FactorBreakdown(
            total_score=70.0,
            raw_signal=0.0,
            reasons=reasons or [],
            metrics=m,
        ),
        risk=RiskEvaluation(
            pretrade_blocked=bool(block_reasons),
            can_buy_today=can_buy_today,
            can_sell_today=True,
            block_reasons=block_reasons or [],
            warnings=warnings or [],
        ),
        etf_premium_rate=premium_rate,
        atr_raw=0.02,
    )


def test_build_etf_pool_overview_core_and_sat_statuses_and_order() -> None:
    signals = [
        _make_signal(
            code="SH513500",
            name="标普500ETF",
            engine_code=1.0,
            metrics={"target_weight_pct": 0.0, "core_weight_pct": 25.2, "max_asset_weight_pct": 50.0},
            premium_rate=0.0482,
            warnings=["QDII溢价 4.82% > 3% 拦截线"],
        ),
        _make_signal(
            code="SH518880",
            name="黄金ETF",
            engine_code=1.0,
            metrics={"target_weight_pct": 18.6, "core_weight_pct": 24.8, "max_asset_weight_pct": 50.0},
            premium_rate=-0.0066,
        ),
        _make_signal(
            code="SH510880",
            name="红利ETF",
            engine_code=1.0,
            metrics={"target_weight_pct": 37.5, "core_weight_pct": 50.0, "max_asset_weight_pct": 50.0},
            premium_rate=0.0063,
        ),
        _make_signal(
            code="SH510300",
            name="沪深300ETF",
            engine_code=2.0,
            metrics={"sat_zscore": -0.76, "sat_trend_ok": 0.0, "sat_ma_window": 30.0, "sat_below_ma": 1.0, "sat_top_k": 1.0},
            can_buy_today=False,
            block_reasons=["收盘价低于 MA30 趋势线"],
        ),
        _make_signal(
            code="SH513100",
            name="纳指ETF",
            engine_code=2.0,
            metrics={"sat_zscore": -0.78, "sat_trend_ok": 1.0, "sat_ma_window": 30.0, "sat_top_k": 1.0},
            can_buy_today=True,
        ),
        _make_signal(
            code="SH588000",
            name="科创50ETF",
            engine_code=2.0,
            metrics={"sat_zscore": 0.42, "sat_trend_ok": 1.0, "sat_ma_window": 30.0, "sat_top_k": 1.0},
            can_buy_today=True,
        ),
        _make_signal(
            code="SH512100",
            name="中证1000ETF",
            engine_code=2.0,
            metrics={"sat_zscore": 1.63, "sat_trend_ok": 1.0, "sat_ma_window": 30.0, "sat_top_k": 1.0},
            can_buy_today=True,
        ),
        _make_signal(
            code="SZ159915",
            name="创业板ETF",
            engine_code=2.0,
            metrics={"sat_zscore": -0.55, "sat_trend_ok": 0.0, "sat_ma_window": 30.0, "sat_below_ma": 1.0, "sat_top_k": 1.0},
            can_buy_today=False,
            block_reasons=["收盘价低于 MA30 趋势线"],
        ),
        _make_signal(
            code="SH513180",
            name="恒生科技指数ETF",
            engine_code=2.0,
            metrics={"sat_zscore": -0.63, "sat_trend_ok": 0.0, "sat_ma_window": 30.0, "sat_below_ma": 1.0, "sat_top_k": 1.0},
            can_buy_today=False,
            block_reasons=["收盘价低于 MA30 趋势线"],
        ),
    ]

    overview = _build_etf_pool_overview(
        signals=signals,
        pos_codes={"SH510880", "SH518880", "SH588000"},
        actionable_orders=[],
    )

    assert overview["total_count"] == 9
    assert [r["code"] for r in overview["core"]] == ["SH510880", "SH518880", "SH513500"]
    assert [r["status_label"] for r in overview["core"]] == ["持有中", "持有中", "溢价拦截"]
    assert overview["core"][0]["reason"] == "已达到单资产 37.5% 上限"
    assert overview["core"][1]["reason"] == "底仓正常配置中"
    assert overview["core"][2]["reason"] == "溢价偏高，对应资金留作现金"

    assert [r["code"] for r in overview["satellite"]] == [
        "SH512100",
        "SH588000",
        "SH513100",
        "SZ159915",
        "SH513180",
        "SH510300",
    ]
    assert [r["status_label"] for r in overview["satellite"]] == [
        "候补观察",
        "持有中",
        "未入选",
        "破趋势",
        "破趋势",
        "破趋势",
    ]
    assert overview["satellite"][0]["reason"] == "动量排第一，待下次调仓评估"
    assert overview["satellite"][3]["reason"] == "价格低于 30 日均线"
    for row in overview["core"] + overview["satellite"]:
        assert "斜率" not in row["reason"]
        assert "综合Z" not in row["reason"]


def test_build_etf_pool_overview_pending_orders_override_status() -> None:
    signals = [
        _make_signal(
            code="SH512100",
            name="中证1000ETF",
            engine_code=2.0,
            metrics={"sat_zscore": 1.63, "sat_trend_ok": 1.0, "sat_ma_window": 30.0},
        ),
        _make_signal(
            code="SH588000",
            name="科创50ETF",
            engine_code=2.0,
            metrics={"sat_zscore": -0.40, "sat_trend_ok": 0.0, "sat_ma_window": 30.0, "sat_below_ma": 1.0},
            can_buy_today=False,
        ),
    ]
    overview = _build_etf_pool_overview(
        signals=signals,
        pos_codes={"SH588000"},
        actionable_orders=[
            {"code": "SH512100", "side": "BUY", "status": "pending"},
            {"code": "SH588000", "side": "SELL", "status": "pending"},
        ],
    )
    by_code = {r["code"]: r for r in overview["satellite"]}
    assert by_code["SH512100"]["status"] == "buy"
    assert by_code["SH512100"]["status_label"] == "待买入"
    assert by_code["SH588000"]["status"] == "sell"
    assert by_code["SH588000"]["status_label"] == "待卖出"
    assert "30 日均线" in by_code["SH588000"]["reason"]


def test_fallback_engine_and_cached_overheat_regression() -> None:
    from astock_quant.services.diagnostics_service import _resolve_etf_engine_info

    fallback_sig = _make_signal(
        code="SZ159655",
        name="标普ETF(华夏)",
        engine_code=3.0,
        metrics={"target_weight_pct": 18.0},
    )
    fallback_sig.breakdown.component_scores["momentum_slope_r2"] = 55.0

    eng_type, _ = _resolve_etf_engine_info(True, fallback_sig)
    assert eng_type == "fallback"

    overheat_sig = _make_signal(
        code="SH512100",
        name="中证1000ETF",
        engine_code=2.0,
        metrics={"sat_zscore": 1.50},
        can_buy_today=False,
        block_reasons=["波动率历史分位 96.0% > 95% 过热刹车"],
    )

    overview = _build_etf_pool_overview(
        signals=[fallback_sig, overheat_sig],
        pos_codes={"SZ159655"},
        actionable_orders=[],
    )
    assert [r["code"] for r in overview["core"]] == ["SZ159655"]
    assert overview["core"][0]["status_label"] == "持有中"
    assert [r["code"] for r in overview["satellite"]] == ["SH512100"]
    assert overview["satellite"][0]["status"] == "warn"
    assert overview["satellite"][0]["status_label"] == "波动过热"
