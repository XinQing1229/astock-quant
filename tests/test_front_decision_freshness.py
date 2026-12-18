from __future__ import annotations

from datetime import datetime, timedelta, timezone

from astock_quant.services.diagnostics_service import _evaluate_decision_freshness

CN_TZ = timezone(timedelta(hours=8))


class _FakeCalendar:
    def __init__(self, dates: list[str]) -> None:
        self._dates = sorted(dates)
        self._set = set(self._dates)

    def get_latest_trade_date(self) -> str | None:
        return self._dates[-1] if self._dates else None

    def is_trade_day(self, d: str) -> bool:
        return d in self._set

    def get_previous_trade_date(self, d: str, *, inclusive: bool = True) -> str | None:
        candidates = [x for x in self._dates if (x <= d if inclusive else x < d)]
        return candidates[-1] if candidates else None


def _cn(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=CN_TZ)


def test_newer_release_and_incomplete_catchup_take_precedence() -> None:
    cal = _FakeCalendar(["2026-12-16", "2026-12-17", "2026-12-18"])
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=False,
        has_newer_release=True,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 16, 0),
        calendar=cal,
    ) == (True, "newer_release")

    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=["SH510300"],
        cur_dt=_cn(2026, 12, 17, 16, 0),
        calendar=cal,
    ) == (True, "incomplete_catchup")


def test_trading_day_afternoon_and_post_close_freshness() -> None:
    cal = _FakeCalendar(["2026-12-16", "2026-12-17", "2026-12-18"])

    # Pre-open (09:00): yesterday's finalized snapshot is fresh
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-16",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 9, 0),
        calendar=cal,
    ) == (False, None)

    # Pre-open (09:00): 2-days-old snapshot is stale
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-15",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 9, 0),
        calendar=cal,
    ) == (True, "stale_trade_date")

    # Trading day afternoon (14:35): yesterday's snapshot is behind -> auto-refresh
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-16",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 14, 35),
        calendar=cal,
    ) == (True, "intraday_update")

    # Trading day afternoon (14:35): already refreshed today -> no repeat trigger
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=True,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 14, 35),
        calendar=cal,
    ) == (False, None)

    # Between 15:00 and 15:05: bars are not finalized yet (< 15:05 cutoff) -> no premature settle
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=True,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 15, 2),
        calendar=cal,
    ) == (False, None)

    # Post-close (>= 15:05): intraday preview from today needs close settlement
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=True,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 15, 5),
        calendar=cal,
    ) == (True, "post_close_settle")

    # Post-close (15:10): finalized snapshot for today -> fresh
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 17, 15, 10),
        calendar=cal,
    ) == (False, None)


def test_weekend_and_holiday_freshness() -> None:
    # 2026-12-19 is Saturday; latest trade day is Friday 2026-12-18
    cal = _FakeCalendar(["2026-12-17", "2026-12-18", "2026-12-21"])

    assert _evaluate_decision_freshness(
        as_of_date="2026-12-18",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 19, 14, 0),
        calendar=cal,
    ) == (False, None)

    assert _evaluate_decision_freshness(
        as_of_date="2026-12-17",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 19, 14, 0),
        calendar=cal,
    ) == (True, "stale_trade_date")

    # Fallback without calendar on Saturday
    assert _evaluate_decision_freshness(
        as_of_date="2026-12-18",
        is_intraday_preview=False,
        has_newer_release=False,
        incomplete_codes=[],
        cur_dt=_cn(2026, 12, 19, 14, 0),
        calendar=None,
    ) == (False, None)


def test_build_front_decision_dto_etf_rotation_candidates(tmp_path) -> None:
    from astock_quant.config import AppConfig
    from astock_quant.models import (
        AccountSummary,
        AssetType,
        DecisionReport,
        FactorBreakdown,
        MarketRegime,
        RegimeStatus,
        RiskEvaluation,
        SignalAction,
        SignalResult,
    )
    from astock_quant.service import QuantService
    from astock_quant.storage.db import QuantDB

    db = QuantDB(tmp_path / "etf_dto.db")
    cfg = AppConfig()
    svc = QuantService(config=cfg, db=db, strategy_key="etf_rotation")

    core_sig = SignalResult(
        code="SH510300",
        name="沪深300ETF",
        asset_type=AssetType.ETF,
        trade_date="2026-12-18",
        mode="preclose",
        price=4.0,
        prev_close=3.98,
        change_pct=0.5,
        score=55.0,
        action=SignalAction.HOLD,
        atr_raw=0.05,
        risk=RiskEvaluation(can_buy_today=True),
        breakdown=FactorBreakdown(
            total_score=55.0,
            component_scores={"core_inv_var": 0.5},
            metrics={"engine_code": 1.0, "core_weight_pct": 40.0},
            reasons=["Core 底仓"],
        ),
        scoring_mode="etf_rotation",
    )
    sat_sig = SignalResult(
        code="SH512480",
        name="半导体ETF",
        asset_type=AssetType.ETF,
        trade_date="2026-12-18",
        mode="preclose",
        price=1.2,
        prev_close=1.18,
        change_pct=1.8,
        score=82.0,
        action=SignalAction.BUY,
        atr_raw=0.03,
        risk=RiskEvaluation(can_buy_today=True),
        breakdown=FactorBreakdown(
            total_score=82.0,
            component_scores={"momentum_slope_r2": 1.4},
            metrics={"engine_code": 2.0, "sat_zscore": 1.65},
            reasons=["Satellite 动量"],
        ),
        scoring_mode="etf_rotation",
    )
    report = DecisionReport(
        account="paper",
        mode="preclose",
        as_of_date="2026-12-18",
        generated_at="2026-12-18T14:55:00+08:00",
        is_intraday_preview=True,
        strategy_key="etf_rotation",
        regime=RegimeStatus(
            trade_date="2026-12-18",
            benchmark_code="SH000300",
            regime=MarketRegime.NEUTRAL,
            close=4000.0,
            ma20=3980.0,
            ma60=3900.0,
            ret_10d=0.01,
            ret_20d=0.03,
            max_total_exposure=0.8,
            buy_threshold=60.0,
            summary="neutral",
        ),
        summary=AccountSummary(
            account="paper",
            label="Paper",
            initial_capital=100000.0,
            cash=100000.0,
            market_value=0.0,
            total_equity=100000.0,
            total_pnl=0.0,
            total_pnl_pct=0.0,
            position_ratio=0.0,
        ),
        signals=[core_sig, sat_sig],
        orders=[],
    )

    dto = svc.build_front_decision_dto(report, top_n=10)
    assert len(dto.top_candidates) == 2
    assert dto.top_candidates[0]["code"] == "SH512480"
    assert dto.top_candidates[0]["etf_engine_type"] == "satellite"
    assert dto.top_candidates[1]["code"] == "SH510300"
    assert dto.top_candidates[1]["etf_engine_type"] == "core"
    db.close()
