"""Web 模拟盘适配层：将独立 `etf_quant` (v1.6.0-aggressive) 引擎无缝桥接至 `DecisionReport`。"""

from __future__ import annotations

import logging
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import numpy as np
import pandas as pd

from astock_quant.core.time_utils import now_cn, now_cn_iso, today_cn_str
from astock_quant.models import (
    AssetType,
    DecisionReport,
    DrawdownGuardState,
    FactorBreakdown,
    MarketRegime,
    OrderPlan,
    OrderSide,
    RealtimeQuote,
    RegimeStatus,
    RiskEvaluation,
    SignalAction,
    SignalResult,
    WatchlistItem,
)
from astock_quant.portfolio.fees import calculate_fees
from astock_quant.services.etf_execution_helpers import (
    calc_affordable_buy_shares,
    compute_sell_shares,
    create_warmed_combiner,
    round_etf_price,
)
from astock_quant.services.etf_research_adapter import build_etf_config_from_app_config
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle, load_etf_data_from_sqlite
from etf_quant.engines import _is_period_end, _is_week_rebalance_day
from etf_quant.indicators import (
    annualized_volatility,
    atr_pct,
    momentum_score,
    volatility_percentile,
    volume_price_flow_factor,
)

logger = logging.getLogger(__name__)


def _slice_bundle_up_to(bundle: MarketDataBundle, max_date: str) -> MarketDataBundle:
    """Slice MarketDataBundle to completed trading bars <= max_date (for next_open signal discipline)."""
    valid_dates = [d for d in bundle.dates if d <= max_date]
    if not valid_dates or len(valid_dates) == len(bundle.dates):
        return bundle
    prem = bundle.premium_rates
    if not prem.empty:
        prem = prem.loc[prem.index <= max_date].copy()
    return MarketDataBundle(
        adj_close=bundle.adj_close.loc[valid_dates].copy(),
        adj_high=bundle.adj_high.loc[valid_dates].copy(),
        adj_low=bundle.adj_low.loc[valid_dates].copy(),
        raw_open=bundle.raw_open.loc[valid_dates].copy(),
        raw_close=bundle.raw_close.loc[valid_dates].copy(),
        amount=bundle.amount.loc[valid_dates].copy(),
        is_suspended=bundle.is_suspended.loc[valid_dates].copy(),
        corporate_actions=bundle.corporate_actions,
        premium_rates=prem,
    )


def _overlay_live_premiums_on_bundle(
    bundle: MarketDataBundle,
    quotes: dict[str, RealtimeQuote],
    signal_date: str,
) -> tuple[MarketDataBundle, str | None]:
    """Overlay live QDII IOPV premium_rate onto signal_date without mutating completed OHLC signal bars."""
    if not quotes:
        return bundle, None

    valid_dates = [
        str(q.trade_date)[:10]
        for q in quotes.values()
        if q.trade_date and float(q.price or 0.0) > 0.0
    ]
    live_quote_date = max(valid_dates) if valid_dates else None

    premium_rates = bundle.premium_rates.copy()
    updated_prem = False
    for code in bundle.codes:
        q = quotes.get(code)
        if q is not None and q.premium_rate is not None:
            if premium_rates.empty:
                premium_rates = pd.DataFrame(np.nan, index=[signal_date], columns=bundle.codes)
            if code not in premium_rates.columns:
                premium_rates[code] = np.nan
            if signal_date not in premium_rates.index:
                premium_rates.loc[signal_date] = np.nan
            premium_rates.loc[signal_date, code] = float(q.premium_rate)
            updated_prem = True

    if not updated_prem:
        return bundle, live_quote_date

    updated = MarketDataBundle(
        adj_close=bundle.adj_close,
        adj_high=bundle.adj_high,
        adj_low=bundle.adj_low,
        raw_open=bundle.raw_open,
        raw_close=bundle.raw_close,
        amount=bundle.amount,
        is_suspended=bundle.is_suspended,
        corporate_actions=bundle.corporate_actions,
        premium_rates=premium_rates.sort_index(),
    )
    return updated, live_quote_date


def _map_zscore_to_display_score(z: float, *, trend_ok: bool, entry_ok: bool) -> float:
    """Map cross-sectional Z-score into intuitive 0..100 display score for front UI."""
    base = 70.0 + 12.0 * max(-2.5, min(2.5, float(z)))
    if not trend_ok:
        base = min(base, 54.0)
    elif not entry_ok:
        base = min(base, 64.0)
    return round(max(10.0, min(98.0, base)), 1)


def _prepare_etf_market_bundle(
    svc: Any,
    etf_cfg: EtfStrategyConfig,
    *,
    all_codes: list[str],
    mode: str,
    auto_sync: bool,
    auto_sync_stale: bool,
    prefetched_quotes: dict[str, RealtimeQuote] | None,
    reference_date: str | None,
    completed_end_date: str,
    now_dt: Any,
    need_live_quotes: bool,
    quote_executor: ThreadPoolExecutor | None,
) -> tuple[MarketDataBundle, int, list[str]]:
    """Sync daily bars if requested, load SQLite bundle, and guard cross-sectional completeness."""
    synced_bars_count = 0
    try:
        if reference_date is None and (
            auto_sync or (mode == "preclose" and auto_sync_stale and prefetched_quotes is None)
        ):
            sync_items = [
                WatchlistItem(code=code, name=code, asset_type=AssetType.ETF)
                for code in all_codes
            ]
            try:
                sync_report = svc.market_data.sync_market_data(
                    sync_items,
                    include_benchmark=False,
                    max_workers=min(8, max(1, len(sync_items))),
                    sync_calendar_online=True,
                    retry_failed=False,
                    end_date=completed_end_date,
                )
                synced_bars_count = sum(int(v or 0) for v in sync_report.counts.values())
                for err_code, err_msg in (sync_report.errors or {}).items():
                    logger.warning("ETF daily bar sync failed for %s: %s", err_code, err_msg)
            except Exception as exc:
                logger.warning("ETF batch daily bar sync failed: %s", exc)
    except Exception:
        if quote_executor is not None:
            quote_executor.shutdown(wait=False)
        raise

    end_dt = str(reference_date)[:10] if reference_date else None
    raw_bundle = load_etf_data_from_sqlite(
        svc.db.db_path,
        codes=all_codes,
        start_date="2020-01-01",
        end_date=end_dt,
    )
    if not raw_bundle.dates:
        if quote_executor is not None and not need_live_quotes:
            quote_executor.shutdown(wait=False)
        raise RuntimeError("本地数据库暂无 ETF 行情数据，请先同步行情。")

    if reference_date is None and (now_dt.hour, now_dt.minute) < (15, 5):
        bundle = _slice_bundle_up_to(raw_bundle, completed_end_date)
    else:
        bundle = raw_bundle

    active_required = [
        c
        for c in list(dict.fromkeys([*etf_cfg.core.active_codes(), *etf_cfg.satellite_pool_codes()]))
        if c in bundle.raw_close.columns
    ]
    incomplete_latest_codes: list[str] = []
    if active_required and len(bundle.dates) > 1:
        latest_raw_date = bundle.dates[-1]
        missing_on_latest = [
            c for c in active_required if pd.isna(bundle.raw_close.at[latest_raw_date, c])
        ]
        if missing_on_latest:
            complete_mask = bundle.raw_close[active_required].notna().all(axis=1)
            complete_dates = [str(d) for d in bundle.raw_close.index[complete_mask]]
            if complete_dates and complete_dates[-1] < latest_raw_date:
                incomplete_latest_codes = missing_on_latest
                bundle = _slice_bundle_up_to(bundle, complete_dates[-1])
                logger.warning(
                    "ETF cross-section incomplete on %s (missing=%s); rolled signal_date back to %s",
                    latest_raw_date,
                    incomplete_latest_codes,
                    complete_dates[-1],
                )

    return bundle, synced_bars_count, incomplete_latest_codes


