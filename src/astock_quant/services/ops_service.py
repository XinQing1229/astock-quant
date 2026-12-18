"""数据质量审计、数据快照导出与数据库备份/恢复/清理运维服务。"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from astock_quant.core.time_utils import today_cn_str
from astock_quant.data.quality import audit_database_quality, audit_preclose_readiness
from astock_quant.data.symbol import normalize_code
from astock_quant.models import DataQualityReport

logger = logging.getLogger(__name__)


class OpsServiceMixin:
    """Data quality audits, storage backfill, backups, snapshots, restore, prune & vacuum."""

    def _resolve_audit_benchmark_code(self) -> str:
        is_etf_rotation = (
            getattr(self, "strategy_key", None) == "etf_rotation"
            or self.config.strategy.scoring_mode == "etf_rotation"
        )
        if is_etf_rotation:
            try:
                from astock_quant.services.etf_research_adapter import (
                    build_etf_config_from_app_config,
                )

                etf_bench = build_etf_config_from_app_config(self.config).meta.benchmark_code
                if etf_bench:
                    return normalize_code(etf_bench)
            except (ImportError, ValueError, TypeError, AttributeError, KeyError) as exc:
                logger.debug("Failed to resolve ETF audit benchmark, falling back to market benchmark: %s", exc)
        return normalize_code(self.config.market.benchmark_code, is_index=True)

    def _resolve_audit_tracked_codes(self) -> list[str] | None:
        if getattr(self, "_tracked_items", None) is not None and hasattr(self, "list_tracked_items"):
            return [it.code for it in self.list_tracked_items()]
        return None

    def audit_data_quality(self, codes: list[str] | None = None) -> DataQualityReport:
        bench = self._resolve_audit_benchmark_code()
        tracked_codes = self._resolve_audit_tracked_codes()
        return audit_database_quality(
            self.db,
            codes=codes,
            benchmark_code=bench,
            tracked_codes=tracked_codes,
        )

    def audit_preclose_readiness(self, reference_date: str | None = None) -> DataQualityReport:
        bench = self._resolve_audit_benchmark_code()
        eff_ref = (reference_date or today_cn_str())[:10]
        return audit_preclose_readiness(self.db, reference_date=eff_ref, benchmark_code=bench)

    def backfill_storage(self, fetch_provider_ca: bool = False) -> dict[str, Any]:
        return self.market_data.backfill_corporate_actions(fetch_provider=fetch_provider_ca)

    def backup_database(self, dest_path: Path | str | None = None) -> Path:
        if dest_path is not None:
            return self.db.backup_to(dest_path)
        return self.db.create_rolling_backup(
            self._resolve_effective_backup_dir(),
            keep_count=self.config.database.backup_keep_count,
        )

    def prune_old_signal_reports(
        self,
        keep_days: int = 90,
        reference_date: str | None = None,
    ) -> int:
        return self.db.prune_old_signal_reports(
            keep_days=keep_days,
            reference_date=reference_date,
        )

    def export_bars_parquet(
        self,
        dest_dir: Path | str,
        codes: list[str] | None = None,
        per_symbol: bool = False,
    ) -> dict[str, str]:
        norm_codes = [normalize_code(c) for c in codes] if codes else None
        return self.db.export_bars_to_parquet(
            dest_dir=dest_dir,
            codes=norm_codes,
            per_symbol=per_symbol,
        )

    def export_data_snapshot(
        self,
        dest_dir: Path | str,
        *,
        as_of_date: str | None = None,
        codes: list[str] | None = None,
        per_symbol: bool = False,
    ) -> dict[str, Any]:
        norm_codes = [normalize_code(c) for c in codes] if codes else None
        return self.db.export_data_snapshot(
            dest_dir=dest_dir,
            as_of_date=as_of_date,
            codes=norm_codes,
            per_symbol=per_symbol,
        )

    def restore_database(self, backup_path: Path | str) -> dict[str, Any]:
        """Verify backup integrity, save a pre-restore copy, and restore SQLite DB (R2-2)."""
        from astock_quant.storage.maintenance import restore_database_from_backup

        return restore_database_from_backup(
            self.db.db_path,
            backup_path,
            safety_backup_dir=self._resolve_effective_backup_dir(),
        )

    def prune_database(
        self,
        *,
        keep_signal_days: int = 90,
        keep_intraday_days: int = 30,
        reference_date: str | None = None,
    ) -> dict[str, int]:
        """Prune expired rows from daily_signals and intraday_snapshots (R2-2)."""
        from astock_quant.storage.maintenance import prune_ephemeral_tables

        return prune_ephemeral_tables(
            self.db.db_path,
            keep_signal_days=keep_signal_days,
            keep_intraday_days=keep_intraday_days,
            reference_date=reference_date,
        )

    def vacuum_database(self) -> dict[str, Any]:
        """Checkpoint WAL and run VACUUM + ANALYZE on SQLite DB (R2-2)."""
        from astock_quant.storage.maintenance import vacuum_sqlite_database

        return vacuum_sqlite_database(self.db.db_path)

    def check_database_health(self) -> dict[str, Any]:
        """Run lightweight health check on SQLite DB, schema, and core tables (R2-2)."""
        from astock_quant.storage.maintenance import verify_sqlite_file

        ok, check_msg = verify_sqlite_file(self.db.db_path, full_check=False)
        db_size = self.db.db_path.stat().st_size if self.db.db_path.exists() else 0
        wal_path = Path(f"{self.db.db_path}-wal")
        wal_size = wal_path.stat().st_size if wal_path.exists() else 0
        stats = self.db.get_table_stats()
        return {
            "db_path": str(self.db.db_path),
            "quick_check_ok": ok,
            "quick_check": check_msg,
            "schema_version": self.db.get_schema_version(),
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latest_trading_date": self.db.get_latest_trading_date() or "",
            "table_stats": stats,
        }

    def run_premarket_check(
        self,
        *,
        run_date: str | None = None,
        notify: bool = False,
    ) -> dict[str, Any]:
        """Run fail-closed premarket data & trading calendar self-check (P2-2)."""
        from astock_quant.scheduler.daily_runner import run_premarket_check as _run_premarket

        return _run_premarket(self, run_date=run_date, notify=notify)

    def run_unfilled_reminder(
        self,
        *,
        run_date: str | None = None,
        accounts: list[str] | None = None,
        notify: bool = False,
    ) -> dict[str, Any]:
        """Run fail-closed post-14:30 unfilled order confirmation reminder (P2-2)."""
        from astock_quant.scheduler.daily_runner import run_unfilled_reminder as _run_unfilled

        return _run_unfilled(self, run_date=run_date, accounts=accounts, notify=notify)
