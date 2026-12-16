"""按需一键追平（Lazy Catch-Up）ETF 自动模拟盘引擎（next_open 真实开盘价自动成交）。"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np
import pandas as pd

from astock_quant.core.time_utils import now_cn_iso
from astock_quant.data.corporate_actions import AUTHORITATIVE_CA_SOURCES
from astock_quant.models import AssetType, OrderSide
from astock_quant.services.etf_execution_helpers import (
    calc_affordable_buy_shares,
    compute_sell_shares,
    create_warmed_combiner,
    round_etf_price,
)
from etf_quant.config import EtfStrategyConfig
from etf_quant.data import MarketDataBundle
from etf_quant.engines import DualEngineCombiner, _is_period_end, _is_week_rebalance_day

logger = logging.getLogger(__name__)


def _meta_key_last_settled(account: str) -> str:
    return f"etf_catchup_last_settled:{account}"


def _meta_key_pending_plan(account: str) -> str:
    return f"etf_catchup_pending_plan:{account}"


def _meta_key_last_summary(account: str) -> str:
    return f"etf_catchup_last_summary:{account}"


def _load_json_meta(db: Any, key: str) -> dict[str, Any] | None:
    raw = db.get_meta(key)
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def get_catchup_last_settled(db: Any, account: str) -> str | None:
    val = db.get_meta(_meta_key_last_settled(account))
    return str(val).strip() if val and str(val).strip() else None


def get_catchup_pending_plan(db: Any, account: str) -> dict[str, Any] | None:
    return _load_json_meta(db, _meta_key_pending_plan(account))


def get_catchup_last_summary(db: Any, account: str) -> dict[str, Any] | None:
    return _load_json_meta(db, _meta_key_last_summary(account))


def clear_etf_catchup_state(db: Any, account: str) -> None:
    """Clear all catch-up checkpoints for an account (used on account reset)."""
    with db.transaction():
        db.set_meta(_meta_key_last_settled(account), "")
        db.set_meta(_meta_key_pending_plan(account), "")
        db.set_meta(_meta_key_last_summary(account), "")


@dataclass
class CatchupRunResult:
    from_date: str | None
    to_date: str
    last_settled_date: str
    days_replayed: int
    trades_executed: int
    buy_count: int
    sell_count: int
    executed_trades: list[dict[str, Any]] = field(default_factory=list)
    applied_corporate_actions: list[dict[str, Any]] = field(default_factory=list)
    skipped_orders: list[dict[str, Any]] = field(default_factory=list)
    pending_next_open: dict[str, Any] | None = None
    incomplete_codes: list[str] = field(default_factory=list)
    ran_at: str = field(default_factory=now_cn_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ran_at": self.ran_at,
            "from_date": self.from_date,
            "to_date": self.to_date,
            "last_settled_date": self.last_settled_date,
            "days_replayed": self.days_replayed,
            "trades_executed": self.trades_executed,
            "buy_count": self.buy_count,
            "sell_count": self.sell_count,
            "applied_corporate_actions": self.applied_corporate_actions,
            "skipped_orders": self.skipped_orders,
            "executed_trades": self.executed_trades,
            "pending_next_open": self.pending_next_open,
            "incomplete_codes": self.incomplete_codes,
        }


@dataclass(frozen=True)
class TradableOpenSnapshot:
    """Bundled open-bar tradability state for one trading day (replaces 3-dict clump)."""

    tradable_prices: dict[str, float]
    blocked_reasons: dict[str, str]
    limit_locked: dict[str, tuple[bool, bool]]


def _extract_tradable_open_info(
    bundle: MarketDataBundle,
    date_idx: int,
    codes: list[str],
) -> TradableOpenSnapshot:
    """Extract strictly tradable open prices via public `bundle.get_open_bar_snapshot()`."""
    from astock_quant.data.symbol import calc_limit_prices, default_limit_pct

    tradable: dict[str, float] = {}
    blocked: dict[str, str] = {}
    limit_locked: dict[str, tuple[bool, bool]] = {}

    for code in codes:
        snap = bundle.get_open_bar_snapshot(date_idx, code)
        if snap is None:
            blocked[code] = "missing_open"
            continue
        if snap.is_suspended:
            blocked[code] = "suspended"
            continue
        op = snap.raw_open
        if not (math.isfinite(op) and op > 0.0):
            blocked[code] = "missing_open"
            continue
        tradable[code] = op

        locked_up = False
        locked_down = False
        if snap.prev_raw_close > 0.0:
            lim_pct = default_limit_pct(code, AssetType.ETF, "")
            limit_up, limit_down = calc_limit_prices(snap.prev_raw_close, lim_pct, asset_type=AssetType.ETF)
            tick = 0.0015
            if snap.raw_high is not None and snap.raw_low is not None:
                if math.isfinite(snap.raw_low) and snap.raw_low > 0.0 and op >= limit_up - tick and snap.raw_low >= limit_up - tick:
                    locked_up = True
                if math.isfinite(snap.raw_high) and snap.raw_high > 0.0 and op <= limit_down + tick and snap.raw_high <= limit_down + tick:
                    locked_down = True
            else:
                flat_bar = math.isfinite(snap.adj_high) and math.isfinite(snap.adj_low) and abs(snap.adj_high - snap.adj_low) <= 1e-6
                if flat_bar and op >= limit_up - tick:
                    locked_up = True
                if flat_bar and op <= limit_down + tick:
                    locked_down = True
        limit_locked[code] = (locked_up, locked_down)

    return TradableOpenSnapshot(
        tradable_prices=tradable,
        blocked_reasons=blocked,
        limit_locked=limit_locked,
    )


def _apply_etf_corporate_actions_for_date(
    svc: Any,
    account: str,
    exec_date: str,
    etf_cfg: EtfStrategyConfig,
) -> list[dict[str, Any]]:
    """Apply authoritative ('provider', 'manual') corporate actions idempotently for held ETFs."""
    applied_set = svc.db.list_applied_corporate_actions(account)
    positions = svc.db.list_positions(account)
    applied_events: list[dict[str, Any]] = []

    for pos in positions:
        if int(pos.total_shares) <= 0:
            continue
        # Must be held prior to ex-dividend date (excludes same-day new buys)
        if str(pos.entry_date or "") >= exec_date:
            continue
        if (pos.code, exec_date) in applied_set:
            continue

        cas = svc.db.list_corporate_actions(code=pos.code)
        day_cas = [
            a
            for a in cas
            if str(a.ex_date) == exec_date and str(a.source or "").lower() in AUTHORITATIVE_CA_SOURCES
        ]
        if not day_cas:
            continue

        ca = day_cas[-1]
        cash_div = max(0.0, float(ca.cash_dividend_per_share or 0.0))
        bonus_ratio = max(0.0, float(ca.bonus_shares_ratio or 0.0))
        if cash_div <= 0.0 and bonus_ratio <= 0.0:
            continue

        before_shares = int(pos.total_shares)
        updated = svc.ledger.apply_corporate_action(
            account=account,
            code=pos.code,
            cash_dividend_per_share=cash_div,
            bonus_shares_ratio=bonus_ratio,
            trade_date=exec_date,
        )
        svc.db.mark_corporate_action_applied(account, pos.code, exec_date)
        applied_set.add((pos.code, exec_date))
        applied_events.append(
            {
                "ex_date": exec_date,
                "code": pos.code,
                "name": etf_cfg.instrument_name(pos.code),
                "source": ca.source,
                "shares_before": before_shares,
                "shares_after": int(updated.total_shares) if updated is not None else before_shares,
                "cash_dividend_per_share": cash_div,
                "cash_credited": round(before_shares * cash_div, 2),
                "bonus_shares_ratio": bonus_ratio,
            }
        )
    return applied_events


def _extract_prices_at_idx(
    bundle: MarketDataBundle,
    date_idx: int,
    codes: list[str],
    *,
    use_open: bool = False,
) -> dict[str, float]:
    """Read raw_open (with raw_close fallback) or raw_close prices up to date_idx."""
    prices: dict[str, float] = {}
    primary_df = bundle.raw_open if use_open else bundle.raw_close
    fallback_df = bundle.raw_close
    for code in codes:
        px = 0.0
        if code in primary_df.columns:
            val = primary_df[code].iat[date_idx]
            if pd.notna(val) and math.isfinite(float(val)) and float(val) > 0:
                px = float(val)
        if px <= 0.0 and code in fallback_df.columns:
            ser = fallback_df[code].iloc[: date_idx + 1].dropna()
            if len(ser) > 0 and float(ser.iloc[-1]) > 0:
                px = float(ser.iloc[-1])
        if px > 0.0:
            prices[code] = px
    return prices


def _has_material_rebalance_delta(
    etf_cfg: EtfStrategyConfig,
    pos_map: dict[str, Any],
    target_weights: dict[str, float],
    equity: float,
    prices: dict[str, float],
) -> bool:
    """Return True if executing target_weights would generate at least one valid order."""
    if equity <= 0.0:
        return False
    lot = etf_cfg.portfolio.lot_size
    min_amt = etf_cfg.portfolio.min_trade_amount
    buf = etf_cfg.portfolio.cash_buffer_ratio
    codes = sorted(set(pos_map.keys()) | set(target_weights.keys()))
    for code in codes:
        px = prices.get(code, 0.0)
        if px <= 0.0:
            continue
        cur_sh = int(pos_map[code].total_shares) if code in pos_map else 0
        tgt_w = float(target_weights.get(code, 0.0))
        if tgt_w <= 1e-8 and cur_sh > 0:
            return True
        delta_val = equity * tgt_w * (1.0 - buf) - cur_sh * px
        if abs(delta_val) >= min_amt and int(abs(delta_val) // (px * lot)) * lot >= lot:
            return True
    return False


def _build_pending_plan_payload(
    *,
    signal_date: str,
    target_weights: dict[str, float],
    core_weights: dict[str, float],
    satellite_weights: dict[str, float],
    trigger_reason: str,
    premium_events: list[str] | None = None,
    release_id: int | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "signal_date": signal_date,
        "target_weights": {k: round(float(v), 6) for k, v in target_weights.items() if float(v) > 1e-6},
        "core_weights": {k: round(float(v), 6) for k, v in core_weights.items() if float(v) > 1e-6},
        "satellite_weights": {k: round(float(v), 6) for k, v in satellite_weights.items() if float(v) > 1e-6},
        "trigger_reason": trigger_reason,
        "premium_events": list(premium_events or []),
    }
    if release_id is not None:
        payload["release_id"] = int(release_id)
    return payload


def _execute_pending_plan_at_open(
    svc: Any,
    *,
    account: str,
    exec_date: str,
    pending_plan: dict[str, Any],
    etf_cfg: EtfStrategyConfig,
    open_prices: dict[str, float],
    open_snapshot: TradableOpenSnapshot | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Execute a queued next_open target_weights plan at exec_date real raw_open ± slippage."""
    target_weights = {
        str(k): float(v)
        for k, v in (pending_plan.get("target_weights") or {}).items()
        if float(v) > 1e-6
    }
    signal_date = str(pending_plan.get("signal_date") or "")
    trigger_reason = str(pending_plan.get("trigger_reason") or "rebalance")

    summary_open = svc._compute_in_memory_summary(account, exec_date, open_prices)
    pos_map = {p.code: p for p in summary_open.positions if int(p.total_shares) > 0}
    equity = float(summary_open.total_equity)
    avail_cash = float(summary_open.cash)
    if equity <= 0.0:
        return [], []

    fees_cfg = svc.ledger.get_account_fees(account)
    lot = etf_cfg.portfolio.lot_size
    min_amt = etf_cfg.portfolio.min_trade_amount
    buf = etf_cfg.portfolio.cash_buffer_ratio
    slip = float(etf_cfg.execution.slippage_rate)
    eff_rel = int(svc.release_id or 0)

    plan_codes = sorted(set(pos_map.keys()) | set(target_weights.keys()))
    sell_items: list[tuple[str, int, float]] = []
    buy_items: list[tuple[str, float, float]] = []
    skipped: list[dict[str, Any]] = []

    blocked_open_reasons = open_snapshot.blocked_reasons if open_snapshot is not None else None
    tradable_open_prices = open_snapshot.tradable_prices if open_snapshot is not None else None
    limit_locked = open_snapshot.limit_locked if open_snapshot is not None else None

    for code in plan_codes:
        if blocked_open_reasons and code in blocked_open_reasons:
            pos = pos_map.get(code)
            cur_sh = int(pos.total_shares) if pos else 0
            tgt_w = float(target_weights.get(code, 0.0))
            if cur_sh > 0 or tgt_w > 0.0:
                skipped.append(
                    {
                        "trade_date": exec_date,
                        "code": code,
                        "side": "SELL" if tgt_w <= 0.0 and cur_sh > 0 else "REBALANCE",
                        "reason": blocked_open_reasons[code],
                    }
                )
            continue
        raw_op = tradable_open_prices.get(code, 0.0) if tradable_open_prices is not None else open_prices.get(code, 0.0)
        if raw_op <= 0.0:
            continue
        pos = pos_map.get(code)
        cur_sh = int(pos.total_shares) if pos else 0
        avail_sh = int(pos.available_shares) if pos else 0
        tgt_w = float(target_weights.get(code, 0.0))
        cur_val = cur_sh * raw_op
        tgt_val = equity * tgt_w * (1.0 - buf)
        delta_val = tgt_val - cur_val

        locked_up, locked_down = (limit_locked or {}).get(code, (False, False))
        sell_sh = compute_sell_shares(
            cur_sh=cur_sh,
            avail_sh=avail_sh,
            tgt_w=tgt_w,
            delta_val=delta_val,
            px=raw_op,
            lot=lot,
            min_amt=min_amt,
            allow_zero_avail_fallback=False,
        )
        if sell_sh > 0:
            if locked_down:
                skipped.append(
                    {
                        "trade_date": exec_date,
                        "code": code,
                        "side": "SELL",
                        "reason": "limit_down_unfillable",
                    }
                )
            else:
                sell_items.append((code, sell_sh, raw_op))
        elif delta_val > min_amt:
            if locked_up:
                skipped.append(
                    {
                        "trade_date": exec_date,
                        "code": code,
                        "side": "BUY",
                        "reason": "limit_up_unfillable",
                    }
                )
            else:
                buy_items.append((code, delta_val, raw_op))

    executed: list[dict[str, Any]] = []
    projected_cash = avail_cash

    # 1) Sells first
    for code, sell_sh, raw_op in sell_items:
        fill_px = round_etf_price(raw_op * (1.0 - slip))
        if fill_px <= 0.0:
            continue
        idemp_key = f"catchup:{account}:{exec_date}:{eff_rel}:{code}:SELL"
        existing = svc.db.get_trade_by_idempotency_key(account, idemp_key)
        if existing is not None:
            projected_cash += float(existing.net_cash_flow)
            continue
        rec = svc.ledger.record_trade(
            account=account,
            trade_date=exec_date,
            code=code,
            name=etf_cfg.instrument_name(code),
            asset_type=AssetType.ETF,
            side=OrderSide.SELL,
            shares=sell_sh,
            price=fill_px,
            entry_atr=0.0,
            note=f"自动追平开盘成交 (信号{signal_date}·{trigger_reason}, open={raw_op:.3f}, 滑点-{slip*1e4:.0f}bps)",
            idempotency_key=idemp_key,
            release_id=svc.release_id,
        )
        projected_cash += float(rec.net_cash_flow)
        executed.append(
            {
                "trade_date": exec_date,
                "signal_date": signal_date,
                "code": code,
                "name": etf_cfg.instrument_name(code),
                "side": "SELL",
                "shares": int(rec.shares),
                "price": float(rec.price),
                "raw_open": round_etf_price(raw_op),
                "fee": float(rec.total_fee),
                "amount": float(rec.gross_amount),
                "trigger_reason": trigger_reason,
            }
        )

    # Refresh cash from DB after sells
    acct_after_sells = svc.db.get_account(account)
    if acct_after_sells is not None:
        projected_cash = float(acct_after_sells["cash"])

    # 2) Buys next (largest shortfall first)
    buy_items.sort(key=lambda x: x[1], reverse=True)
    for code, delta_val, raw_op in buy_items:
        fill_px = round_etf_price(raw_op * (1.0 + slip))
        if fill_px <= 0.0:
            continue
        idemp_key = f"catchup:{account}:{exec_date}:{eff_rel}:{code}:BUY"
        existing = svc.db.get_trade_by_idempotency_key(account, idemp_key)
        if existing is not None:
            projected_cash += float(existing.net_cash_flow)
            continue
        usable = max(0.0, projected_cash - equity * buf)
        budget = min(delta_val, usable)
        sized = calc_affordable_buy_shares(
            budget=budget,
            fill_px=fill_px,
            lot=lot,
            min_amt=min_amt,
            projected_cash=projected_cash,
            fees_cfg=fees_cfg,
        )
        if sized is None:
            continue
        buy_sh, _gross, _fee_bd = sized
        rec = svc.ledger.record_trade(
            account=account,
            trade_date=exec_date,
            code=code,
            name=etf_cfg.instrument_name(code),
            asset_type=AssetType.ETF,
            side=OrderSide.BUY,
            shares=buy_sh,
            price=fill_px,
            entry_atr=0.0,
            note=f"自动追平开盘成交 (信号{signal_date}·{trigger_reason}, open={raw_op:.3f}, 滑点+{slip*1e4:.0f}bps)",
            idempotency_key=idemp_key,
            release_id=svc.release_id,
        )
        projected_cash += float(rec.net_cash_flow)
        executed.append(
            {
                "trade_date": exec_date,
                "signal_date": signal_date,
                "code": code,
                "name": etf_cfg.instrument_name(code),
                "side": "BUY",
                "shares": int(rec.shares),
                "price": float(rec.price),
                "raw_open": round_etf_price(raw_op),
                "fee": float(rec.total_fee),
                "amount": float(rec.gross_amount),
                "trigger_reason": trigger_reason,
            }
        )

    # Mark any prior order_confirmations for signal_date as filled so UI stays tidy
    if signal_date:
        try:
            for conf in svc.db.list_order_confirmations(account, signal_date, release_id=eff_rel):
                if conf.status in ("pending", "partial"):
                    svc.db.upsert_order_confirmation(
                        account=account,
                        trade_date=signal_date,
                        release_id=eff_rel,
                        code=conf.code,
                        side=conf.side,
                        suggested_shares=conf.suggested_shares,
                        confirmed_shares=conf.suggested_shares,
                        status="filled",
                    )
        except Exception as exc:
            logger.debug("Order confirmation sync after catch-up skipped: %s", exc)

    return executed, skipped