def _resolve_live_quotes_and_prices(
    svc: Any,
    bundle: MarketDataBundle,
    *,
    all_codes: list[str],
    initial_quote_codes: list[str],
    signal_date: str,
    date_idx: int,
    quotes: dict[str, RealtimeQuote],
    need_live_quotes: bool,
    record_snapshots: bool,
    quote_executor: ThreadPoolExecutor | None,
    quote_future: Future[dict[str, RealtimeQuote]] | None,
) -> tuple[MarketDataBundle, str, dict[str, float], dict[str, float]]:
    """Collect live quotes, overlay intraday QDII premiums, and compute valuation prices."""
    if need_live_quotes:
        try:
            fetched: dict[str, RealtimeQuote] = {}
            if quote_future is not None:
                fetched = quote_future.result() or {}
            extra_codes = [c for c in all_codes if c not in initial_quote_codes]
            if extra_codes:
                extra_items = [
                    WatchlistItem(code=code, name=code, asset_type=AssetType.ETF)
                    for code in extra_codes
                ]
                extra_fetched = svc.market_data.fetch_realtime_quotes(extra_items)
                if extra_fetched:
                    fetched.update(extra_fetched)
            if fetched:
                quotes.update(fetched)
                if record_snapshots:
                    try:
                        svc.market_data.record_intraday_snapshots(quotes, {})
                    except Exception as exc:
                        logger.warning("Failed to record ETF intraday snapshots: %s", exc)
        except Exception as exc:
            logger.info("ETF live quote fetch unavailable (%s); using latest DB bars.", exc)
        finally:
            if quote_executor is not None:
                quote_executor.shutdown(wait=False)
    elif quote_executor is not None:
        quote_executor.shutdown(wait=False)

    bundle, live_quote_date = _overlay_live_premiums_on_bundle(bundle, quotes, signal_date)
    as_of_date = live_quote_date if (live_quote_date and live_quote_date > signal_date) else signal_date

    latest_prices: dict[str, float] = {}
    prev_prices: dict[str, float] = {}
    for code in all_codes:
        ser = (
            bundle.raw_close[code].iloc[: date_idx + 1].dropna()
            if code in bundle.raw_close.columns
            else pd.Series(dtype=float)
        )
        base_px = float(ser.iloc[-1]) if len(ser) >= 1 else 0.0
        base_prev = float(ser.iloc[-2]) if len(ser) >= 2 else base_px
        q = quotes.get(code)
        q_dt = str(q.trade_date)[:10] if (q and q.trade_date) else ""
        if q is not None and float(q.price or 0.0) > 0.0 and q_dt >= signal_date:
            latest_prices[code] = float(q.price)
            prev_prices[code] = (
                base_px
                if (q_dt > signal_date and base_px > 0)
                else (float(q.prev_close) if float(q.prev_close or 0.0) > 0.0 else base_prev)
            )
        elif base_px > 0.0:
            latest_prices[code] = base_px
            prev_prices[code] = base_prev

    return bundle, as_of_date, latest_prices, prev_prices


