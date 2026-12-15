from __future__ import annotations

import bisect
from datetime import date
import math
from typing import TYPE_CHECKING

import pandas as pd
from pydantic import BaseModel, Field

from astock_quant.config import AppConfig
from astock_quant.models import (
    CorporateAction,
    EarningsForecastEvent,
    InstrumentMeta,
    RestrictedUnlockEvent,
    StopLossCooldown,
    WatchlistItem,
)

if TYPE_CHECKING:
    from astock_quant.data.calendar_service import TradingCalendarService
    from astock_quant.data.preopen_snapshot import PreOpenInfo


class PreTradeCheckResult(BaseModel):
    passed: bool = True
    can_buy: bool = True
    block_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    triggered_rules: list[str] = Field(default_factory=list)
    adv20: float = 0.0
    max_order_notional: float | None = None


from astock_quant.core.utils import parse_iso_date as _parse_iso_date
from astock_quant.core.utils import safe_float as _safe_float


def evaluate_pretrade_gate(
    item: WatchlistItem,
    bars_df: pd.DataFrame | None,
    trade_date: str,
    config: AppConfig,
    instrument: InstrumentMeta | None = None,
    ex_action: CorporateAction | None = None,
    active_cooldown: StopLossCooldown | None = None,
    pre_sliced: bool = False,
    upcoming_unlocks: list[RestrictedUnlockEvent] | None = None,
    recent_forecasts: list[EarningsForecastEvent] | None = None,
    trading_dates: list[str] | None = None,
    calendar: TradingCalendarService | None = None,
    preopen_info: PreOpenInfo | None = None,
) -> PreTradeCheckResult:
    """Evaluate pre-trade risk gate rules causally up to `trade_date`."""
    td_str = str(trade_date or "")

    if not config.strategy.enable_pretrade_gate:
        return PreTradeCheckResult(passed=True, can_buy=True)

    # Strictly causal slicing & ascending sort so callers passing full history cannot leak future bars
    if pre_sliced:
        work_df = bars_df if bars_df is not None else pd.DataFrame()
    elif bars_df is not None and not bars_df.empty and "trade_date" in bars_df.columns:
        work_df = bars_df.copy()
        work_df["_td_str"] = work_df["trade_date"].astype(str)
        if td_str:
            work_df = work_df[work_df["_td_str"] <= td_str]
        work_df = work_df.sort_values("_td_str", kind="mergesort").drop(columns=["_td_str"])
    else:
        work_df = bars_df.copy() if bars_df is not None else pd.DataFrame()

    can_buy = True
    block_reasons: list[str] = []
    warnings: list[str] = []
    triggered_rules: list[str] = []

    # 1. ST / Delisting block
    if config.strategy.block_st_buy:
        is_st = bool(instrument is not None and instrument.is_st) or ("ST" in item.name.upper())
        is_delisted = bool(
            instrument is not None
            and instrument.delist_date
            and td_str
            and td_str >= str(instrument.delist_date)
        )
        if is_st or is_delisted:
            can_buy = False
            triggered_rules.append("ST_BLOCK")
            if is_delisted:
                block_reasons.append(f"标的已达/临近退市日期({instrument.delist_date})，禁止买入")
            else:
                block_reasons.append("ST/*ST 风险警示标的禁止买入")

    # 2. New listing minimum trading/calendar days check
    min_listing_days = max(0, int(config.strategy.min_listing_days))
    if min_listing_days > 0:
        list_dt = _parse_iso_date(instrument.list_date) if instrument is not None else None
        td_dt = _parse_iso_date(td_str)
        if list_dt is not None and td_dt is not None:
            days_listed = (td_dt - list_dt).days
            if days_listed < min_listing_days:
                can_buy = False
                triggered_rules.append("NEW_LISTING_BLOCK")
                block_reasons.append(
                    f"次新股上市仅 {days_listed} 天（< {min_listing_days} 天），暂不买入"
                )
        elif not work_df.empty and len(work_df) < min_listing_days:
            can_buy = False
            triggered_rules.append("NEW_LISTING_BLOCK")
            block_reasons.append(
                f"历史交易样本仅 {len(work_df)} 日（< {min_listing_days} 日），次新/新样本暂不买入"
            )

    # 0. Pre-open static suspension guard (if PreOpenInfo snapshot is provided)
    if preopen_info is not None and preopen_info.is_suspended:
        can_buy = False
        triggered_rules.append("PREOPEN_SUSPENDED_BLOCK")
        block_reasons.append("盘前静态快照显示标的当日停牌，拦截新开仓")

    # 3. Unadjusted single-day price anomaly Kill Switch (without corporate action or pre-open ex-div flag)
    is_ex_div_today = ex_action is not None or bool(preopen_info is not None and preopen_info.is_ex_dividend)
    if (
        config.strategy.enable_price_anomaly_guard
        and len(work_df) >= 2
        and not is_ex_div_today
    ):
        cols = work_df.columns
        if "raw_close" in cols:
            rc_vals = work_df["raw_close"].to_numpy()
            prev_close = _safe_float(rc_vals[-2], 0.0)
            curr_close = _safe_float(rc_vals[-1], 0.0)
        else:
            prev_close = 0.0
            curr_close = 0.0
        if (prev_close == 0.0 or curr_close == 0.0) and "adj_close" in cols:
            ac_vals = work_df["adj_close"].to_numpy()
            if prev_close == 0.0:
                prev_close = _safe_float(ac_vals[-2], 0.0)
            if curr_close == 0.0:
                curr_close = _safe_float(ac_vals[-1], 0.0)
        if prev_close > 0.0 and curr_close > 0.0:
            abs_ret = abs(curr_close / prev_close - 1.0)
            limit_guard = float(item.limit_pct) + 0.02
            if abs_ret > limit_guard:
                can_buy = False
                triggered_rules.append("PRICE_ANOMALY_KILL_SWITCH")
                block_reasons.append(
                    f"无除权单日涨跌幅异常({abs_ret:.1%} > {limit_guard:.1%})，触发价格断层保护"
                )

    # 4. Recent 20-day ADV liquidity floor & max single order notional
    adv20 = 0.0
    max_order_notional: float | None = None
    if not work_df.empty and "amount" in work_df.columns:
        cols = work_df.columns
        n_rows = len(work_df)
        amts_arr = work_df["amount"].to_numpy()
        susp_arr = work_df["is_suspended"].to_numpy() if "is_suspended" in cols else None
        has_ohlcv_susp = (
            "volume" in cols and "raw_high" in cols and "raw_low" in cols
        )
        if has_ohlcv_susp:
            vol_arr = work_df["volume"].to_numpy()
            high_arr = work_df["raw_high"].to_numpy()
            low_arr = work_df["raw_low"].to_numpy()
        else:
            vol_arr = high_arr = low_arr = None

        non_susp_count = 0
        amt_sum = 0.0
        amt_valid = 0
        for idx in range(n_rows - 1, -1, -1):
            if susp_arr is not None:
                sv = susp_arr[idx]
                if sv is True or (sv is not False and sv is not None and not (isinstance(sv, float) and math.isnan(sv)) and bool(sv)):
                    continue
            if has_ohlcv_susp:
                v = _safe_float(vol_arr[idx], 0.0)
                h = _safe_float(high_arr[idx], 0.0)
                l = _safe_float(low_arr[idx], 0.0)
                if v <= 0.0 and h == l:
                    continue
            non_susp_count += 1
            a = amts_arr[idx]
            if a is not None:
                try:
                    af = float(a)
                    if math.isfinite(af):
                        amt_sum += af
                        amt_valid += 1
                except (TypeError, ValueError):
                    pass
            if non_susp_count >= 20:
                break
        if amt_valid > 0:
            adv20 = max(0.0, amt_sum / amt_valid)

    etf_min_adv = getattr(config.strategy, "etf_min_avg_daily_amount", None)
    min_adv = (
        float(etf_min_adv)
        if (not item.use_market_regime and etf_min_adv is not None)
        else float(config.strategy.min_avg_daily_amount)
    )
    if min_adv > 0.0 and adv20 < min_adv:
        can_buy = False
        triggered_rules.append("MIN_ADV_BLOCK")
        block_reasons.append(
            f"近20日日均成交额 {adv20 / 1e4:.0f} 万元低于流动性下限 {min_adv / 1e4:.0f} 万元"
        )

    adv_ratio = float(config.strategy.max_order_adv_ratio)
    if adv20 > 0.0 and adv_ratio > 0.0:
        max_order_notional = round(adv20 * adv_ratio, 2)

    # 5. Hard stop-loss cooldown block
    if (
        active_cooldown is not None
        and td_str
        and td_str <= str(active_cooldown.cooldown_until)
    ):
        can_buy = False
        triggered_rules.append("COOLDOWN_BLOCK")
        block_reasons.append(
            f"处于硬止损冷却期(至 {active_cooldown.cooldown_until})，暂不买入"
        )

    # 6. Upcoming large restricted-share unlock event risk (P1)
    if (
        getattr(config.strategy, "enable_unlock_event_guard", True)
        and upcoming_unlocks
        and td_str
    ):
        lookahead_tds = max(1, int(getattr(config.strategy, "unlock_lookahead_trading_days", 15)))
        ratio_th = max(0.0, float(getattr(config.strategy, "unlock_float_ratio_threshold", 0.05)))
        unlock_action = str(getattr(config.strategy, "unlock_event_action", "block") or "block").lower()

        cutoff_date = ""
        if calendar is not None:
            cutoff_date = calendar.offset_trade_date(td_str, lookahead_tds) or ""
            if not cutoff_date:
                latest_td = calendar.get_latest_trade_date()
                if latest_td and latest_td > td_str:
                    cutoff_date = latest_td
        elif trading_dates:
            idx = bisect.bisect_right(trading_dates, td_str)
            if idx < len(trading_dates):
                target_idx = min(idx + lookahead_tds - 1, len(trading_dates) - 1)
                cutoff_date = trading_dates[target_idx]
        if not cutoff_date:
            td_dt = _parse_iso_date(td_str)
            if td_dt is not None:
                from datetime import timedelta

                cutoff_date = (td_dt + timedelta(days=int(math.ceil(lookahead_tds * 1.5)) + 2)).isoformat()

        hit_unlocks = [
            ev
            for ev in upcoming_unlocks
            if ev.unlock_date >= td_str
            and (not cutoff_date or ev.unlock_date <= cutoff_date)
            and float(ev.unlock_ratio_float) > ratio_th
        ]
        if hit_unlocks:
            worst = max(hit_unlocks, key=lambda e: float(e.unlock_ratio_float))
            type_suffix = f" ({worst.share_type})" if worst.share_type else ""
            msg = (
                f"未来{lookahead_tds}个交易日内存在大额限售解禁："
                f"{worst.unlock_date} 解禁占流通股 {worst.unlock_ratio_float:.1%}{type_suffix}"
            )
            if unlock_action == "block":
                can_buy = False
                triggered_rules.append("UPCOMING_UNLOCK_BLOCK")
                block_reasons.append(msg + "，拦截新开仓")
                warnings.append(msg)
            else:
                triggered_rules.append("UPCOMING_UNLOCK_WARN")
                warnings.append(msg)

    # 7. Earnings forecast risk warning (P1, strictly causal announce_date <= trade_date)
    if (
        getattr(config.strategy, "enable_earnings_forecast_warning", True)
        and recent_forecasts
        and td_str
    ):
        drop_th = float(getattr(config.strategy, "earnings_forecast_drop_threshold", -0.50))
        causal_forecasts = [
            ev for ev in recent_forecasts if ev.announce_date and ev.announce_date <= td_str
        ]
        if causal_forecasts:
            latest_fc = max(causal_forecasts, key=lambda e: (e.announce_date, e.report_date))
            ftype = str(latest_fc.forecast_type or "").strip()
            min_chg = latest_fc.change_min_pct
            is_loss_type = any(k in ftype for k in ("首亏", "续亏"))
            is_deep_drop = (
                any(k in ftype for k in ("预减", "略减", "减亏", "下降"))
                and min_chg is not None
                and float(min_chg) <= drop_th
            ) or (min_chg is not None and float(min_chg) <= drop_th)
            if is_loss_type or is_deep_drop:
                triggered_rules.append("EARNINGS_FORECAST_WARN")
                chg_txt = f"，预计变动 {min_chg:+.0%}" if min_chg is not None else ""
                warnings.append(
                    f"业绩预告风险({latest_fc.report_date} | 公告 {latest_fc.announce_date})："
                    f"{ftype or '预减'}{chg_txt}"
                )

    return PreTradeCheckResult(
        passed=can_buy,
        can_buy=can_buy,
        block_reasons=block_reasons,
        warnings=warnings,
        triggered_rules=triggered_rules,
        adv20=round(adv20, 2),
        max_order_notional=max_order_notional,
    )