def _sync_combiner_state_from_positions(
    combiner: DualEngineCombiner,
    etf_cfg: EtfStrategyConfig,
    pos_map: dict[str, Any],
    prices: dict[str, float],
) -> None:
    """Align combiner shadow state with real held DB positions so rank hysteresis never drifts."""
    sat_set = set(etf_cfg.satellite_pool_codes())
    core_set = set(etf_cfg.core.active_codes())

    held_sat = [c for c in etf_cfg.satellite_pool_codes() if c in pos_map and int(pos_map[c].total_shares) > 0]
    if held_sat:
        sat_vals = {c: int(pos_map[c].total_shares) * prices.get(c, 0.0) for c in held_sat}
        sat_sum = sum(sat_vals.values())
        combiner.sat_engine.state.held_risk_codes = list(held_sat)
        if sat_sum > 0:
            combiner.sat_engine.state.last_weights = {c: v / sat_sum for c, v in sat_vals.items()}
    else:
        combiner.sat_engine.state.held_risk_codes = []
        combiner.sat_engine.state.last_weights = {}

    held_core = [c for c in core_set if c in pos_map and int(pos_map[c].total_shares) > 0]
    if held_core:
        core_vals = {c: int(pos_map[c].total_shares) * prices.get(c, 0.0) for c in held_core}
        core_sum = sum(core_vals.values())
        if core_sum > 0:
            combiner.core_engine._last_weights = {c: v / core_sum for c, v in core_vals.items()}