def _build_etf_order_plans(
    etf_cfg: EtfStrategyConfig,
    *,
    decision: Any,
    effective_targets: dict[str, float],
    is_rebal_day: bool,
    is_catchup_mode: bool,
    pos_map: dict[str, Any],
    cur_weights: dict[str, float],
    latest_prices: dict[str, float],
    quotes: dict[str, RealtimeQuote],
    fees_cfg: Any,
    equity: float,
    avail_cash: float,
    core_set: set[str],
    sat_set: set[str],
    sat_scores: dict[str, float],
    sat_trend_ok: dict[str, bool],
    sat_entry_ok: dict[str, bool],
) -> list[OrderPlan]:
    """Compute lot-aligned sell-first/buy-next OrderPlan rows respecting cash buffer and fees."""
    lot = etf_cfg.portfolio.lot_size
    min_amt = etf_cfg.portfolio.min_trade_amount
    buf = etf_cfg.portfolio.cash_buffer_ratio

    plan_codes = sorted(set(pos_map.keys()) | set(effective_targets.keys())) if is_rebal_day else []
    sell_items: list[tuple[str, int, float, float, float, list[str]]] = []
    buy_items: list[tuple[str, float, float, float, float, list[str]]] = []

    for code in plan_codes:
        pos = pos_map.get(code)
        cur_sh = int(pos.total_shares) if pos else 0
        avail_sh = int(pos.available_shares) if pos else 0
        cur_w = cur_weights.get(code, 0.0)
        tgt_w = float(effective_targets.get(code, 0.0))
        px = latest_prices.get(code, 0.0)
        if px <= 0.0:
            continue

        cur_val = cur_sh * px
        tgt_val = equity * tgt_w * (1.0 - buf)
        delta_val = tgt_val - cur_val

        tags: list[str] = []
        if code in core_set and decision.core_decision.weights.get(code, 0.0) > 0:
            cw = decision.core_decision.weights[code]
            tags.append(f"Core底仓(方差倒数, Core内{cw:.1%}→全账户{tgt_w:.1%})")
        if code in sat_set and decision.satellite_decision.weights.get(code, 0.0) > 0:
            sw = decision.satellite_decision.weights[code]
            tags.append(f"Satellite动量轮动(Sat内{sw:.1%}→全账户{tgt_w:.1%})")
        if not tags and tgt_w > 0:
            tags.append(f"溢价替代路由(目标{tgt_w:.1%})")

        sell_sh = compute_sell_shares(
            cur_sh=cur_sh,
            avail_sh=avail_sh,
            tgt_w=tgt_w,
            delta_val=delta_val,
            px=px,
            lot=lot,
            min_amt=min_amt,
            allow_zero_avail_fallback=True,
        )
        if sell_sh > 0:
            sell_reasons = ["目标权重归零，清仓退出"] if tgt_w <= 1e-8 else [*tags, "超配减仓再平衡"]
            sell_items.append((code, sell_sh, px, cur_w, tgt_w, sell_reasons))
        elif delta_val > min_amt:
            buy_items.append((code, delta_val, px, cur_w, tgt_w, [*tags, "新开仓" if cur_sh == 0 else "低配加仓"]))

    orders: list[OrderPlan] = []
    projected_cash = avail_cash

    for code, sell_sh, px, cur_w, tgt_w, reasons in sell_items:
        pos = pos_map.get(code)
        cur_sh = int(pos.total_shares) if pos else 0
        avail_sh = int(pos.available_shares) if pos else 0
        q = quotes.get(code)
        lim_px = round_etf_price(q.bid1_price) if (q and q.bid1_price and q.bid1_price > 0) else round_etf_price(px)
        gross = round(sell_sh * lim_px, 2)
        fee_bd = calculate_fees(AssetType.ETF, OrderSide.SELL, gross, fees_cfg)
        projected_cash += gross - fee_bd.total_fee
        orders.append(
            OrderPlan(
                code=code,
                name=etf_cfg.instrument_name(code),
                asset_type=AssetType.ETF,
                action=SignalAction.SELL,
                side=OrderSide.SELL,
                score=90.0,
                current_shares=cur_sh,
                available_shares=avail_sh,
                target_shares=max(0, cur_sh - sell_sh),
                delta_shares=-sell_sh,
                ref_price=round_etf_price(px),
                est_gross_amount=gross,
                est_fee=fee_bd.total_fee,
                est_net_cash=round(gross - fee_bd.total_fee, 2),
                current_weight=round(cur_w, 4),
                target_weight=round(tgt_w, 4),
                executable=True,
                reasons=reasons,
                suggested_limit_price=lim_px,
                bid1_price=q.bid1_price if q else None,
                ask1_price=q.ask1_price if q else None,
                spread_bps=q.spread_bps if q else None,
                limit_price_note="待下一交易日开盘自动执行 (open - 4bps)" if is_catchup_mode else "ETF 盘口参考限价",
            )
        )

    buy_items.sort(key=lambda x: x[1], reverse=True)
    for code, delta_val, px, cur_w, tgt_w, reasons in buy_items:
        pos = pos_map.get(code)
        cur_sh = int(pos.total_shares) if pos else 0
        avail_sh = int(pos.available_shares) if pos else 0
        q = quotes.get(code)
        lim_px = round_etf_price(q.ask1_price) if (q and q.ask1_price and q.ask1_price > 0) else round_etf_price(px)
        usable = max(0.0, projected_cash - equity * buf)
        budget = min(delta_val, usable)
        sized = calc_affordable_buy_shares(
            budget=budget,
            fill_px=lim_px,
            lot=lot,
            min_amt=min_amt,
            projected_cash=projected_cash,
            fees_cfg=fees_cfg,
        )
        if sized is None:
            continue
        buy_sh, gross, fee_bd = sized
        projected_cash -= gross + fee_bd.total_fee

        if code in core_set:
            ord_score = round(80.0 + 30.0 * float(decision.core_decision.weights.get(code, 0.0)), 1)
        else:
            ord_score = _map_zscore_to_display_score(
                sat_scores.get(code, 0.0),
                trend_ok=sat_trend_ok.get(code, False),
                entry_ok=sat_entry_ok.get(code, False),
            )

        orders.append(
            OrderPlan(
                code=code,
                name=etf_cfg.instrument_name(code),
                asset_type=AssetType.ETF,
                action=SignalAction.BUY,
                side=OrderSide.BUY,
                score=ord_score,
                current_shares=cur_sh,
                available_shares=avail_sh,
                target_shares=cur_sh + buy_sh,
                delta_shares=buy_sh,
                ref_price=round_etf_price(px),
                est_gross_amount=gross,
                est_fee=fee_bd.total_fee,
                est_net_cash=round(-(gross + fee_bd.total_fee), 2),
                current_weight=round(cur_w, 4),
                target_weight=round(tgt_w, 4),
                executable=True,
                reasons=reasons,
                suggested_limit_price=lim_px,
                bid1_price=q.bid1_price if q else None,
                ask1_price=q.ask1_price if q else None,
                spread_bps=q.spread_bps if q else None,
                limit_price_note="待下一交易日开盘自动执行 (open + 4bps)" if is_catchup_mode else "ETF 盘口参考限价",
            )
        )

    return orders


