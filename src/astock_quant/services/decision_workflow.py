"""多账户联合决策、模拟盘自动成交与每日工作流编排 Mixin。"""

from __future__ import annotations

import logging
from typing import Any

from astock_quant.models import (
    AssetType,
    DailyWorkflowResult,
    DecisionReport,
    RealtimeQuote,
    WatchlistItem,
)

logger = logging.getLogger(__name__)


class DecisionWorkflowMixin:
    """Paper auto-fill, dual-account decision sharing, and daily workflow orchestration."""

    def auto_fill_paper_orders(
        self,
        account: str,
        report: DecisionReport,
        *,
        mode: str,
    ) -> list[Any]:
        """Auto-fill executable orders for paper accounts configured with preclose_ref or review_close."""
        from astock_quant.models import OrderSide

        acct_row = self.db.get_account(account)
        if acct_row is None:
            return []
        if str(acct_row.get("account_type") or "paper") != "paper":
            return []

        af_mode = str(acct_row.get("auto_fill_mode") or "manual").strip().lower()
        if mode == "preclose":
            if af_mode != "preclose_ref":
                return []
            if report.is_intraday_preview:
                return []
        elif mode == "review":
            if af_mode != "review_close":
                return []
        else:
            return []

        actionable = [
            o for o in report.orders
            if o.executable and o.delta_shares != 0 and o.side is not None
        ]
        if not actionable:
            return []

        # Execute SELLs before BUYs so proceeds are available for buys.
        actionable.sort(key=lambda o: (0 if o.side == OrderSide.SELL else 1, o.code))
        trade_date = str(report.as_of_date)[:10]
        eff_rel = int(report.release_id or self.release_id or 0)
        mode_label = "尾盘参考价" if af_mode == "preclose_ref" else "盘后收盘价"

        conf_map = {
            (c.code, c.side): c
            for c in self.db.list_order_confirmations(account, trade_date, release_id=eff_rel)
        }
        existing_trades = self.db.list_trades_on_date(account, trade_date)
        existing_idemp = {
            str(t.idempotency_key)
            for t in existing_trades
            if getattr(t, "idempotency_key", None)
        }

        filled_records: list[Any] = []
        skipped_notes: list[str] = []
        for order in actionable:
            assert order.side is not None
            conf = conf_map.get((order.code, order.side))
            if conf is not None and conf.status in ("filled", "skipped"):
                continue

            idemp_key = f"autofill:{af_mode}:{account}:{trade_date}:{eff_rel}:{order.code}:{order.side.value}"
            if idemp_key in existing_idemp:
                continue

            shares = abs(int(order.delta_shares))
            if af_mode == "preclose_ref":
                price = (
                    float(order.suggested_limit_price)
                    if (order.suggested_limit_price and order.suggested_limit_price > 0)
                    else float(order.ref_price)
                )
            else:
                price = float(order.ref_price)

            if shares <= 0 or price <= 0.0:
                continue

            try:
                rec = self.record_trade(
                    account=account,
                    trade_date=trade_date,
                    code=order.code,
                    side=order.side,
                    shares=shares,
                    price=price,
                    name=order.name,
                    note=f"模拟盘自动入账（{mode_label}）",
                    idempotency_key=idemp_key,
                    release_id=eff_rel if eff_rel > 0 else self.release_id,
                    _skip_auto_backup=True,
                )
                filled_records.append(rec)
                existing_idemp.add(idemp_key)
                if mode == "preclose":
                    self._refresh_order_confirmation_row(
                        account=account,
                        trade_date=trade_date,
                        release_id=eff_rel,
                        code=order.code,
                        side=order.side,
                        suggested_shares=shares,
                    )
            except Exception as exc:
                logger.warning(
                    "Auto-fill skipped for %s %s %s (%s): %s",
                    account,
                    order.code,
                    order.side.value,
                    af_mode,
                    exc,
                )
                skipped_notes.append(f"{order.code}({exc})")

        if filled_records:
            if mode == "review":
                latest_prices = {
                    s.code: float(s.price) for s in report.signals if float(s.price) > 0.0
                }
                for o in report.orders:
                    if o.code not in latest_prices and float(o.ref_price) > 0.0:
                        latest_prices[o.code] = float(o.ref_price)
                if latest_prices:
                    try:
                        self.ledger.record_nav_snapshot(account, trade_date, latest_prices)
                    except Exception as exc:
                        logger.warning("Failed to refresh NAV after review auto-fill for %s: %s", account, exc)
            report.notes.append(
                f"模拟盘自动入账（{mode_label}）：已自动成交 {len(filled_records)} 笔。"
            )
        if skipped_notes:
            report.notes.append(
                f"模拟盘自动入账部分跳过：{'；'.join(skipped_notes[:4])}"
            )
        return filled_records

    def generate_dual_decisions(
        self,
        accounts: list[str] | None = None,
        mode: str = "preclose",
        profile_name: str | None = None,
        save_report: bool = True,
        update_nav: bool = True,
        notify: bool = False,
        *,
        auto_sync: bool = True,
        auto_fill_paper: bool = True,
        reference_date: str | None = None,
        force_data_gate: bool = False,
        allow_degraded_data: bool = False,
    ) -> dict[str, DecisionReport]:
        """Generate decisions for multiple accounts (default all active accounts), grouped by bound strategy/release."""
        from astock_quant.service import QuantService
        from astock_quant.storage.releases import MissingActiveReleaseError

        if mode not in ("review", "preclose"):
            raise ValueError(f"Unsupported decision mode: {mode!r}")

        if accounts is None:
            active_rows = self.db.list_accounts(active_only=True)
            target_accounts = [str(r["account"]) for r in active_rows] or ["paper"]
        else:
            target_accounts = list(dict.fromkeys(accounts))
        if not target_accounts:
            return {}

        eff_force_gate = bool(force_data_gate or allow_degraded_data)

        # Group accounts by their bound release so accounts sharing a strategy reuse one MarketContext.
        groups: dict[int | None, list[str]] = {}
        group_services: dict[int | None, Any] = {}
        for acct in target_accounts:
            acct_row = self.db.get_account(acct)
            has_explicit_binding = bool(
                acct_row and (acct_row.get("release_id") is not None or acct_row.get("strategy_key"))
            )
            if self.release_id is None and not has_explicit_binding:
                rel_key: int | None = None
            else:
                try:
                    rel = QuantService.resolve_account_release(self.db, acct)
                    rel_key = int(rel.release_id)
                except MissingActiveReleaseError:
                    rel_key = self.release_id

            if rel_key not in groups:
                groups[rel_key] = []
                if rel_key is None or rel_key == self.release_id:
                    group_services[rel_key] = self
                else:
                    g_svc = QuantService.for_account(self.db, self.config, acct)
                    g_svc.market_data.provider = self.market_data.provider
                    group_services[rel_key] = g_svc
            groups[rel_key].append(acct)

        # If multiple strategy groups run in preclose mode, fetch realtime quotes once across all groups.
        shared_quotes: dict[str, RealtimeQuote] | None = None
        if mode == "preclose" and len(groups) > 1:
            all_items_map: dict[str, WatchlistItem] = {}
            all_bench_codes: list[str] = []
            for rel_key, acct_list in groups.items():
                g_svc = group_services[rel_key]
                g_items: list[WatchlistItem] = []
                for acct in acct_list:
                    for it in g_svc._collect_tracked_items(account=acct):
                        if it.code not in all_items_map:
                            all_items_map[it.code] = it
                        g_items.append(it)
                _, b_codes = g_svc._collect_benchmark_codes(g_items)
                for bc in b_codes:
                    if bc not in all_bench_codes:
                        all_bench_codes.append(bc)
            bench_items = [
                WatchlistItem(
                    code=bc,
                    name=bc,
                    asset_type=AssetType.INDEX,
                    limit_pct=0.10,
                    use_market_regime=False,
                )
                for bc in all_bench_codes
            ]
            try:
                shared_quotes = self.market_data.fetch_realtime_quotes(
                    [*bench_items, *all_items_map.values()]
                )
            except Exception as exc:
                logger.warning("Shared realtime quote prefetch failed across multi-strategy groups: %s", exc)
                shared_quotes = None

        reports: dict[str, DecisionReport] = {}
        did_sync = False
        for rel_key, acct_list in groups.items():
            g_svc = group_services[rel_key]
            g_eff_config = g_svc.config.resolve_effective_config()
            union_items: list[WatchlistItem] = []
            seen_codes: set[str] = set()
            for acct in acct_list:
                for item in g_svc._collect_tracked_items(account=acct):
                    if item.code not in seen_codes:
                        union_items.append(item)
                        seen_codes.add(item.code)

            shared_ctx = g_svc._prepare_decision_market_context(
                items=union_items,
                mode=mode,
                eff_config=g_eff_config,
                auto_sync=(auto_sync and mode == "review" and not did_sync),
                auto_sync_stale=auto_sync,
                prefetched_quotes=shared_quotes,
                save_report=save_report,
                record_snapshots=(not did_sync),
                reference_date=reference_date,
                force_data_gate=eff_force_gate,
            )
            did_sync = True

            for acct in acct_list:
                acct_row = self.db.get_account(acct)
                eff_profile = profile_name
                if eff_profile is None and acct_row and acct_row.get("profile_name"):
                    eff_profile = str(acct_row["profile_name"])
                rep = g_svc.generate_decision(
                    account=acct,
                    mode=mode,
                    profile_name=eff_profile,
                    save_report=save_report,
                    update_nav=update_nav,
                    notify=notify,
                    auto_sync=False,
                    auto_sync_stale=auto_sync,
                    record_snapshots=False,
                    reference_date=reference_date,
                    force_data_gate=eff_force_gate,
                    _market_context=shared_ctx,
                )
                if auto_fill_paper and save_report:
                    g_svc.auto_fill_paper_orders(acct, rep, mode=mode)
                reports[acct] = rep
        return reports

    def run_daily_workflow(
        self,
        slot: str,
        *,
        run_date: str | None = None,
        accounts: list[str] | None = None,
        profile_name: str | None = None,
        notify: bool = True,
        force: bool = False,
    ) -> DailyWorkflowResult:
        """Delegate daily automated preclose/review execution with trading-day gate."""
        from astock_quant.scheduler.daily_runner import run_daily_workflow as _run_daily

        return _run_daily(
            self,
            slot=slot,
            run_date=run_date,
            accounts=accounts,
            profile_name=profile_name,
            notify=notify,
            force=force,
        )
