"""模拟盘账本管理（持仓导入、现金调整、资金流水、成交流水与止损冷却）服务。"""

from __future__ import annotations

import csv
import hashlib
import logging
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

from astock_quant.config import FeeConfig
from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.symbol import detect_asset_type, normalize_code
from astock_quant.models import (
    AccountMeta,
    AccountSummary,
    AssetType,
    BrokerImportResult,
    CashFlowRecord,
    ExecutionShortfallItem,
    ExecutionShortfallReport,
    OrderSide,
    PaperAccountComparisonRow,
    Position,
    StopLossCooldown,
    TradeRecord,
)

logger = logging.getLogger(__name__)


class LedgerServiceMixin:
    """Account ledger writes, pre-write auto-backup, cash flows, and trade recording."""

    def _resolve_effective_backup_dir(self) -> Path:
        if self.db.db_path.resolve() == self.config.resolve_db_path().resolve():
            return self.config.resolve_backup_dir()
        return self.db.db_path.parent / "backups"

    def _maybe_auto_backup_before_write(self, *, force: bool = False) -> None:
        if not force and not getattr(self.config.database, "auto_backup_enabled", True):
            return
        today = today_cn_str()
        if not force and self.db.get_meta("last_auto_backup_date") == today:
            return
        try:
            self.db.create_ledger_backup(
                self._resolve_effective_backup_dir(),
                keep_count=self.config.database.backup_keep_count,
            )
            self.db.set_meta("last_auto_backup_date", today)
        except Exception as exc:
            logger.warning("Auto-backup before write failed: %s", exc)

    def import_position(
        self,
        account: str,
        code: str,
        name: str,
        asset_type: AssetType,
        shares: int,
        avg_cost: float,
        entry_date: str,
        set_cash: float | None = None,
        entry_atr: float = 0.0,
        peak_price: float | None = None,
        available_shares: int | None = None,
    ) -> Position:
        """Import/override a position through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        return self.ledger.import_position(
            account=account,
            code=code,
            name=name,
            asset_type=asset_type,
            shares=shares,
            avg_cost=avg_cost,
            entry_date=entry_date,
            set_cash=set_cash,
            entry_atr=entry_atr,
            peak_price=peak_price,
            available_shares=available_shares,
        )

    def adjust_cash(
        self,
        account: str,
        new_cash: float,
        new_initial_capital: float | None = None,
    ) -> None:
        """Adjust account cash through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.adjust_cash(
            account=account,
            new_cash=new_cash,
            new_initial_capital=new_initial_capital,
        )

    def reset_account(
        self,
        account: str,
        initial_capital: float | None = None,
    ) -> None:
        """Reset an account with forced immediate pre-write backup ignoring same-day cooldown (R3-5)."""
        self._maybe_auto_backup_before_write(force=True)
        self.ledger.reset_account(account=account, initial_capital=initial_capital)
        try:
            from astock_quant.services.etf_catchup_runner import clear_etf_catchup_state

            clear_etf_catchup_state(self.db, account)
        except Exception as exc:
            logger.debug("Clear ETF catch-up state skipped on reset: %s", exc)

    def update_account_fees(self, account: str, fees: FeeConfig) -> None:
        """Update account fee configuration through QuantService with automatic pre-write backup (R3-5)."""
        self._maybe_auto_backup_before_write()
        self.ledger.update_account_fees(account, fees)

    def get_account_summary(self, account: str = "paper") -> AccountSummary:
        positions = self.db.list_positions(account)
        prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.get_account_summary(account, prices)

    def _build_account_meta(self, row: dict) -> AccountMeta:
        from astock_quant.storage.releases import MissingActiveReleaseError, ReleaseRepository

        resolved_sk = str(row.get("strategy_key") or "")
        resolved_rid: int | None = row.get("release_id")
        resolved_vtag = ""
        try:
            repo = ReleaseRepository(self.db)
            if resolved_rid is not None:
                rel = repo.get_release(int(resolved_rid))
                if rel is not None:
                    resolved_sk = rel.strategy_key
                    resolved_rid = rel.release_id
                    resolved_vtag = rel.version_tag
            elif resolved_sk:
                rel = repo.get_active_release(strategy_key=resolved_sk)
                resolved_sk = rel.strategy_key
                resolved_rid = rel.release_id
                resolved_vtag = rel.version_tag
            else:
                rel = repo.get_active_release()
                resolved_sk = rel.strategy_key
                resolved_rid = rel.release_id
                resolved_vtag = rel.version_tag
        except MissingActiveReleaseError:
            if not resolved_sk:
                resolved_sk = self.config.strategy.scoring_mode
        return AccountMeta(
            account=row["account"],
            label=row["label"],
            account_type=row.get("account_type", "paper"),
            strategy_key=row.get("strategy_key"),
            release_id=row.get("release_id"),
            profile_name=row.get("profile_name"),
            auto_fill_mode=row.get("auto_fill_mode", "manual"),
            status=row.get("status", "active"),
            initial_capital=float(row["initial_capital"]),
            cash=float(row["cash"]),
            total_shares=float(row.get("total_shares", 0.0)),
            resolved_strategy_key=resolved_sk,
            resolved_release_id=resolved_rid,
            resolved_version_tag=resolved_vtag,
            created_at=str(row.get("created_at", "")),
            updated_at=str(row.get("updated_at", "")),
        )

    def list_account_metas(
        self,
        *,
        active_only: bool = False,
        account_type: str | None = None,
    ) -> list[AccountMeta]:
        self.ledger.init_default_accounts()
        rows = self.db.list_accounts(active_only=active_only, account_type=account_type)
        return [self._build_account_meta(r) for r in rows]

    def _validate_strategy_and_release(
        self,
        *,
        strategy_key: str | None = None,
        release_id: int | None = None,
    ) -> str | None:
        """Validate strategy_key and release_id against ReleaseRepository; return resolved strategy_key."""
        if not strategy_key and release_id is None:
            return strategy_key
        from astock_quant.storage.releases import ReleaseRepository

        repo = ReleaseRepository(self.db)
        if strategy_key and not repo.has_strategy(strategy_key):
            raise ValueError(f"未知策略线: {strategy_key!r}")
        if release_id is not None:
            rel = repo.get_release(int(release_id))
            if rel is None:
                raise ValueError(f"发布版本不存在: #{release_id}")
            if strategy_key and rel.strategy_key != strategy_key:
                raise ValueError(
                    f"发布版本 #{release_id} 属于策略线 {rel.strategy_key!r}，与指定策略线 {strategy_key!r} 不匹配"
                )
            if not strategy_key:
                strategy_key = rel.strategy_key
        return strategy_key

    def create_paper_account(
        self,
        *,
        account: str,
        label: str,
        initial_capital: float = 100000.0,
        strategy_key: str | None = None,
        release_id: int | None = None,
        profile_name: str | None = None,
        auto_fill_mode: str = "manual",
        fees: FeeConfig | None = None,
    ) -> AccountMeta:
        import re

        clean = str(account or "").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_-]{1,39}", clean):
            raise ValueError("账户标识需以小写字母开头，仅含小写字母、数字、下划线或连字符（2~40字符）")
        if clean == "live":
            raise ValueError("不可使用保留标识 live 创建模拟盘")
        strategy_key = self._validate_strategy_and_release(
            strategy_key=strategy_key,
            release_id=release_id,
        )
        eff_fees = fees or self.config.get_account_config("paper").fees
        self._maybe_auto_backup_before_write()
        row = self.db.create_paper_account(
            account=clean,
            label=label.strip() or clean,
            initial_capital=float(initial_capital),
            fees=eff_fees,
            strategy_key=strategy_key,
            release_id=release_id,
            profile_name=profile_name,
            auto_fill_mode=auto_fill_mode,
        )
        return self._build_account_meta(row)

    def update_account_config(
        self,
        account: str,
        *,
        label: str | None = None,
        strategy_key: str | None = None,
        clear_strategy_key: bool = False,
        release_id: int | None = None,
        clear_release_id: bool = False,
        profile_name: str | None = None,
        clear_profile_name: bool = False,
        auto_fill_mode: str | None = None,
        status: str | None = None,
    ) -> AccountMeta:
        eff_strategy_key = self._validate_strategy_and_release(
            strategy_key=strategy_key if (strategy_key and not clear_strategy_key) else None,
            release_id=release_id if (release_id is not None and not clear_release_id) else None,
        )
        self._maybe_auto_backup_before_write()
        row = self.db.update_account_config(
            account,
            label=label,
            strategy_key=eff_strategy_key if not clear_strategy_key else None,
            clear_strategy_key=clear_strategy_key,
            release_id=release_id,
            clear_release_id=clear_release_id,
            profile_name=profile_name,
            clear_profile_name=clear_profile_name,
            auto_fill_mode=auto_fill_mode,
            status=status,
        )
        return self._build_account_meta(row)

    def delete_paper_account(self, account: str) -> bool:
        self._maybe_auto_backup_before_write(force=True)
        return self.db.delete_paper_account(account)

    def compare_accounts(
        self,
        *,
        include_archived: bool = False,
    ) -> list[PaperAccountComparisonRow]:
        metas = self.list_account_metas(active_only=not include_archived)
        rows: list[PaperAccountComparisonRow] = []
        for meta in metas:
            summary = self.get_account_summary(meta.account)
            nav_df = self.db.list_nav(meta.account)
            max_dd = 0.0
            soak_days = 0
            latest_nav_date = ""
            if nav_df is not None and not nav_df.empty:
                soak_days = int(len(nav_df))
                latest_nav_date = str(nav_df.iloc[-1]["trade_date"])
                nav_series = nav_df["unit_nav"].astype(float)
                running_peak = nav_series.cummax()
                dd_series = (running_peak - nav_series) / running_peak.replace(0.0, 1.0)
                max_dd = float(dd_series.max()) if not dd_series.empty else 0.0
            trades = self.db.list_trades(meta.account, limit=10000)
            rows.append(
                PaperAccountComparisonRow(
                    account=meta.account,
                    label=meta.label,
                    account_type=meta.account_type,
                    strategy_key=meta.resolved_strategy_key,
                    version_tag=meta.resolved_version_tag,
                    profile_name=meta.profile_name or self.config.strategy.active_profile,
                    auto_fill_mode=meta.auto_fill_mode,
                    status=meta.status,
                    initial_capital=summary.initial_capital,
                    total_equity=summary.total_equity,
                    unit_nav=round(summary.unit_nav, 6),
                    total_pnl=summary.total_pnl,
                    total_pnl_pct=round(summary.total_pnl_pct, 6),
                    max_drawdown=round(max(0.0, max_dd), 6),
                    position_ratio=round(summary.position_ratio, 6),
                    position_count=len(summary.positions),
                    trade_count=len(trades),
                    soak_days=soak_days,
                    latest_nav_date=latest_nav_date,
                )
            )
        return rows

    def record_cash_flow(
        self,
        account: str,
        flow_date: str,
        amount: float,
        note: str = "",
    ) -> CashFlowRecord:
        self._maybe_auto_backup_before_write()
        positions = self.db.list_positions(account)
        latest_prices = self.db.get_latest_prices([p.code for p in positions]) if positions else {}
        return self.ledger.record_cash_flow(
            account=account,
            flow_date=flow_date,
            amount=amount,
            latest_prices=latest_prices,
            note=note,
        )

    def _compute_cooldown_until(self, trade_date: str, cooldown_days: int) -> str:
        days = max(1, int(cooldown_days))
        future_dates = self.db.list_trading_dates(start_date=trade_date)
        later = [d for d in future_dates if d > trade_date]
        if len(later) >= days:
            return later[days - 1]

        base_str = later[-1] if later else trade_date
        remaining = days - len(later)
        try:
            dt = date.fromisoformat(str(base_str)[:10])
        except ValueError:
            return str(trade_date)
        steps = 0
        while steps < remaining:
            dt += timedelta(days=1)
            if dt.weekday() < 5:
                steps += 1
        return dt.isoformat()

    def _is_hard_stop_sell(
        self,
        norm_code: str,
        trade_date: str,
        sell_price: float,
        pos: Position | None,
        note: str,
    ) -> bool:
        upper_note = str(note or "").upper()
        if "硬止损" in str(note or "") or "HARD_STOP" in upper_note:
            return True
        if pos is None or pos.avg_cost <= 0.0:
            return False

        eff_config = self.config.resolve_effective_config()
        profile = eff_config.active_risk_profile
        eff_entry_atr = float(pos.entry_atr) if pos.entry_atr > 0.0 else 0.0
        if eff_entry_atr <= 0.0:
            df = self.get_symbol_bars(norm_code, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                eff_entry_atr = max(0.0, float(df.iloc[-1]["atr_raw"]))
        entry_atr_pct = (eff_entry_atr / pos.avg_cost) if eff_entry_atr > 0.0 else 0.0
        if entry_atr_pct > 0.0:
            hard_min = float(getattr(profile, "hard_stop_min_pct", 0.04))
            hard_dist = min(
                float(profile.hard_stop_pct),
                max(hard_min, float(profile.hard_stop_atr_mult) * entry_atr_pct),
            )
        else:
            hard_dist = float(profile.hard_stop_pct)
        hard_stop_price = round(max(0.001, pos.avg_cost * (1.0 - hard_dist)), 4)
        return float(sell_price) <= hard_stop_price + 1e-9

    def record_trade(
        self,
        account: str,
        trade_date: str,
        code: str,
        side: OrderSide,
        shares: int,
        price: float,
        name: str = "",
        entry_atr: float = 0.0,
        custom_fee: float | None = None,
        note: str = "",
        override_t1: bool = False,
        *,
        idempotency_key: str | None = None,
        release_id: int | None = None,
        _skip_auto_backup: bool = False,
    ) -> TradeRecord:
        if not _skip_auto_backup:
            self._maybe_auto_backup_before_write()
        eff_config = self.config.resolve_effective_config()
        norm = normalize_code(code)
        wl = self.db.get_watchlist_item(norm)
        pos = self.db.get_position(account, norm)
        resolved_name = name or (wl.name if wl else (pos.name if pos else norm))
        atype = wl.asset_type if wl else (pos.asset_type if pos else detect_asset_type(norm))
        if entry_atr <= 0 and side == OrderSide.BUY:
            df = self.get_symbol_bars(norm, end_date=trade_date, include_indicators=True)
            if not df.empty and pd.notna(df.iloc[-1].get("atr_raw")):
                entry_atr = float(df.iloc[-1]["atr_raw"])
        cooldown_days = int(getattr(eff_config.strategy, "stop_loss_cooldown_days", 0))
        is_hard_stop = (
            side == OrderSide.SELL
            and cooldown_days > 0
            and self._is_hard_stop_sell(norm, trade_date, price, pos, note)
        )
        cooldown_until = self._compute_cooldown_until(trade_date, cooldown_days) if is_hard_stop else ""
        eff_release_id = release_id if release_id is not None else self.release_id
        with self.db.transaction():
            trade_rec = self.ledger.record_trade(
                account=account,
                trade_date=trade_date,
                code=norm,
                name=resolved_name,
                asset_type=atype,
                side=side,
                shares=shares,
                price=price,
                entry_atr=entry_atr,
                custom_fee=custom_fee,
                note=note,
                override_t1=override_t1,
                idempotency_key=idempotency_key,
                release_id=eff_release_id,
            )
            if is_hard_stop:
                self.db.upsert_stop_loss_cooldown(
                    StopLossCooldown(
                        account=account,
                        code=norm,
                        trigger_date=trade_date,
                        cooldown_until=cooldown_until,
                        reason=note or f"硬止损卖出触发 {cooldown_days} 交易日冷却",
                    )
                )
        return trade_rec

    def compute_execution_shortfall(
        self,
        account: str = "paper",
        start_date: str | None = None,
        end_date: str | None = None,
        mode: str | None = None,
    ) -> ExecutionShortfallReport:
        """Compare saved shadow signal orders against actual recorded trades (P0-3)."""
        eff_end = str(end_date or today_cn_str())[:10]
        if start_date:
            eff_start = str(start_date)[:10]
        else:
            try:
                eff_start = (date.fromisoformat(eff_end) - timedelta(days=90)).isoformat()
            except ValueError:
                eff_start = "2000-01-01"

        reports = self.db.list_signal_reports(account, start_date=eff_start, end_date=eff_end, mode=mode)
        by_date: dict[str, dict] = {}
        for rep in reports:
            td = str(rep.get("as_of_date") or rep.get("trade_date") or "")[:10]
            if not td:
                continue
            rep_mode = str(rep.get("mode") or "").lower()
            existing = by_date.get(td)
            if existing is None or (str(existing.get("mode") or "").lower() != "preclose" and rep_mode == "preclose"):
                by_date[td] = rep

        planned_map: dict[tuple[str, str, str], dict] = {}
        for td, rep in sorted(by_date.items()):
            for o in rep.get("orders") or []:
                if not isinstance(o, dict) or not o.get("executable", False):
                    continue
                side_raw = str(o.get("side") or "").upper()
                if side_raw not in ("BUY", "SELL"):
                    continue
                delta_sh = abs(int(o.get("delta_shares") or 0))
                if delta_sh <= 0:
                    continue
                try:
                    code = normalize_code(str(o.get("code") or ""))
                except ValueError:
                    continue
                ref_px = float(o.get("ref_price") or o.get("suggested_limit_price") or 0.0)
                planned_map[(td, code, side_raw)] = {
                    "name": str(o.get("name") or code),
                    "suggested_shares": delta_sh,
                    "ref_price": ref_px,
                }

        all_trades = self.db.list_trades(account, limit=5000)
        actual_map: dict[tuple[str, str, str], dict] = {}
        for tr in all_trades:
            td = str(tr.trade_date)[:10]
            if td < eff_start or td > eff_end:
                continue
            key = (td, tr.code, tr.side.value)
            agg = actual_map.setdefault(
                key,
                {"name": tr.name, "shares": 0, "gross": 0.0, "fee": 0.0},
            )
            agg["shares"] += int(tr.shares)
            agg["gross"] += float(tr.gross_amount)
            agg["fee"] += float(tr.total_fee)

        items: list[ExecutionShortfallItem] = []
        matched_cnt = 0
        partial_cnt = 0
        missed_cnt = 0
        unplanned_cnt = 0
        total_notional = 0.0
        total_fees = 0.0
        weighted_slip_num = 0.0
        weighted_total_num = 0.0

        for key in sorted(planned_map.keys()):
            td, code, side_s = key
            plan = planned_map[key]
            act = actual_map.get(key)
            side_enum = OrderSide(side_s)
            ref_px = float(plan["ref_price"])
            sug_sh = int(plan["suggested_shares"])
            if act is None or int(act["shares"]) <= 0:
                missed_cnt += 1
                items.append(
                    ExecutionShortfallItem(
                        trade_date=td,
                        code=code,
                        name=str(plan["name"]),
                        side=side_enum,
                        suggested_shares=sug_sh,
                        filled_shares=0,
                        ref_price=round(ref_px, 4),
                        avg_fill_price=0.0,
                        slippage_bps=0.0,
                        explicit_fee=0.0,
                        total_cost_bps=0.0,
                        status="missed",
                        note="未执行信号单",
                    )
                )
                continue

            fill_sh = int(act["shares"])
            gross = float(act["gross"])
            fee = float(act["fee"])
            avg_px = (gross / fill_sh) if fill_sh > 0 else 0.0
            if ref_px > 0.0 and avg_px > 0.0:
                slip_bps = (
                    ((avg_px - ref_px) / ref_px) * 10000.0
                    if side_enum == OrderSide.BUY
                    else ((ref_px - avg_px) / ref_px) * 10000.0
                )
            else:
                slip_bps = 0.0
            fee_bps = (fee / gross) * 10000.0 if gross > 0.0 else 0.0
            tot_bps = slip_bps + fee_bps
            if fill_sh >= sug_sh:
                status = "matched"
                matched_cnt += 1
            else:
                status = "partial"
                partial_cnt += 1
            total_notional += gross
            total_fees += fee
            weighted_slip_num += slip_bps * gross
            weighted_total_num += tot_bps * gross
            items.append(
                ExecutionShortfallItem(
                    trade_date=td,
                    code=code,
                    name=str(plan["name"] or act["name"]),
                    side=side_enum,
                    suggested_shares=sug_sh,
                    filled_shares=fill_sh,
                    ref_price=round(ref_px, 4),
                    avg_fill_price=round(avg_px, 4),
                    slippage_bps=round(slip_bps, 2),
                    explicit_fee=round(fee, 2),
                    total_cost_bps=round(tot_bps, 2),
                    status=status,
                )
            )

        for key in sorted(actual_map.keys()):
            if key in planned_map:
                continue
            td, code, side_s = key
            act = actual_map[key]
            fill_sh = int(act["shares"])
            gross = float(act["gross"])
            fee = float(act["fee"])
            avg_px = (gross / fill_sh) if fill_sh > 0 else 0.0
            unplanned_cnt += 1
            items.append(
                ExecutionShortfallItem(
                    trade_date=td,
                    code=code,
                    name=str(act["name"]),
                    side=OrderSide(side_s),
                    suggested_shares=0,
                    filled_shares=fill_sh,
                    ref_price=0.0,
                    avg_fill_price=round(avg_px, 4),
                    slippage_bps=0.0,
                    explicit_fee=round(fee, 2),
                    total_cost_bps=round((fee / gross) * 10000.0, 2) if gross > 0.0 else 0.0,
                    status="unplanned",
                    note="计划外手工成交",
                )
            )

        sig_cnt = len(planned_map)
        fill_rate = ((matched_cnt + partial_cnt) / sig_cnt) if sig_cnt > 0 else 0.0
        w_slip = (weighted_slip_num / total_notional) if total_notional > 0.0 else 0.0
        w_tot = (weighted_total_num / total_notional) if total_notional > 0.0 else 0.0
        return ExecutionShortfallReport(
            account=account,
            start_date=eff_start,
            end_date=eff_end,
            signal_order_count=sig_cnt,
            matched_count=matched_cnt,
            partial_count=partial_cnt,
            missed_count=missed_cnt,
            unplanned_count=unplanned_cnt,
            fill_rate=round(fill_rate, 4),
            total_filled_notional=round(total_notional, 2),
            total_explicit_fees=round(total_fees, 2),
            weighted_slippage_bps=round(w_slip, 2),
            weighted_total_cost_bps=round(w_tot, 2),
            items=items,
        )

    def import_broker_trades_csv(
        self,
        account: str,
        csv_path: str | Path,
        *,
        dry_run: bool = False,
        override_t1: bool = False,
    ) -> BrokerImportResult:
        """Import trades from common Chinese broker CSV statements with idempotent deduplication (P2-2)."""
        path = Path(csv_path)
        if not path.exists():
            raise FileNotFoundError(f"交割单 CSV 不存在: {path}")

        text = ""
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                text = path.read_text(encoding=enc)
                break
            except UnicodeDecodeError:
                continue
        if not text:
            raise ValueError(f"无法解码交割单 CSV: {path}")

        reader = csv.DictReader(text.splitlines())
        if not reader.fieldnames:
            raise ValueError("CSV 缺少表头")

        def _pick(row: dict[str, str], keys: tuple[str, ...]) -> str:
            for k in keys:
                for col, val in row.items():
                    if col and col.strip() == k and val is not None:
                        return str(val).strip()
            return ""

        def _norm_date(raw: str) -> str:
            s = raw.strip().replace("/", "-").replace(".", "-")
            if len(s) == 8 and s.isdigit():
                return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
            return s[:10]

        def _parse_side(raw: str) -> OrderSide | None:
            s = raw.strip().upper()
            if any(k in s for k in ("买入", "买", "BUY")):
                return OrderSide.BUY
            if any(k in s for k in ("卖出", "卖", "SELL")):
                return OrderSide.SELL
            return None

        def _parse_float(raw: str) -> float:
            s = raw.strip().replace(",", "")
            if not s:
                return 0.0
            try:
                return float(s)
            except ValueError:
                return 0.0

        parsed_rows: list[dict] = []
        total_rows = 0
        skipped_invalid = 0
        errors: list[str] = []

        for idx, row in enumerate(reader, start=2):
            total_rows += 1
            raw_date = _pick(row, ("成交日期", "发生日期", "交易日期", "日期", "trade_date"))
            raw_code = _pick(row, ("证券代码", "股票代码", "代码", "code"))
            raw_name = _pick(row, ("证券名称", "股票名称", "名称", "name"))
            raw_side = _pick(row, ("买卖标志", "操作", "业务名称", "方向", "买卖", "side"))
            raw_shares = _pick(row, ("成交数量", "发生数量", "数量", "shares"))
            raw_price = _pick(row, ("成交均价", "成交价格", "成交价", "价格", "price"))
            deal_id = _pick(row, ("成交编号", "合同编号", "委托编号", "deal_id"))

            side = _parse_side(raw_side)
            if side is None:
                skipped_invalid += 1
                continue
            td = _norm_date(raw_date)
            try:
                date.fromisoformat(td)
                code = normalize_code(raw_code)
            except ValueError as exc:
                skipped_invalid += 1
                errors.append(f"第{idx}行格式无效: {exc}")
                continue
            shares = abs(int(round(_parse_float(raw_shares))))
            price = _parse_float(raw_price)
            if shares <= 0 or price <= 0.0:
                skipped_invalid += 1
                errors.append(f"第{idx}行数量或价格无效: shares={raw_shares}, price={raw_price}")
                continue

            total_fee_raw = _pick(row, ("总费用", "total_fee"))
            if total_fee_raw:
                custom_fee: float | None = max(0.0, _parse_float(total_fee_raw))
            else:
                comm = _parse_float(_pick(row, ("手续费", "佣金", "净佣金")))
                stamp = _parse_float(_pick(row, ("印花税",)))
                trans = _parse_float(_pick(row, ("过户费",)))
                fee_sum = comm + stamp + trans
                custom_fee = round(fee_sum, 2) if fee_sum > 0.0 else None

            sig_str = f"{account}|{td}|{code}|{side.value}|{shares}|{price:.4f}|{deal_id or idx}"
            idem_key = "broker_csv:" + hashlib.sha1(sig_str.encode("utf-8")).hexdigest()[:20]
            parsed_rows.append(
                {
                    "trade_date": td,
                    "code": code,
                    "name": raw_name,
                    "side": side,
                    "shares": shares,
                    "price": price,
                    "custom_fee": custom_fee,
                    "idempotency_key": idem_key,
                    "line": idx,
                }
            )

        parsed_rows.sort(key=lambda r: (r["trade_date"], r["line"]))

        imported = 0
        skipped_dup = 0
        existing_keys: set[str] = set()
        for tr in self.db.list_trades(account, limit=10000):
            if tr.idempotency_key:
                existing_keys.add(tr.idempotency_key)

        if not dry_run and parsed_rows:
            self._maybe_auto_backup_before_write()

        for r in parsed_rows:
            if r["idempotency_key"] in existing_keys:
                skipped_dup += 1
                continue
            if dry_run:
                imported += 1
                existing_keys.add(r["idempotency_key"])
                continue
            try:
                self.record_trade(
                    account=account,
                    trade_date=r["trade_date"],
                    code=r["code"],
                    side=r["side"],
                    shares=r["shares"],
                    price=r["price"],
                    name=r["name"],
                    custom_fee=r["custom_fee"],
                    note="broker_csv_import",
                    override_t1=override_t1,
                    idempotency_key=r["idempotency_key"],
                    _skip_auto_backup=True,
                )
                imported += 1
                existing_keys.add(r["idempotency_key"])
            except Exception as exc:
                skipped_invalid += 1
                errors.append(f"第{r['line']}行写入失败 ({r['code']} {r['side'].value}): {exc}")

        return BrokerImportResult(
            account=account,
            csv_path=str(path),
            total_rows=total_rows,
            imported_count=imported,
            skipped_duplicate_count=skipped_dup,
            skipped_invalid_count=skipped_invalid,
            dry_run=dry_run,
            errors=errors[:50],
        )