def _build_etf_signal_results(
    etf_cfg: EtfStrategyConfig,
    bundle: MarketDataBundle,
    *,
    decision: Any,
    display_codes: list[str],
    orders: list[OrderPlan],
    pos_map: dict[str, Any],
    latest_prices: dict[str, float],
    prev_prices: dict[str, float],
    signal_date: str,
    as_of_date: str,
    date_idx: int,
    mode: str,
    is_intraday_preview: bool,
    core_set: set[str],
    sat_set: set[str],
    core_vols: dict[str, float],
    sat_scores: dict[str, float],
    sat_trend_ok: dict[str, bool],
    sat_entry_ok: dict[str, bool],
) -> list[SignalResult]:
    """Build sorted SignalResult entries for Core, Satellite, and held ETFs."""
    order_side_map = {o.code: o.side for o in orders if o.side is not None}
    signals: list[SignalResult] = []

    for code in display_codes:
        px = latest_prices.get(code, 0.0)
        if px <= 0.0:
            continue
        prev_px = prev_prices.get(code, px)
        chg_pct = (px / prev_px - 1.0) if prev_px > 0 else 0.0
        ser_ac = bundle.adj_close[code].iloc[: date_idx + 1].dropna() if code in bundle.adj_close.columns else pd.Series(dtype=float)
        ser_amt = bundle.amount[code].iloc[: date_idx + 1].dropna() if code in bundle.amount.columns else pd.Series(dtype=float)
        atr_val = (
            atr_pct(
                bundle.adj_high[code].iloc[: date_idx + 1],
                bundle.adj_low[code].iloc[: date_idx + 1],
                bundle.adj_close[code].iloc[: date_idx + 1],
                window=20,
            )
            if code in bundle.adj_close.columns
            else None
        )
        prem = bundle.latest_premium_rate(signal_date, code)
        adv20 = float(ser_amt.iloc[-20:].mean()) if len(ser_amt) >= 1 else 0.0

        reasons: list[str] = []
        warnings: list[str] = []
        block_reasons: list[str] = []
        comp_scores: dict[str, float] = {}
        comp_labels: dict[str, str] = {}
        tgt_w = float(decision.target_weights.get(code, 0.0))
        engine_code = 1.0 if code in core_set else (2.0 if code in sat_set else 3.0)
        metrics: dict[str, float] = {
            "adv20_yi": round(adv20 / 1e8, 2),
            "target_weight_pct": round(tgt_w * 100.0, 2),
            "engine_code": engine_code,
        }

        if code in core_set:
            cw = float(decision.core_decision.weights.get(code, 0.0))
            v60 = core_vols.get(code, 0.0)
            score_val = round(80.0 + 30.0 * cw, 1)
            comp_scores["core_inv_var"] = score_val
            comp_labels["core_inv_var"] = "Core方差倒数定权"
            metrics["core_weight_pct"] = round(cw * 100.0, 2)
            metrics["core_alloc_pct"] = round(float(decision.core_alloc) * 100.0, 2)
            metrics["vol_60d_pct"] = round(v60 * 100.0, 2)
            metrics["max_asset_weight_pct"] = round(float(etf_cfg.core.max_asset_weight or 1.0) * 100.0, 1)
            metrics["max_account_weight_pct"] = round(
                float(decision.core_alloc) * float(etf_cfg.core.max_asset_weight or 1.0) * 100.0,
                1,
            )
            reasons.append(f"Core底仓: 60日年化波动 {v60:.1%}，Core内权重 {cw:.1%}（全账户目标 {tgt_w:.1%}）")
            if cw >= (etf_cfg.core.max_asset_weight or 1.0) - 1e-4:
                reasons.append(f"触发单资产上限护栏 ({etf_cfg.core.max_asset_weight:.0%})")
            can_buy = True
        else:
            raw_m = momentum_score(ser_ac, etf_cfg.satellite.score_method, etf_cfg.satellite.lookback_days) if len(ser_ac) > 20 else None
            vf = (
                volume_price_flow_factor(ser_ac, ser_amt, window=etf_cfg.satellite.lookback_days, mode=etf_cfg.satellite.volume_factor)
                if len(ser_ac) > 22
                else None
            )
            ma_win = int(etf_cfg.satellite.ma_window)
            ma_val = float(ser_ac.iloc[-ma_win:].mean()) if len(ser_ac) >= ma_win else 0.0
            below_ma = bool(ma_val > 0 and len(ser_ac) > 0 and float(ser_ac.iloc[-1]) <= ma_val)
            neg_slope = bool(raw_m is not None and raw_m <= 0)
            vp = volatility_percentile(ser_ac, vol_window=etf_cfg.satellite.vol_window) if len(ser_ac) > 60 else None
            t_ok = sat_trend_ok.get(code, False)
            e_ok = sat_entry_ok.get(code, False)
            z_sc = sat_scores.get(code, 0.0)
            score_val = _map_zscore_to_display_score(z_sc, trend_ok=t_ok, entry_ok=e_ok)

            comp_scores["momentum_slope_r2"] = round(50.0 + 20.0 * max(-2.0, min(2.0, float(raw_m or 0.0))), 1)
            comp_scores["volume_price"] = round(50.0 + 15.0 * max(-2.0, min(2.0, float(vf or 0.0))), 1)
            comp_scores["vol_brake"] = round((1.0 - float(vp or 0.5)) * 100.0, 1)
            comp_labels["momentum_slope_r2"] = "20日斜率×R²"
            comp_labels["volume_price"] = "量价协同"
            comp_labels["vol_brake"] = "低波安全度"

            if raw_m is not None:
                metrics["slope_r2_20d"] = round(float(raw_m), 4)
            if vp is not None:
                metrics["vol_percentile_pct"] = round(float(vp) * 100.0, 1)
            metrics["sat_zscore"] = round(float(z_sc), 3)
            metrics["sat_trend_ok"] = 1.0 if t_ok else 0.0
            metrics["sat_ma_window"] = float(ma_win)
            metrics["sat_top_k"] = float(etf_cfg.satellite.top_k)
            metrics["sat_below_ma"] = 1.0 if below_ma else 0.0
            metrics["sat_neg_slope"] = 1.0 if neg_slope else 0.0

            if tgt_w > 0:
                reasons.append(f"Satellite入选 Top {etf_cfg.satellite.top_k} (综合Z={z_sc:+.2f}, 全账户目标 {tgt_w:.1%})")
            else:
                reasons.append(f"Satellite综合Z={z_sc:+.2f} | 20日斜率×R²={raw_m or 0.0:+.3f}")
            if not t_ok:
                if neg_slope and raw_m is not None:
                    block_reasons.append(f"20日动量斜率×R² <= 0 ({raw_m:+.3f})")
                if below_ma:
                    block_reasons.append(f"收盘价低于 MA{ma_win} 趋势线")
            elif not e_ok:
                if vp is not None and etf_cfg.satellite.vol_percentile_cap is not None and vp > etf_cfg.satellite.vol_percentile_cap:
                    block_reasons.append(f"波动率历史分位 {vp:.1%} > {etf_cfg.satellite.vol_percentile_cap:.0%} 过热刹车")
                if adv20 < etf_cfg.satellite.min_adv20_live:
                    block_reasons.append(f"20日均额 {adv20/1e8:.2f}亿 < 1.0亿")
            can_buy = e_ok

        metrics["max_premium_rate_pct"] = round(float(etf_cfg.portfolio.max_premium_rate) * 100.0, 2)
        if prem is not None:
            metrics["premium_rate_pct"] = round(prem * 100.0, 2)
            if prem > etf_cfg.portfolio.max_premium_rate:
                warnings.append(f"QDII溢价 {prem:.2%} > {etf_cfg.portfolio.max_premium_rate:.0%} 拦截线")

        if order_side_map.get(code) == OrderSide.BUY:
            sig_action = SignalAction.BUY
        elif order_side_map.get(code) == OrderSide.SELL:
            sig_action = SignalAction.SELL
        elif code in pos_map or tgt_w > 0:
            sig_action = SignalAction.HOLD
        else:
            sig_action = SignalAction.WAIT

        signals.append(
            SignalResult(
                code=code,
                name=etf_cfg.instrument_name(code),
                asset_type=AssetType.ETF,
                trade_date=as_of_date,
                mode=mode,
                price=round_etf_price(px),
                prev_close=round_etf_price(prev_px),
                change_pct=round(chg_pct, 4),
                action=sig_action,
                score=score_val,
                breakdown=FactorBreakdown(
                    total_score=score_val,
                    component_scores=comp_scores,
                    component_labels=comp_labels,
                    raw_signal=float(sat_scores.get(code, decision.core_decision.weights.get(code, 0.0))),
                    reasons=reasons,
                    metrics=metrics,
                ),
                risk=RiskEvaluation(
                    pretrade_blocked=bool(block_reasons),
                    can_buy_today=can_buy,
                    can_sell_today=True,
                    block_reasons=block_reasons,
                    warnings=warnings,
                ),
                atr_raw=round(float(atr_val or 0.0) * px, 4),
                use_market_regime=False,
                benchmark_code=etf_cfg.meta.benchmark_code,
                scoring_mode="etf_rotation",
                etf_premium_rate=prem,
                is_intraday_preview=is_intraday_preview,
            )
        )

    signals.sort(key=lambda s: (-s.score, s.code))
    return signals


