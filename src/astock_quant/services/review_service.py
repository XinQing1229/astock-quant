"""盘后复盘变化归因、日内盈亏拆解与尾盘建议单确认服务。"""

from __future__ import annotations

import json
import logging
from typing import Any

import pandas as pd

from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    ConfirmOrderEntry,
    ConfirmTradesResponse,
    DailyPnlBreakdown,
    DecisionReport,
    OrderConfirmationRecord,
    OrderPlan,
    OrderSide,
    Position,
    ReviewDeltaSummary,
    SignalDeltaItem,
    SignalResult,
    TradeRecord,
    TriggerReviewItem,
)

logger = logging.getLogger(__name__)


class ReviewAndOrderServiceMixin:
    """Review deltas, daily PnL decomposition, and preclose order confirmation workflow."""

    @staticmethod
    def _daily_return_on_date(df: pd.DataFrame | None, target_date: str) -> float:
        if df is None or df.empty or len(df) < 2:
            return 0.0
        work = df[df["trade_date"].astype(str) <= str(target_date)]
        if len(work) < 2:
            return 0.0
        c0 = float(work.iloc[-2]["adj_close"])
        c1 = float(work.iloc[-1]["adj_close"])
        if c0 > 0.0 and c1 > 0.0:
            return (c1 / c0) - 1.0
        return 0.0

    def _build_review_delta(
        self,
        *,
        as_of_date: str,
        signals: list[SignalResult],
        orders: list[OrderPlan],
        bars_by_code: dict[str, pd.DataFrame],
        pos_map: dict[str, Position],
        prev_report: DecisionReport | None,
    ) -> ReviewDeltaSummary:
        eff_config = self.config.resolve_effective_config()
        curr_ranked = sorted(signals, key=lambda s: (-s.score, s.code))
        curr_rank_map = {s.code: idx for idx, s in enumerate(curr_ranked, start=1)}
        curr_order_action = {o.code: o.action.value for o in orders}
        top_k = max(8, int(getattr(eff_config.strategy, "enter_rank_top_k", 8)))

        prev_sig_map: dict[str, SignalResult] = {}
        prev_rank_map: dict[str, int] = {}
        prev_order_action: dict[str, str] = {}
        if prev_report is not None:
            prev_ranked = sorted(prev_report.signals, key=lambda s: (-s.score, s.code))
            prev_rank_map = {s.code: idx for idx, s in enumerate(prev_ranked, start=1)}
            prev_sig_map = {s.code: s for s in prev_report.signals}
            prev_order_action = {o.code: o.action.value for o in prev_report.orders}

        delta_items: list[SignalDeltaItem] = []
        for sig in curr_ranked:
            curr_rank = curr_rank_map[sig.code]
            curr_act = curr_order_action.get(sig.code, sig.action.value)
            prev_sig = prev_sig_map.get(sig.code)
            prev_rank = prev_rank_map.get(sig.code)
            prev_score = prev_sig.score if prev_sig is not None else None
            prev_act = prev_order_action.get(sig.code, prev_sig.action.value) if prev_sig is not None else ""
            is_held = sig.code in pos_map and pos_map[sig.code].total_shares > 0

            hard_cushion: float | None = None
            trail_cushion: float | None = None
            prev_hard_cushion: float | None = None
            if sig.price > 0.0:
                if sig.risk.hard_stop_price is not None and sig.risk.hard_stop_price > 0.0:
                    hard_cushion = round((sig.price - sig.risk.hard_stop_price) / sig.price, 6)
                if sig.risk.trailing_stop_price is not None and sig.risk.trailing_stop_price > 0.0:
                    trail_cushion = round((sig.price - sig.risk.trailing_stop_price) / sig.price, 6)
            if (
                prev_sig is not None
                and prev_sig.price > 0.0
                and prev_sig.risk.hard_stop_price is not None
                and prev_sig.risk.hard_stop_price > 0.0
            ):
                prev_hard_cushion = round(
                    (prev_sig.price - prev_sig.risk.hard_stop_price) / prev_sig.price,
                    6,
                )

            d_score = round(sig.score - prev_score, 2) if prev_score is not None else 0.0
            d_rank = (prev_rank - curr_rank) if prev_rank is not None else 0
            act_changed = bool(prev_act and curr_act != prev_act)
            is_new_top = (not is_held) and curr_rank <= top_k and (prev_rank is None or prev_rank > top_k)

            delta_items.append(
                SignalDeltaItem(
                    code=sig.code,
                    name=sig.name,
                    prev_score=round(prev_score, 2) if prev_score is not None else None,
                    curr_score=round(sig.score, 2),
                    delta_score=d_score,
                    prev_rank=prev_rank,
                    curr_rank=curr_rank,
                    delta_rank=d_rank,
                    prev_action=prev_act,
                    curr_action=curr_act,
                    action_changed=act_changed,
                    is_held=is_held,
                    is_new_top_candidate=is_new_top,
                    hard_stop_cushion_pct=hard_cushion,
                    trailing_stop_cushion_pct=trail_cushion,
                    prev_hard_stop_cushion_pct=prev_hard_cushion,
                )
            )

        new_top = [d for d in delta_items if d.is_new_top_candidate][:10]
        transitions = [d for d in delta_items if d.action_changed][:15]
        holdings = [d for d in delta_items if d.is_held]
        top_gainers = sorted(
            [d for d in delta_items if d.prev_rank is not None and d.delta_rank > 0],
            key=lambda d: (-d.delta_rank, -d.delta_score, d.code),
        )[:10]

        trigger_reviews: list[TriggerReviewItem] = []
        if prev_report is not None:
            sig_curr_map = {s.code: s for s in signals}
            for ps in prev_sig_map.values():
                if ps.next_buy_trigger_price is None and ps.next_sell_trigger_price is None:
                    continue
                df = bars_by_code.get(ps.code)
                if df is None or df.empty:
                    continue
                day_rows = df[df["trade_date"].astype(str) == str(as_of_date)]
                row = day_rows.iloc[-1] if not day_rows.empty else df.iloc[-1]
                today_high = float(row.get("raw_high", row.get("raw_close", 0.0)))
                today_low = float(row.get("raw_low", row.get("raw_close", 0.0)))
                today_close = float(row.get("raw_close", 0.0))
                buy_hit = bool(
                    ps.next_buy_trigger_price is not None
                    and ps.next_buy_trigger_price > 0.0
                    and today_high >= ps.next_buy_trigger_price - 1e-6
                )
                sell_hit = bool(
                    ps.next_sell_trigger_price is not None
                    and ps.next_sell_trigger_price > 0.0
                    and today_low <= ps.next_sell_trigger_price + 1e-6
                )
                is_focus = (
                    buy_hit
                    or sell_hit
                    or ps.code in pos_map
                    or curr_rank_map.get(ps.code, 9999) <= top_k
                )
                if not is_focus:
                    continue
                if buy_hit and sell_hit:
                    note = "盘中先后触及买/卖观察价"
                elif buy_hit:
                    note = f"触及买点 ({today_high:.2f} >= {ps.next_buy_trigger_price:.2f})"
                elif sell_hit:
                    note = f"击穿卖点 ({today_low:.2f} <= {ps.next_sell_trigger_price:.2f})"
                else:
                    note = "未触及昨日观察位"
                cs = sig_curr_map.get(ps.code)
                trigger_reviews.append(
                    TriggerReviewItem(
                        code=ps.code,
                        name=cs.name if cs is not None else ps.name,
                        prev_buy_trigger_price=ps.next_buy_trigger_price,
                        prev_sell_trigger_price=ps.next_sell_trigger_price,
                        today_high=round(today_high, 4),
                        today_low=round(today_low, 4),
                        today_close=round(today_close, 4),
                        buy_triggered=buy_hit,
                        sell_triggered=sell_hit,
                        status_note=note,
                    )
                )
            trigger_reviews.sort(
                key=lambda r: (
                    0 if (r.sell_triggered or r.buy_triggered) else 1,
                    curr_rank_map.get(r.code, 9999),
                    r.code,
                )
            )
            trigger_reviews = trigger_reviews[:15]

        return ReviewDeltaSummary(
            prev_report_date=prev_report.as_of_date if prev_report is not None else "",
            curr_report_date=as_of_date,
            new_top_candidates=new_top,
            action_transitions=transitions,
            holding_deltas=holdings,
            top_rank_gainers=top_gainers,
            trigger_reviews=trigger_reviews,
        )

    def _build_daily_pnl(
        self,
        *,
        account: str,
        as_of_date: str,
        latest_prices: dict[str, float],
        bars_by_code: dict[str, pd.DataFrame],
        bench_dfs: dict[str, pd.DataFrame],
        primary_bench: str,
        style_weights: dict[str, float],
        prev_report: DecisionReport | None,
    ) -> DailyPnlBreakdown:
        prev_prices: dict[str, float] = {}
        for code, df in bars_by_code.items():
            if df is None or df.empty:
                continue
            prior = df[df["trade_date"].astype(str) < str(as_of_date)]
            if not prior.empty:
                px = float(prior.iloc[-1]["raw_close"])
                if px > 0.0:
                    prev_prices[code] = px

        prev_rep_pos: dict[str, tuple[int, float]] = {}
        if prev_report is not None:
            for p in prev_report.summary.positions:
                px = p.last_price if p.last_price > 0 else p.avg_cost
                prev_rep_pos[p.code] = (p.total_shares, px)
                if p.code not in prev_prices and px > 0:
                    prev_prices[p.code] = px

        bench_ret = self._daily_return_on_date(bench_dfs.get(primary_bench), as_of_date)
        style_ret: float | None = None
        if style_weights:
            total_w = 0.0
            weighted_ret = 0.0
            for bm_code, w in style_weights.items():
                if bm_code in bench_dfs and w > 0.0:
                    weighted_ret += w * self._daily_return_on_date(bench_dfs[bm_code], as_of_date)
                    total_w += w
            if total_w > 0.0:
                style_ret = weighted_ret / total_w

        pnl = self.ledger.compute_daily_pnl_breakdown(
            account=account,
            trade_date=as_of_date,
            latest_prices=latest_prices,
            prev_prices=prev_prices,
            benchmark_return=bench_ret,
            benchmark_code=primary_bench,
            style_excess_return=None,
            prev_report_positions=prev_rep_pos or None,
        )
        if style_ret is not None:
            pnl = pnl.model_copy(
                update={"style_excess_return": round(pnl.total_daily_return - style_ret, 6)}
            )
        return pnl

    def get_daily_pnl_breakdown(
        self,
        account: str = "paper",
        trade_date: str | None = None,
    ) -> DailyPnlBreakdown:
        """Compute daily position-level PnL decomposition for `account` on `trade_date`."""
        positions = self.db.list_positions(account)
        target_date = trade_date or self.db.get_latest_bar_date(
            normalize_code(self.config.market.benchmark_code, is_index=True)
        ) or today_cn_str()
        trades_today = self.db.list_trades_on_date(account, target_date)
        codes = list(dict.fromkeys([*(p.code for p in positions), *(t.code for t in trades_today)]))
        primary_bench = normalize_code(self.config.market.benchmark_code, is_index=True)
        bars_map = self.db.get_tail_bars_batch_df([*codes, primary_bench], limit=10)
        latest_prices: dict[str, float] = {}
        for c in codes:
            df = bars_map.get(c)
            if df is not None and not df.empty:
                sub = df[df["trade_date"].astype(str) <= target_date]
                if not sub.empty:
                    latest_prices[c] = float(sub.iloc[-1]["raw_close"])
        prev_raw = self.db.get_previous_signal_report(account=account, before_date=target_date, mode="review")
        prev_rep: DecisionReport | None = None
        if prev_raw:
            try:
                prev_rep = DecisionReport.model_validate(prev_raw)
            except Exception as exc:
                logger.warning(
                    "Previous review report deserialization failed in get_daily_pnl_breakdown for %s before %s: %s",
                    account,
                    target_date,
                    exc,
                )
                prev_rep = None
        return self._build_daily_pnl(
            account=account,
            as_of_date=target_date,
            latest_prices=latest_prices,
            bars_by_code=bars_map,
            bench_dfs={primary_bench: bars_map.get(primary_bench, pd.DataFrame())},
            primary_bench=primary_bench,
            style_weights={},
            prev_report=prev_rep,
        )

    def _sync_preclose_order_confirmations(
        self,
        *,
        account: str,
        trade_date: str,
        release_id: int,
        orders: list[OrderPlan],
    ) -> None:
        """Sync executable preclose orders into `order_confirmations` and supersede prior releases."""
        self.db.mark_order_confirmations_superseded(
            account,
            trade_date,
            active_release_id=int(release_id),
        )
        trades_today = self.db.list_trades_on_date(account, trade_date)
        filled_shares: dict[tuple[str, OrderSide], int] = {}
        trade_ids: dict[tuple[str, OrderSide], list[int]] = {}
        for tr in trades_today:
            key = (tr.code, tr.side)
            filled_shares[key] = filled_shares.get(key, 0) + int(tr.shares)
            if tr.id is not None:
                trade_ids.setdefault(key, []).append(int(tr.id))

        for order in orders:
            if not order.executable or order.delta_shares == 0 or order.side is None:
                continue
            suggested = abs(int(order.delta_shares))
            existing = self.db.get_order_confirmation(
                account, trade_date, int(release_id), order.code, order.side
            )
            if existing is not None and existing.status == "skipped":
                continue
            confirmed = filled_shares.get((order.code, order.side), 0)
            remaining = max(0, suggested - confirmed)
            if remaining == 0:
                status = "filled"
            elif confirmed > 0:
                status = "partial"
            else:
                status = "pending"
            self.db.upsert_order_confirmation(
                OrderConfirmationRecord(
                    account=account,
                    trade_date=trade_date,
                    release_id=int(release_id),
                    code=order.code,
                    side=order.side,
                    suggested_shares=suggested,
                    confirmed_shares=confirmed,
                    remaining_shares=remaining,
                    status=status,
                    trade_ids=trade_ids.get((order.code, order.side), []),
                )
            )

    def _refresh_order_confirmation_row(
        self,
        *,
        account: str,
        trade_date: str,
        release_id: int,
        code: str,
        side: OrderSide,
        suggested_shares: int | None = None,
    ) -> OrderConfirmationRecord:
        existing = self.db.get_order_confirmation(account, trade_date, int(release_id), code, side)
        trades_today = [
            tr
            for tr in self.db.list_trades_on_date(account, trade_date)
            if tr.code == code and tr.side == side
        ]
        confirmed = sum(int(tr.shares) for tr in trades_today)
        tids = [int(tr.id) for tr in trades_today if tr.id is not None]
        eff_suggested = (
            int(suggested_shares)
            if suggested_shares is not None
            else (existing.suggested_shares if existing is not None else confirmed)
        )
        remaining = max(0, eff_suggested - confirmed)
        if existing is not None and existing.status == "skipped" and confirmed == 0:
            status = "skipped"
            remaining = 0
        elif remaining == 0 and (eff_suggested > 0 or confirmed > 0):
            status = "filled"
        elif confirmed > 0:
            status = "partial"
        else:
            status = "pending"
        rec = OrderConfirmationRecord(
            account=account,
            trade_date=trade_date,
            release_id=int(release_id),
            code=code,
            side=side,
            suggested_shares=eff_suggested,
            confirmed_shares=confirmed,
            remaining_shares=remaining,
            status=status,
            trade_ids=tids,
        )
        self.db.upsert_order_confirmation(rec)
        return rec

    def _get_skipped_order_keys(self, account: str, trade_date: str) -> set[str]:
        raw = self.db.get_meta(f"skipped_orders:{account}:{trade_date}")
        if not raw:
            return set()
        try:
            data = json.loads(raw)
        except ValueError:
            return set()
        return {str(x) for x in data} if isinstance(data, list) else set()

    def mark_preclose_order_skipped(
        self,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        *,
        release_id: int | None = None,
    ) -> None:
        norm = normalize_code(code)
        key = f"{norm}:{side.value}"
        existing = self._get_skipped_order_keys(account, trade_date)
        if key not in existing:
            existing.add(key)
            self.db.set_meta(
                f"skipped_orders:{account}:{trade_date}",
                json.dumps(sorted(existing), ensure_ascii=False),
            )
        eff_rel = int(release_id) if release_id is not None else int(self.release_id or 0)
        cur = self.db.get_order_confirmation(account, trade_date, eff_rel, norm, side)
        self.db.upsert_order_confirmation(
            OrderConfirmationRecord(
                account=account,
                trade_date=trade_date,
                release_id=eff_rel,
                code=norm,
                side=side,
                suggested_shares=cur.suggested_shares if cur is not None else 0,
                confirmed_shares=cur.confirmed_shares if cur is not None else 0,
                remaining_shares=0,
                status="skipped",
                trade_ids=list(cur.trade_ids) if cur is not None else [],
            )
        )

    def get_unconfirmed_preclose_orders(
        self,
        account: str = "paper",
        trade_date: str | None = None,
    ) -> tuple[str, list[OrderPlan]]:
        """Return (report_date, unconfirmed executable preclose OrderPlans sorted sells-first)."""
        raw_report = (
            self.db.get_signal_report_for_date(
                account, trade_date, mode="preclose", release_id=self.release_id
            )
            if trade_date
            else self.db.get_latest_signal_report(
                account, mode="preclose", release_id=self.release_id
            )
        )
        if not raw_report:
            return "", []
        try:
            rep = DecisionReport.model_validate(raw_report)
        except Exception as exc:
            logger.warning(
                "Preclose report deserialization failed for %s (%s): %s",
                account,
                trade_date or "latest",
                exc,
            )
            return "", []

        rep_date = rep.as_of_date
        eff_rel = int(rep.release_id or self.release_id or 0)
        filled_by_key: dict[tuple[str, OrderSide], int] = {}
        for tr in self.db.list_trades_on_date(account, rep_date):
            k = (tr.code, tr.side)
            filled_by_key[k] = filled_by_key.get(k, 0) + int(tr.shares)

        conf_map = {
            (c.code, c.side): c
            for c in self.db.list_order_confirmations(account, rep_date, release_id=eff_rel)
        }
        skipped_keys = self._get_skipped_order_keys(account, rep_date)

        pending: list[OrderPlan] = []
        for order in rep.orders:
            if not order.executable or order.delta_shares == 0 or order.side is None:
                continue
            okey = f"{order.code}:{order.side.value}"
            if okey in skipped_keys:
                continue
            conf = conf_map.get((order.code, order.side))
            if conf is not None and conf.status in ("skipped", "superseded", "filled"):
                continue
            suggested = abs(int(order.delta_shares))
            already_filled = filled_by_key.get((order.code, order.side), 0)
            remaining = suggested - already_filled
            if remaining <= 0:
                continue
            if remaining != suggested:
                signed_rem = remaining if order.side == OrderSide.BUY else -remaining
                order = order.model_copy(update={"delta_shares": signed_rem})
            pending.append(order)

        sells = [o for o in pending if o.side == OrderSide.SELL or o.delta_shares < 0]
        buys = [o for o in pending if o not in sells]
        return rep_date, sells + buys

    def confirm_preclose_orders(
        self,
        account: str,
        entries: list[dict[str, Any]],
        trade_date: str | None = None,
    ) -> dict[str, Any]:
        """Confirm or skip suggested preclose orders atomically (executes SELLs before BUYs; rolls back on error)."""
        rep_date, pending_orders = self.get_unconfirmed_preclose_orders(
            account=account,
            trade_date=trade_date,
        )
        eff_date = trade_date or rep_date or today_cn_str()
        eff_rel = int(self.release_id or 0)
        order_map = {(o.code, o.side.value): o for o in pending_orders if o.side is not None}
        protected_codes = {
            it.code for it in self._collect_tracked_items(account=account) if getattr(it, "protected_holding", False)
        }

        # Normalize entries and sort sells before buys so cash proceeds unlock buys.
        normalized: list[dict[str, Any]] = []
        for entry in entries:
            code = normalize_code(str(entry["code"]))
            raw_side = entry.get("side")
            side_enum = raw_side if isinstance(raw_side, OrderSide) else OrderSide(str(raw_side).upper())
            normalized.append(
                {
                    "code": code,
                    "side": side_enum,
                    "skip": bool(entry.get("skip", False)),
                    "shares": entry.get("shares"),
                    "price": entry.get("price"),
                    "custom_fee": entry.get("custom_fee"),
                    "note": str(entry.get("note") or ""),
                    "override_t1": bool(entry.get("override_t1", False)),
                    "idempotency_key": entry.get("idempotency_key"),
                }
            )
        normalized.sort(key=lambda e: 0 if e["side"] == OrderSide.SELL else 1)

        if normalized:
            self._maybe_auto_backup_before_write()

        recorded: list[TradeRecord] = []
        skipped: list[str] = []
        errors: list[str] = []

        class _BatchAbort(Exception):
            pass

        try:
            with self.db.transaction():
                for item in normalized:
                    code = item["code"]
                    side_enum = item["side"]
                    if item["skip"]:
                        self.mark_preclose_order_skipped(
                            account, eff_date, code, side_enum, release_id=eff_rel
                        )
                        skipped.append(f"{code}:{side_enum.value}")
                        continue
                    if side_enum == OrderSide.BUY and code in protected_codes:
                        errors.append(f"{code}: 脱池保护态持仓禁止买入或加仓")
                        raise _BatchAbort()
                    orig = order_map.get((code, side_enum.value))
                    shares = int(item["shares"]) if item["shares"] is not None else (abs(orig.delta_shares) if orig else 0)
                    default_px = (
                        float(orig.suggested_limit_price)
                        if (orig and orig.suggested_limit_price and orig.suggested_limit_price > 0)
                        else (float(orig.ref_price) if orig else 0.0)
                    )
                    price = float(item["price"]) if item["price"] is not None else default_px
                    if shares <= 0 or price <= 0.0:
                        errors.append(f"{code}: 无效股数或成交价")
                        raise _BatchAbort()
                    note = item["note"] or "14:30建议单一键确认"
                    try:
                        rec = self.record_trade(
                            account=account,
                            trade_date=eff_date,
                            code=code,
                            side=side_enum,
                            shares=shares,
                            price=price,
                            custom_fee=item["custom_fee"],
                            note=note,
                            override_t1=item["override_t1"],
                            idempotency_key=item["idempotency_key"],
                            release_id=self.release_id,
                            _skip_auto_backup=True,
                        )
                        recorded.append(rec)
                        self._refresh_order_confirmation_row(
                            account=account,
                            trade_date=eff_date,
                            release_id=eff_rel,
                            code=code,
                            side=side_enum,
                        )
                    except Exception as exc:
                        errors.append(f"{code}: {exc}")
                        raise _BatchAbort() from exc
        except _BatchAbort:
            recorded = []
            skipped = []

        return {
            "trade_date": eff_date,
            "recorded": recorded,
            "skipped": skipped,
            "errors": errors,
        }

    def confirm_trades_batch(
        self,
        account: str,
        trade_date: str,
        entries: list[ConfirmOrderEntry],
        *,
        submission_batch_uuid: str = "",
        expected_active_release_id: int | None = None,
        override_t1: bool = False,
    ) -> ConfirmTradesResponse:
        """Structured P0 batch trade confirmation with release guard, idempotency, and confirmation sync."""
        if expected_active_release_id is not None:
            from astock_quant.service import QuantService
            from astock_quant.storage.releases import MissingActiveReleaseError, ReleaseRepository

            try:
                actual: int | None = QuantService.resolve_account_release(self.db, account).release_id
            except MissingActiveReleaseError:
                actual = ReleaseRepository(self.db).get_active_release_id()
            if actual is None or int(actual) != int(expected_active_release_id):
                raise ValueError(
                    f"活跃发布版本已变更（期望 release #{expected_active_release_id}，当前 #{actual}），请刷新后重试。"
                )

        eff_rel = int(expected_active_release_id if expected_active_release_id is not None else (self.release_id or 0))
        protected_codes = {
            it.code for it in self._collect_tracked_items(account=account) if getattr(it, "protected_holding", False)
        }
        existing_confs = self.db.list_order_confirmations(account, trade_date, release_id=eff_rel)
        planned_map: dict[tuple[str, OrderSide], int] | None = None
        if existing_confs:
            planned_map = {
                (c.code, c.side): int(c.remaining_shares)
                for c in existing_confs
                if c.status in ("pending", "partial")
            }

        prepared: list[ConfirmOrderEntry] = []
        for entry in entries:
            norm_code = normalize_code(entry.code)
            idemp = (entry.idempotency_key or "").strip() or (
                f"{submission_batch_uuid}:{norm_code}:{entry.side.value}" if submission_batch_uuid else None
            )
            wl = self.db.get_watchlist_item(norm_code)
            pos = self.db.get_position(account, norm_code)
            name = entry.name or (wl.name if wl else (pos.name if pos else norm_code))
            atype = entry.asset_type or (wl.asset_type if wl else (pos.asset_type if pos else detect_asset_type(norm_code)))
            prepared.append(
                entry.model_copy(
                    update={
                        "code": norm_code,
                        "name": name,
                        "asset_type": atype,
                        "idempotency_key": idemp,
                    }
                )
            )

        if prepared:
            self._maybe_auto_backup_before_write()

        with self.db.transaction():
            resp = self.ledger.confirm_trades_batch(
                account=account,
                trade_date=trade_date,
                entries=prepared,
                release_id=eff_rel if eff_rel > 0 else self.release_id,
                planned_shares_map=planned_map,
                protected_codes=protected_codes,
                override_t1=override_t1,
            )
            confs: list[OrderConfirmationRecord] = []
            for entry in prepared:
                confs.append(
                    self._refresh_order_confirmation_row(
                        account=account,
                        trade_date=trade_date,
                        release_id=eff_rel,
                        code=entry.code,
                        side=entry.side,
                    )
                )
        return resp.model_copy(update={"confirmations": confs})

    def skip_preclose_order(
        self,
        *,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        expected_active_release_id: int | None = None,
        reason: str = "",
    ) -> OrderConfirmationRecord:
        """Idempotently mark an actionable preclose order as skipped with release version guard."""
        from astock_quant.storage.releases import ReleaseRepository, RevisionConflictError

        if expected_active_release_id is not None:
            from astock_quant.service import QuantService
            from astock_quant.storage.releases import MissingActiveReleaseError

            try:
                actual: int | None = QuantService.resolve_account_release(self.db, account).release_id
            except MissingActiveReleaseError:
                actual = ReleaseRepository(self.db).get_active_release_id()
            if actual is None or int(actual) != int(expected_active_release_id):
                raise RevisionConflictError(
                    f"活跃发布版本已变更（期望 release #{expected_active_release_id}，当前 #{actual}），请刷新后重试。"
                )

        norm = normalize_code(code)
        eff_rel = int(
            expected_active_release_id
            if expected_active_release_id is not None
            else (self.release_id or 0)
        )
        with self.db.transaction():
            self.mark_preclose_order_skipped(
                account=account,
                trade_date=trade_date,
                code=norm,
                side=side,
                release_id=eff_rel,
            )
        rec = self.db.get_order_confirmation(account, trade_date, eff_rel, norm, side)
        if rec is None:
            rec = OrderConfirmationRecord(
                account=account,
                trade_date=trade_date,
                release_id=eff_rel,
                code=norm,
                side=side,
                suggested_shares=0,
                confirmed_shares=0,
                remaining_shares=0,
                status="skipped",
                trade_ids=[],
            )
        return rec