def run_etf_catchup(
    svc: Any,
    *,
    account: str,
    etf_cfg: EtfStrategyConfig,
    bundle: MarketDataBundle,
    incomplete_codes: list[str] | None = None,
    progress_cb: Callable[[int, str], None] | None = None,
    trigger_mode: str = "catchup",
) -> CatchupRunResult:
    """Replay all missed completed trading days in chronological order at real next_open prices."""
    if not bundle.dates:
        raise RuntimeError("ETF 行情数据为空，无法执行自动追平。")

    latest_complete_date = bundle.dates[-1]
    all_codes = list(bundle.codes)
    date_to_idx = {d: i for i, d in enumerate(bundle.dates)}
    inc_codes = list(incomplete_codes or [])

    last_settled = get_catchup_last_settled(svc.db, account)
    pending_plan = get_catchup_pending_plan(svc.db, account)

    # Case 0: First-time anchor initialization (never settled in catch-up mode before)
    if last_settled is None:
        anchor_idx = len(bundle.dates) - 1
        close_prices = _extract_prices_at_idx(bundle, anchor_idx, all_codes, use_open=False)
        with svc.db.transaction():
            svc.ledger.refresh_t_plus_1(account, latest_complete_date)
            summary = svc._compute_in_memory_summary(account, latest_complete_date, close_prices)
            pos_map = {p.code: p for p in summary.positions if int(p.total_shares) > 0}
            svc.ledger.record_nav_snapshot(account, latest_complete_date, close_prices)

            # Evaluate anchor close: if empty account, queue initial build for next trading day open
            is_initial = len(pos_map) == 0
            is_sat_sched = _is_week_rebalance_day(bundle.dates, anchor_idx, etf_cfg.satellite.rebalance_weekday)
            is_core_sched = _is_period_end(bundle.dates, anchor_idx, etf_cfg.core.rebalance_freq)

            new_pending: dict[str, Any] | None = None
            if is_initial or is_sat_sched or is_core_sched:
                combiner = create_warmed_combiner(etf_cfg, bundle, anchor_idx)
                if not is_initial:
                    _sync_combiner_state_from_positions(combiner, etf_cfg, pos_map, close_prices)

                cur_w = {
                    code: (int(p.total_shares) * close_prices.get(code, 0.0)) / float(summary.total_equity)
                    for code, p in pos_map.items()
                    if float(summary.total_equity) > 0 and close_prices.get(code, 0.0) > 0
                }
                peak_nav = max(svc.db.get_nav_peak_unit_nav(account), float(summary.unit_nav), 1.0)
                cur_dd = max(0.0, (peak_nav - float(summary.unit_nav)) / peak_nav)
                dec = combiner.step(
                    bundle,
                    date_idx=anchor_idx,
                    current_weights=cur_w,
                    current_drawdown=cur_dd,
                    force=is_initial,
                    live_mode=True,
                    current_equity=float(summary.total_equity),
                )
                if _has_material_rebalance_delta(etf_cfg, pos_map, dec.target_weights, float(summary.total_equity), close_prices):
                    trig = "initial_build" if is_initial else ("core_monthly" if is_core_sched else "sat_weekly")
                    new_pending = _build_pending_plan_payload(
                        signal_date=latest_complete_date,
                        target_weights=dec.target_weights,
                        core_weights=dec.core_decision.weights,
                        satellite_weights=dec.satellite_decision.weights,
                        trigger_reason=trig,
                        premium_events=dec.premium_events,
                        release_id=int(svc.release_id) if svc.release_id is not None else None,
                    )

            svc.db.set_meta(_meta_key_last_settled(account), latest_complete_date)
            svc.db.set_meta(
                _meta_key_pending_plan(account),
                json.dumps(new_pending, ensure_ascii=False) if new_pending else "",
            )

        res = CatchupRunResult(
            from_date=None,
            to_date=latest_complete_date,
            last_settled_date=latest_complete_date,
            days_replayed=0,
            trades_executed=0,
            buy_count=0,
            sell_count=0,
            executed_trades=[],
            pending_next_open=new_pending,
            incomplete_codes=inc_codes,
        )
        svc.db.set_meta(_meta_key_last_summary(account), json.dumps(res.to_dict(), ensure_ascii=False))
        return res

    # Case 1: Check for missed completed trading days strictly after last_settled
    replay_dates = [d for d in bundle.dates if last_settled < d <= latest_complete_date]
    if not replay_dates:
        # Invalidate stale pending_plan from an earlier signal_date or superseded release_id
        if pending_plan is not None:
            plan_date = str(pending_plan.get("signal_date") or "")
            plan_rel = pending_plan.get("release_id")
            cur_rel = int(svc.release_id) if svc.release_id is not None else None
            stale_date = bool(plan_date and plan_date < latest_complete_date)
            stale_release = bool(cur_rel is not None and plan_rel is not None and int(plan_rel) != cur_rel)
            if stale_date or stale_release:
                logger.info(
                    "Invalidating stale catchup pending_plan[%s] (plan_date=%s vs %s, plan_rel=%s vs %s)",
                    account,
                    plan_date,
                    latest_complete_date,
                    plan_rel,
                    cur_rel,
                )
                pending_plan = None
                svc.db.set_meta(_meta_key_pending_plan(account), "")

        # Already caught up through latest_complete_date; ensure empty account has initial pending plan
        if pending_plan is None:
            held_now = [p for p in svc.db.list_positions(account) if int(p.total_shares) > 0]
            if not held_now:
                anchor_idx = len(bundle.dates) - 1
                close_prices = _extract_prices_at_idx(bundle, anchor_idx, all_codes, use_open=False)
                summary = svc._compute_in_memory_summary(account, latest_complete_date, close_prices)
                combiner = create_warmed_combiner(etf_cfg, bundle, anchor_idx)
                dec = combiner.step(
                    bundle,
                    date_idx=anchor_idx,
                    current_weights={},
                    current_drawdown=0.0,
                    force=True,
                    live_mode=True,
                    current_equity=float(summary.total_equity),
                )
                if _has_material_rebalance_delta(etf_cfg, {}, dec.target_weights, float(summary.total_equity), close_prices):
                    pending_plan = _build_pending_plan_payload(
                        signal_date=latest_complete_date,
                        target_weights=dec.target_weights,
                        core_weights=dec.core_decision.weights,
                        satellite_weights=dec.satellite_decision.weights,
                        trigger_reason="initial_build",
                        premium_events=dec.premium_events,
                        release_id=int(svc.release_id) if svc.release_id is not None else None,
                    )
                    svc.db.set_meta(
                        _meta_key_pending_plan(account),
                        json.dumps(pending_plan, ensure_ascii=False),
                    )

        prev_summary = get_catchup_last_summary(svc.db, account)
        res = CatchupRunResult(
            from_date=prev_summary.get("from_date") if prev_summary else None,
            to_date=latest_complete_date,
            last_settled_date=last_settled,
            days_replayed=0,
            trades_executed=0,
            buy_count=0,
            sell_count=0,
            executed_trades=[],
            pending_next_open=pending_plan,
            incomplete_codes=inc_codes,
        )
        # Keep prior summary's incomplete_codes & pending_next_open fresh without erasing a just-completed banner
        svc.db.set_meta(_meta_key_last_summary(account), json.dumps(res.to_dict(), ensure_ascii=False))
        return res

    # Case 2: Multi-day (or single-day) chronological catch-up replay
    first_idx = date_to_idx[replay_dates[0]]
    combiner = create_warmed_combiner(etf_cfg, bundle, first_idx)

    # Sync combiner state from real DB positions before replay starts
    pre_pos = {p.code: p for p in svc.db.list_positions(account) if int(p.total_shares) > 0}
    pre_prices = _extract_prices_at_idx(bundle, max(0, first_idx - 1), all_codes, use_open=False)
    _sync_combiner_state_from_positions(combiner, etf_cfg, pre_pos, pre_prices)

    all_executed: list[dict[str, Any]] = []
    all_applied_ca: list[dict[str, Any]] = []
    all_skipped: list[dict[str, Any]] = []
    total_days = len(replay_dates)

    for step_i, exec_date in enumerate(replay_dates, start=1):
        d_idx = date_to_idx[exec_date]
        if progress_cb is not None:
            pct = 25 + int(55 * step_i / max(1, total_days))
            progress_cb(pct, f"catchup_replaying:{step_i}/{total_days}:{exec_date}")

        open_prices = _extract_prices_at_idx(bundle, d_idx, all_codes, use_open=True)
        open_snapshot = _extract_tradable_open_info(bundle, d_idx, all_codes)
        close_prices = _extract_prices_at_idx(bundle, d_idx, all_codes, use_open=False)

        with svc.db.transaction():
            # 1) Unlock T+1 available shares
            svc.ledger.refresh_t_plus_1(account, exec_date)

            # 1.5) Apply authoritative ('provider', 'manual') ETF corporate actions prior to open execution
            day_cas = _apply_etf_corporate_actions_for_date(svc, account, exec_date, etf_cfg)
            if day_cas:
                all_applied_ca.extend(day_cas)

            # 2) Execute any queued pending_plan from prior trading day at exec_date real raw_open ± slippage
            if pending_plan is not None:
                day_fills, day_skipped = _execute_pending_plan_at_open(
                    svc,
                    account=account,
                    exec_date=exec_date,
                    pending_plan=pending_plan,
                    etf_cfg=etf_cfg,
                    open_prices=open_prices,
                    open_snapshot=open_snapshot,
                )
                all_executed.extend(day_fills)
                if day_skipped:
                    all_skipped.extend(day_skipped)
                pending_plan = None

            # 3) Mark-to-market at exec_date close & persist daily NAV snapshot
            summary_close = svc._compute_in_memory_summary(account, exec_date, close_prices)
            svc.ledger.record_nav_snapshot(account, exec_date, close_prices)

            # 4) Evaluate v1.6.0-aggressive at exec_date close for exec_date+1 open
            pos_now = {p.code: p for p in summary_close.positions if int(p.total_shares) > 0}
            equity_close = float(summary_close.total_equity)
            cur_w = {
                code: (int(p.total_shares) * close_prices.get(code, 0.0)) / equity_close
                for code, p in pos_now.items()
                if equity_close > 0 and close_prices.get(code, 0.0) > 0
            }
            peak_nav = max(svc.db.get_nav_peak_unit_nav(account), float(summary_close.unit_nav), 1.0)
            cur_dd = max(0.0, (peak_nav - float(summary_close.unit_nav)) / peak_nav) if peak_nav > 0 else 0.0

            is_initial = len(pos_now) == 0
            is_sat_sched = _is_week_rebalance_day(bundle.dates, d_idx, etf_cfg.satellite.rebalance_weekday)
            is_core_sched = _is_period_end(bundle.dates, d_idx, etf_cfg.core.rebalance_freq)

            dec = combiner.step(
                bundle,
                date_idx=d_idx,
                current_weights=cur_w,
                current_drawdown=cur_dd,
                force=is_initial,
                live_mode=True,
                current_equity=equity_close,
            )
            has_prem_rotate = any(ev.startswith("premium_rotate_holding(") for ev in dec.premium_events)

            if is_initial or is_sat_sched or is_core_sched or has_prem_rotate:
                if _has_material_rebalance_delta(etf_cfg, pos_now, dec.target_weights, equity_close, close_prices):
                    reasons_parts: list[str] = []
                    if is_initial:
                        reasons_parts.append("initial_build")
                    if is_core_sched:
                        reasons_parts.append("core_monthly")
                    if is_sat_sched:
                        reasons_parts.append("sat_weekly")
                    if has_prem_rotate:
                        reasons_parts.append("premium_rotate")
                    pending_plan = _build_pending_plan_payload(
                        signal_date=exec_date,
                        target_weights=dec.target_weights,
                        core_weights=dec.core_decision.weights,
                        satellite_weights=dec.satellite_decision.weights,
                        trigger_reason="+".join(reasons_parts) or "rebalance",
                        premium_events=dec.premium_events,
                        release_id=int(svc.release_id) if svc.release_id is not None else None,
                    )

            # 5) Persist per-day checkpoint atomically
            svc.db.set_meta(_meta_key_last_settled(account), exec_date)
            svc.db.set_meta(
                _meta_key_pending_plan(account),
                json.dumps(pending_plan, ensure_ascii=False) if pending_plan else "",
            )

    buy_cnt = sum(1 for t in all_executed if t.get("side") == "BUY")
    sell_cnt = sum(1 for t in all_executed if t.get("side") == "SELL")
    res = CatchupRunResult(
        from_date=replay_dates[0],
        to_date=replay_dates[-1],
        last_settled_date=replay_dates[-1],
        days_replayed=total_days,
        trades_executed=len(all_executed),
        buy_count=buy_cnt,
        sell_count=sell_cnt,
        executed_trades=all_executed,
        applied_corporate_actions=all_applied_ca,
        skipped_orders=all_skipped,
        pending_next_open=pending_plan,
        incomplete_codes=inc_codes,
    )
    svc.db.set_meta(_meta_key_last_summary(account), json.dumps(res.to_dict(), ensure_ascii=False))
    if hasattr(svc.db, "record_etf_catchup_run"):
        try:
            svc.db.record_etf_catchup_run(
                account=account,
                release_id=int(svc.release_id) if svc.release_id is not None else None,
                trigger_mode=trigger_mode,
                from_date=res.from_date,
                to_date=res.to_date,
                days_replayed=res.days_replayed,
                trades_executed=res.trades_executed,
                ca_applied=len(res.applied_corporate_actions),
                skipped_orders=res.skipped_orders,
                incomplete_codes=res.incomplete_codes,
                ran_at=res.ran_at,
            )
        except Exception as exc:
            logger.debug("etf_catchup_runs audit write skipped: %s", exc)
    logger.info(
        "ETF catch-up[%s] replayed %d days (%s..%s), executed %d trades (buy=%d, sell=%d), pending_next=%s",
        account,
        total_days,
        replay_dates[0],
        replay_dates[-1],
        len(all_executed),
        buy_cnt,
        sell_cnt,
        bool(pending_plan),
    )
    return res