def _format_pct_compact(ratio: float) -> str:
    return f"{ratio * 100.0:.1f}".rstrip("0").rstrip(".") + "%"


def _format_dual_engine_regime_summary(
    core_alloc: float,
    sat_alloc: float,
    sat_invested: float,
) -> tuple[MarketRegime, str]:
    core_text = _format_pct_compact(core_alloc)
    sat_text = _format_pct_compact(sat_alloc)
    if sat_invested >= 0.99:
        return MarketRegime.BULL, f"Core {core_text} 底仓 + Satellite {sat_text} 满配"
    if sat_invested > 0.01:
        pos_text = _format_pct_compact(sat_alloc * sat_invested)
        return MarketRegime.NEUTRAL, f"Core {core_text} 底仓 + Satellite {pos_text} 仓位"
    return MarketRegime.BEAR, f"Core {core_text} 底仓 + Satellite {sat_text} 空仓避险"


def _build_etf_regime_and_notes(
    etf_cfg: EtfStrategyConfig,
    bundle: MarketDataBundle,
    *,
    decision: Any,
    signal_date: str,
    as_of_date: str,
    date_idx: int,
    synced_bars_count: int,
    is_rebal_day: bool,
    force_rebalance: bool,
    is_initial_build: bool,
    is_core_sched: bool,
    is_sat_sched: bool,
    has_premium_rotate: bool,
    catchup_res: Any,
    incomplete_latest_codes: list[str],
) -> tuple[RegimeStatus, list[str]]:
    """Build RegimeStatus summary and human-readable operator notes."""
    total_target_exp = round(sum(decision.target_weights.values()), 4)
    sat_invested = sum(decision.satellite_decision.weights.values())
    bench_code = etf_cfg.meta.benchmark_code
    bench_ser = bundle.adj_close[bench_code].iloc[: date_idx + 1].dropna() if bench_code in bundle.adj_close.columns else pd.Series(dtype=float)
    b_close = float(bench_ser.iloc[-1]) if len(bench_ser) >= 1 else 0.0
    b_ma20 = float(bench_ser.iloc[-20:].mean()) if len(bench_ser) >= 20 else b_close
    b_ma60 = float(bench_ser.iloc[-60:].mean()) if len(bench_ser) >= 60 else b_close
    b_ret10 = (b_close / float(bench_ser.iloc[-11]) - 1.0) if len(bench_ser) >= 11 else 0.0
    b_ret20 = (b_close / float(bench_ser.iloc[-21]) - 1.0) if len(bench_ser) >= 21 else 0.0

    mkt_regime, regime_text = _format_dual_engine_regime_summary(
        float(decision.core_alloc),
        float(decision.satellite_alloc),
        float(sat_invested),
    )

    regime = RegimeStatus(
        trade_date=signal_date,
        benchmark_code=bench_code,
        regime=mkt_regime,
        close=round(b_close, 4),
        ma20=round(b_ma20, 4),
        ma60=round(b_ma60, 4),
        ret_10d=round(b_ret10, 4),
        ret_20d=round(b_ret20, 4),
        max_total_exposure=total_target_exp,
        buy_threshold=65.0,
        summary=regime_text,
        is_rebalance_day=is_rebal_day,
    )

    notes: list[str] = [
        f"ETF 轮动独立引擎 {etf_cfg.meta.engine_version} (v{etf_cfg.meta.version}，next_open 口径)：信号基准日 {signal_date}，执行/估值日 {as_of_date}（本次同步 {synced_bars_count} 条日线）。",
        f"当前目标总仓位 {total_target_exp:.1%}（Core {sum(decision.core_decision.weights.values()) * decision.core_alloc:.1%} + Satellite {sat_invested * decision.satellite_alloc:.1%}）。",
    ]
    if catchup_res is not None and catchup_res.days_replayed > 0:
        notes.append(
            f"本次自动追平 {catchup_res.days_replayed} 个交易日（{catchup_res.from_date} ~ {catchup_res.to_date}），按真实开盘价自动执行 {catchup_res.trades_executed} 笔成交（卖 {catchup_res.sell_count} / 买 {catchup_res.buy_count}）。"
        )
    if force_rebalance:
        notes.append("本次为手动触发「强制重算调仓」，已按最新收盘与目标权重生成调仓单。")
    elif is_initial_build:
        notes.append("当前空仓，已生成首期建仓建议单（可于次交易日开盘执行）。")
    else:
        if is_core_sched:
            notes.append("信号基准日为 Core 月末调仓日，已触发底仓方差倒数再平衡。")
        if is_sat_sched:
            notes.append("信号基准日为 Satellite 周五调仓日，已触发周频动量轮动（次交易日开盘执行）。")
        if has_premium_rotate:
            notes.append("已持仓 QDII 实时溢价超过 8%，已触发主动高溢价轮换保护。")
        if not is_rebal_day:
            notes.append("当前为非调仓观察日（遵循 Core 月末 / Satellite 周五防抖），仅更新净值、浮盈亏、排名与 QDII 溢价监控。")
    if incomplete_latest_codes:
        notes.append(
            f"数据完整性保护：{','.join(incomplete_latest_codes)} 缺失最新一日日线（可能因复权脏批次被拦截），信号已安全回退至完整交易日 {signal_date}，避免误杀标的。"
        )
    for ev in decision.premium_events:
        notes.append(f"QDII溢价保护：{ev}")

    return regime, notes


def _persist_etf_report(
    svc: Any,
    report: DecisionReport,
    *,
    account: str,
    mode: str,
    resolved_profile: str,
    as_of_date: str,
    eff_release_id: int,
    save_report: bool,
    update_nav: bool,
    latest_prices: dict[str, float],
    orders: list[OrderPlan],
) -> DecisionReport:
    """Persist DecisionReport, NAV snapshot (in review mode), and preclose order confirmations."""
    if not save_report:
        return report
    if mode == "review":
        with svc.db.transaction():
            svc.ledger.refresh_t_plus_1(account, as_of_date)
            if update_nav and latest_prices:
                svc.ledger.record_nav_snapshot(account, as_of_date, latest_prices)
            committed_fp = svc.compute_decision_fingerprint(account, resolved_profile, as_of_date=as_of_date)
            if committed_fp != report.state_fingerprint:
                report = report.model_copy(update={"state_fingerprint": committed_fp})
            svc.db.save_signal_report(
                account,
                as_of_date,
                mode,
                report.model_dump(),
                profile_name=resolved_profile,
                release_id=eff_release_id,
            )
    else:
        with svc.db.transaction():
            svc.db.save_signal_report(
                account,
                as_of_date,
                mode,
                report.model_dump(),
                profile_name=resolved_profile,
                release_id=eff_release_id,
            )
            if mode == "preclose":
                svc._sync_preclose_order_confirmations(
                    account=account,
                    trade_date=as_of_date,
                    release_id=eff_release_id,
                    orders=orders,
                )
    return report


def generate_etf_rotation_decision(
    svc: Any,
    *,
    account: str = "paper",
    mode: str = "review",
    profile_name: str | None = None,
    save_report: bool = True,
    update_nav: bool = True,
    notify: bool = False,
    auto_sync: bool = False,
    auto_sync_stale: bool = True,
    prefetched_quotes: dict[str, RealtimeQuote] | None = None,
    record_snapshots: bool = True,
    reference_date: str | None = None,
    force_data_gate: bool = False,
    force_rebalance: bool = False,
    progress_cb: Any = None,
) -> DecisionReport:
    """Run independent etf_quant v1.6.0-aggressive engine (next_open / catch-up) and return DecisionReport."""
    del notify, force_data_gate
    t0 = time.perf_counter()

    etf_cfg: EtfStrategyConfig = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
    )
    resolved_profile = profile_name or "aggressive"
    now_dt = now_cn()
    acct_row = svc.db.get_account(account) or {}
    is_catchup_mode = str(acct_row.get("auto_fill_mode") or "manual").strip().lower() == "next_open_catchup"

    if (now_dt.hour, now_dt.minute) >= (15, 5):
        completed_end_date = today_cn_str()
    else:
        completed_end_date = (now_dt.date() - timedelta(days=1)).isoformat()

    held_positions = svc.db.list_positions(account)
    held_codes = [p.code for p in held_positions if int(p.total_shares) > 0]
    all_codes = list(dict.fromkeys([*etf_cfg.all_required_codes(), *held_codes]))

    quotes: dict[str, RealtimeQuote] = dict(prefetched_quotes or {})
    need_live_quotes = (
        mode == "preclose" and not quotes and auto_sync_stale and reference_date is None
    )
    initial_quote_codes = list(all_codes)
    quote_executor: ThreadPoolExecutor | None = None
    quote_future: Future[dict[str, RealtimeQuote]] | None = None
    if need_live_quotes and initial_quote_codes:
        initial_quote_items = [
            WatchlistItem(code=code, name=code, asset_type=AssetType.ETF)
            for code in initial_quote_codes
        ]
        quote_executor = ThreadPoolExecutor(max_workers=1)
        quote_future = quote_executor.submit(svc.market_data.fetch_realtime_quotes, initial_quote_items)

    bundle, synced_bars_count, incomplete_latest_codes = _prepare_etf_market_bundle(
        svc,
        etf_cfg,
        all_codes=all_codes,
        mode=mode,
        auto_sync=auto_sync,
        auto_sync_stale=auto_sync_stale,
        prefetched_quotes=prefetched_quotes,
        reference_date=reference_date,
        completed_end_date=completed_end_date,
        now_dt=now_dt,
        need_live_quotes=need_live_quotes,
        quote_executor=quote_executor,
    )

    signal_date = bundle.dates[-1]
    date_idx = len(bundle.dates) - 1

    if auto_sync_stale and reference_date is None and hasattr(svc.db, "get_meta"):
        try:
            from datetime import date as _date

            last_ca_sync = str(svc.db.get_meta("etf_ca_last_synced") or "").strip()
            today_str = now_dt.strftime("%Y-%m-%d")
            need_ca_sync = True
            if last_ca_sync:
                try:
                    delta_days = (_date.fromisoformat(today_str) - _date.fromisoformat(last_ca_sync[:10])).days
                    need_ca_sync = delta_days >= 7
                except ValueError:
                    need_ca_sync = True
            if need_ca_sync:
                from astock_quant.data.corporate_actions import sync_etf_corporate_actions_to_db

                sync_etf_corporate_actions_to_db(svc.db, all_codes)
                svc.db.set_meta("etf_ca_last_synced", today_str)
        except Exception as exc:
            logger.debug("Periodic 7-day ETF corporate action refresh skipped: %s", exc)

    catchup_res = None
    pending_next_plan: dict[str, Any] | None = None
    if is_catchup_mode and mode in ("preclose", "review") and save_report and reference_date is None:
        from astock_quant.services.etf_catchup_runner import run_etf_catchup

        catchup_res = run_etf_catchup(
            svc,
            account=account,
            etf_cfg=etf_cfg,
            bundle=bundle,
            incomplete_codes=incomplete_latest_codes,
            progress_cb=progress_cb,
            trigger_mode=mode,
        )
        pending_next_plan = catchup_res.pending_next_open
        held_positions = svc.db.list_positions(account)
        held_codes = [p.code for p in held_positions if int(p.total_shares) > 0]
        all_codes = list(dict.fromkeys([*etf_cfg.all_required_codes(), *held_codes]))
    elif is_catchup_mode:
        from astock_quant.services.etf_catchup_runner import get_catchup_pending_plan

        pending_next_plan = get_catchup_pending_plan(svc.db, account)

    bundle, as_of_date, latest_prices, prev_prices = _resolve_live_quotes_and_prices(
        svc,
        bundle,
        all_codes=all_codes,
        initial_quote_codes=initial_quote_codes,
        signal_date=signal_date,
        date_idx=date_idx,
        quotes=quotes,
        need_live_quotes=need_live_quotes,
        record_snapshots=record_snapshots,
        quote_executor=quote_executor,
        quote_future=quote_future,
    )

    is_intraday_preview = False
    if save_report:
        try:
            with svc.db.transaction():
                svc.ledger.refresh_t_plus_1(account, as_of_date)
        except Exception as exc:
            logger.warning("ETF T+1 refresh skipped: %s", exc)

    summary = svc._compute_in_memory_summary(account, as_of_date, latest_prices)
    pos_map = {p.code: p for p in summary.positions if int(p.total_shares) > 0}
    cur_weights: dict[str, float] = {}
    if summary.total_equity > 0:
        for code, pos in pos_map.items():
            px = latest_prices.get(code, float(pos.last_price or pos.avg_cost or 0.0))
            if px > 0:
                cur_weights[code] = (int(pos.total_shares) * px) / float(summary.total_equity)

    peak_unit_nav = max(svc.db.get_nav_peak_unit_nav(account), float(summary.unit_nav), 1.0)
    cur_dd = max(0.0, (peak_unit_nav - float(summary.unit_nav)) / peak_unit_nav) if peak_unit_nav > 0 else 0.0

    is_initial_build = len(pos_map) == 0
    is_sat_sched = _is_week_rebalance_day(bundle.dates, date_idx, etf_cfg.satellite.rebalance_weekday)
    is_core_sched = _is_period_end(bundle.dates, date_idx, etf_cfg.core.rebalance_freq)

    combiner = create_warmed_combiner(etf_cfg, bundle, date_idx)
    decision = combiner.step(
        bundle,
        date_idx=date_idx,
        current_weights=cur_weights,
        current_drawdown=cur_dd,
        force=bool(force_rebalance or is_initial_build),
        live_mode=True,
        current_equity=float(summary.total_equity),
    )
    has_premium_rotate = any(ev.startswith("premium_rotate_holding(") for ev in decision.premium_events)
    if is_catchup_mode and not force_rebalance:
        effective_targets: dict[str, float] = (
            {str(k): float(v) for k, v in (pending_next_plan.get("target_weights") or {}).items()}
            if pending_next_plan
            else {}
        )
        is_rebal_day = bool(pending_next_plan)
    else:
        effective_targets = dict(decision.target_weights)
        is_rebal_day = bool(force_rebalance or is_initial_build or is_sat_sched or is_core_sched or has_premium_rotate)

    core_codes = list(etf_cfg.core.active_codes())
    sat_codes = list(etf_cfg.satellite_pool_codes())
    core_set = set(core_codes)
    sat_set = set(sat_codes)

    sat_scores, sat_trend_ok, sat_entry_ok, _sat_vols = combiner.sat_engine._evaluate_pool(
        bundle,
        date_idx,
        min_adv20=etf_cfg.satellite.min_adv20_live,
    )
    core_vols: dict[str, float] = {}
    for c in core_codes:
        if c in bundle.adj_close.columns:
            v = annualized_volatility(bundle.adj_close[c].iloc[: date_idx + 1], etf_cfg.core.vol_window)
            if v is not None:
                core_vols[c] = v

    equity = float(summary.total_equity)
    orders = _build_etf_order_plans(
        etf_cfg,
        decision=decision,
        effective_targets=effective_targets,
        is_rebal_day=is_rebal_day,
        is_catchup_mode=is_catchup_mode,
        pos_map=pos_map,
        cur_weights=cur_weights,
        latest_prices=latest_prices,
        quotes=quotes,
        fees_cfg=svc.ledger.get_account_fees(account),
        equity=equity,
        avail_cash=float(summary.cash),
        core_set=core_set,
        sat_set=sat_set,
        sat_scores=sat_scores,
        sat_trend_ok=sat_trend_ok,
        sat_entry_ok=sat_entry_ok,
    )

    display_codes = list(dict.fromkeys([*core_codes, *sat_codes, *held_codes]))
    signals = _build_etf_signal_results(
        etf_cfg,
        bundle,
        decision=decision,
        display_codes=display_codes,
        orders=orders,
        pos_map=pos_map,
        latest_prices=latest_prices,
        prev_prices=prev_prices,
        signal_date=signal_date,
        as_of_date=as_of_date,
        date_idx=date_idx,
        mode=mode,
        is_intraday_preview=is_intraday_preview,
        core_set=core_set,
        sat_set=sat_set,
        core_vols=core_vols,
        sat_scores=sat_scores,
        sat_trend_ok=sat_trend_ok,
        sat_entry_ok=sat_entry_ok,
    )

    regime, notes = _build_etf_regime_and_notes(
        etf_cfg,
        bundle,
        decision=decision,
        signal_date=signal_date,
        as_of_date=as_of_date,
        date_idx=date_idx,
        synced_bars_count=synced_bars_count,
        is_rebal_day=is_rebal_day,
        force_rebalance=force_rebalance,
        is_initial_build=is_initial_build,
        is_core_sched=is_core_sched,
        is_sat_sched=is_sat_sched,
        has_premium_rotate=has_premium_rotate,
        catchup_res=catchup_res,
        incomplete_latest_codes=incomplete_latest_codes,
    )

    dd_guard = DrawdownGuardState(
        active_level="NORMAL",
        peak_equity=max(round(peak_unit_nav * max(float(summary.total_shares), float(summary.initial_capital)), 2), equity),
        current_equity=equity,
        current_drawdown=round(cur_dd, 4),
        peak_unit_nav=round(peak_unit_nav, 6),
        current_unit_nav=round(float(summary.unit_nav), 6),
        base_profile=resolved_profile,
        effective_profile=resolved_profile,
        halt_new_buys=False,
    )
    filter_funnel = {
        "enabled_total": len(display_codes),
        "has_bars": len(signals),
        "after_pretrade_gate": sum(1 for s in signals if not s.risk.pretrade_blocked),
        "scored_positive": sum(1 for s in signals if s.score >= 65.0),
        "buy_candidates": sum(1 for s in signals if s.action == SignalAction.BUY),
        "actionable_orders": sum(1 for o in orders if o.executable and o.delta_shares != 0),
    }

    state_fp = svc.compute_decision_fingerprint(account, resolved_profile, as_of_date=as_of_date)
    eff_release_id = int(svc.release_id or 0)
    pending_cas: list[Any] = []
    if not is_catchup_mode and hasattr(svc, "list_pending_corporate_actions"):
        try:
            from astock_quant.data.corporate_actions import AUTHORITATIVE_CA_SOURCES

            raw_pending = svc.list_pending_corporate_actions(account, as_of_date=as_of_date)
            pending_cas = [
                a for a in raw_pending if str(getattr(a, "source", "") or "").lower() in AUTHORITATIVE_CA_SOURCES
            ]
        except Exception:
            pending_cas = []

    report = DecisionReport(
        account=account,
        mode=mode,
        profile_name=resolved_profile,
        state_fingerprint=state_fp,
        release_id=svc.release_id,
        version_tag=svc.release_version_tag or f"v{etf_cfg.meta.version}",
        content_hash=svc.release_content_hash,
        as_of_date=as_of_date,
        generated_at=now_cn_iso(),
        is_intraday_preview=is_intraday_preview,
        regime=regime,
        style_regimes={},
        drawdown_guard=dd_guard,
        pending_corporate_actions=pending_cas,
        summary=summary,
        signals=signals,
        orders=orders,
        portfolio_risk=None,
        conditional_orders=[],
        active_cooldowns=[],
        review_delta=None,
        daily_pnl=None,
        is_rebalance_day=is_rebal_day,
        filter_funnel=filter_funnel,
        notes=notes,
    )
    report = _persist_etf_report(
        svc,
        report,
        account=account,
        mode=mode,
        resolved_profile=resolved_profile,
        as_of_date=as_of_date,
        eff_release_id=eff_release_id,
        save_report=save_report,
        update_nav=update_nav,
        latest_prices=latest_prices,
        orders=orders,
    )

    logger.info(
        "generate_etf_rotation_decision[%s/%s] %s finished in %.1fms (orders=%d, signals=%d)",
        account,
        mode,
        as_of_date,
        (time.perf_counter() - t0) * 1000.0,
        len(orders),
        len(signals),
    )
    return report


def diagnose_etf_rotation_symbol(
    svc: Any,
    code: str,
    *,
    account: str = "paper",
) -> SignalResult | None:
    """Compute read-only ETF dual-engine SignalResult for a single symbol without stock stop-loss triggers."""
    from astock_quant.data.symbol import normalize_code

    norm_code = normalize_code(code)
    etf_cfg: EtfStrategyConfig = build_etf_config_from_app_config(
        svc.config,
        db_path=str(svc.db.db_path),
    )
    now_dt = now_cn()
    if (now_dt.hour, now_dt.minute) >= (15, 5):
        completed_end_date = today_cn_str()
    else:
        completed_end_date = (now_dt.date() - timedelta(days=1)).isoformat()

    held_positions = svc.db.list_positions(account)
    held_codes = [p.code for p in held_positions if int(p.total_shares) > 0]
    all_codes = list(dict.fromkeys([*etf_cfg.all_required_codes(), *held_codes, norm_code]))

    bundle, _, _ = _prepare_etf_market_bundle(
        svc,
        etf_cfg,
        all_codes=all_codes,
        mode="review",
        auto_sync=False,
        auto_sync_stale=False,
        prefetched_quotes=None,
        reference_date=None,
        completed_end_date=completed_end_date,
        now_dt=now_dt,
        need_live_quotes=False,
        quote_executor=None,
    )
    if not bundle.dates:
        return None
    signal_date = bundle.dates[-1]
    date_idx = len(bundle.dates) - 1
    bundle, as_of_date, latest_prices, prev_prices = _resolve_live_quotes_and_prices(
        svc,
        bundle,
        all_codes=all_codes,
        initial_quote_codes=[],
        signal_date=signal_date,
        date_idx=date_idx,
        quotes={},
        need_live_quotes=False,
        record_snapshots=False,
        quote_executor=None,
        quote_future=None,
    )
    if norm_code not in latest_prices or latest_prices[norm_code] <= 0.0:
        return None

    summary = svc._compute_in_memory_summary(account, as_of_date, latest_prices)
    pos_map = {p.code: p for p in summary.positions if int(p.total_shares) > 0}
    cur_weights: dict[str, float] = {}
    if summary.total_equity > 0:
        for c, pos in pos_map.items():
            px = latest_prices.get(c, float(pos.last_price or pos.avg_cost or 0.0))
            if px > 0:
                cur_weights[c] = (int(pos.total_shares) * px) / float(summary.total_equity)

    peak_unit_nav = max(svc.db.get_nav_peak_unit_nav(account), float(summary.unit_nav), 1.0)
    cur_dd = max(0.0, (peak_unit_nav - float(summary.unit_nav)) / peak_unit_nav) if peak_unit_nav > 0 else 0.0

    combiner = create_warmed_combiner(etf_cfg, bundle, date_idx)
    decision = combiner.step(
        bundle,
        date_idx=date_idx,
        current_weights=cur_weights,
        current_drawdown=cur_dd,
        force=len(pos_map) == 0,
        live_mode=True,
        current_equity=float(summary.total_equity),
    )
    core_codes = list(etf_cfg.core.active_codes())
    sat_codes = list(etf_cfg.satellite_pool_codes())
    core_set = set(core_codes)
    sat_set = set(sat_codes)

    sat_scores, sat_trend_ok, sat_entry_ok, _ = combiner.sat_engine._evaluate_pool(
        bundle,
        date_idx,
        min_adv20=etf_cfg.satellite.min_adv20_live,
    )
    core_vols: dict[str, float] = {}
    for c in core_codes:
        if c in bundle.adj_close.columns:
            v = annualized_volatility(bundle.adj_close[c].iloc[: date_idx + 1], etf_cfg.core.vol_window)
            if v is not None:
                core_vols[c] = v

    signals = _build_etf_signal_results(
        etf_cfg,
        bundle,
        decision=decision,
        display_codes=[norm_code],
        orders=[],
        pos_map=pos_map,
        latest_prices=latest_prices,
        prev_prices=prev_prices,
        signal_date=signal_date,
        as_of_date=as_of_date,
        date_idx=date_idx,
        mode="review",
        is_intraday_preview=False,
        core_set=core_set,
        sat_set=sat_set,
        core_vols=core_vols,
        sat_scores=sat_scores,
        sat_trend_ok=sat_trend_ok,
        sat_entry_ok=sat_entry_ok,
    )
    return signals[0] if signals else None
