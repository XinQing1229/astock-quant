"""证券元数据、PIT 股票池快照、证券状态历史与同步状态仓储。"""

from __future__ import annotations

import sqlite3

from astock_quant.core.time_utils import now_cn_iso
from astock_quant.models import (
    AssetType,
    EarningsForecastEvent,
    InstrumentMeta,
    RestrictedUnlockEvent,
    SecurityStatusRecord,
    SyncState,
    UniverseSnapshotRow,
)


def _now_iso() -> str:
    return now_cn_iso()


class UniverseMetaRepoMixin:
    """Instruments, PIT universe snapshots, security status history, and sync state."""

    @staticmethod
    def _row_to_instrument(r: sqlite3.Row) -> InstrumentMeta:
        keys = r.keys()
        return InstrumentMeta(
            code=r["code"],
            name=r["name"],
            asset_type=AssetType(r["asset_type"]),
            exchange=r["exchange"],
            board=r["board"],
            limit_pct=float(r["limit_pct"]),
            price_tick=float(r["price_tick"]),
            is_st=bool(r["is_st"]),
            list_date=r["list_date"],
            delist_date=r["delist_date"],
            industry=r["industry"],
            benchmark_code=r["benchmark_code"],
            float_mv=float(r["float_mv"]) if "float_mv" in keys and r["float_mv"] is not None else 0.0,
            fundamental_risk=bool(r["fundamental_risk"]) if "fundamental_risk" in keys else False,
            fundamental_risk_reason=str(r["fundamental_risk_reason"]) if "fundamental_risk_reason" in keys and r["fundamental_risk_reason"] is not None else "",
            updated_at=r["updated_at"],
        )

    def upsert_instrument(
        self,
        meta: InstrumentMeta,
        overwrite_manual_fields: bool = False,
    ) -> None:
        now = _now_iso()
        with self.transaction() as conn:
            if overwrite_manual_fields:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        code, name, asset_type, exchange, board, limit_pct, price_tick,
                        is_st, list_date, delist_date, industry, benchmark_code,
                        float_mv, fundamental_risk, fundamental_risk_reason, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = excluded.name,
                        asset_type = excluded.asset_type,
                        exchange = excluded.exchange,
                        board = excluded.board,
                        limit_pct = excluded.limit_pct,
                        price_tick = excluded.price_tick,
                        is_st = excluded.is_st,
                        list_date = excluded.list_date,
                        delist_date = excluded.delist_date,
                        industry = excluded.industry,
                        benchmark_code = excluded.benchmark_code,
                        float_mv = excluded.float_mv,
                        fundamental_risk = excluded.fundamental_risk,
                        fundamental_risk_reason = excluded.fundamental_risk_reason,
                        updated_at = excluded.updated_at
                    """,
                    (
                        meta.code,
                        meta.name,
                        meta.asset_type.value,
                        meta.exchange,
                        meta.board,
                        float(meta.limit_pct),
                        float(meta.price_tick),
                        int(meta.is_st),
                        meta.list_date,
                        meta.delist_date,
                        meta.industry,
                        meta.benchmark_code,
                        float(meta.float_mv),
                        int(meta.fundamental_risk),
                        meta.fundamental_risk_reason,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO instruments (
                        code, name, asset_type, exchange, board, limit_pct, price_tick,
                        is_st, list_date, delist_date, industry, benchmark_code,
                        float_mv, fundamental_risk, fundamental_risk_reason, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(code) DO UPDATE SET
                        name = CASE WHEN excluded.name != '' AND excluded.name != excluded.code THEN excluded.name ELSE instruments.name END,
                        asset_type = excluded.asset_type,
                        exchange = CASE WHEN excluded.exchange != '' THEN excluded.exchange ELSE instruments.exchange END,
                        board = CASE WHEN excluded.board != '' THEN excluded.board ELSE instruments.board END,
                        limit_pct = excluded.limit_pct,
                        price_tick = excluded.price_tick,
                        is_st = excluded.is_st,
                        list_date = CASE WHEN excluded.list_date != '' THEN excluded.list_date ELSE instruments.list_date END,
                        delist_date = CASE WHEN excluded.delist_date != '' THEN excluded.delist_date ELSE instruments.delist_date END,
                        industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE instruments.industry END,
                        benchmark_code = CASE WHEN excluded.benchmark_code != '' THEN excluded.benchmark_code ELSE instruments.benchmark_code END,
                        float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE instruments.float_mv END,
                        fundamental_risk = excluded.fundamental_risk,
                        fundamental_risk_reason = CASE WHEN excluded.fundamental_risk != 0 OR excluded.fundamental_risk_reason != '' THEN excluded.fundamental_risk_reason ELSE instruments.fundamental_risk_reason END,
                        updated_at = excluded.updated_at
                    """,
                    (
                        meta.code,
                        meta.name,
                        meta.asset_type.value,
                        meta.exchange,
                        meta.board,
                        float(meta.limit_pct),
                        float(meta.price_tick),
                        int(meta.is_st),
                        meta.list_date,
                        meta.delist_date,
                        meta.industry,
                        meta.benchmark_code,
                        float(meta.float_mv),
                        int(meta.fundamental_risk),
                        meta.fundamental_risk_reason,
                        now,
                    ),
                )

    def upsert_instruments_batch(
        self,
        metas: list[InstrumentMeta],
        overwrite_manual_fields: bool = False,
    ) -> int:
        if not metas:
            return 0
        now = _now_iso()
        rows = [
            (
                meta.code,
                meta.name,
                meta.asset_type.value,
                meta.exchange,
                meta.board,
                float(meta.limit_pct),
                float(meta.price_tick),
                int(meta.is_st),
                meta.list_date,
                meta.delist_date,
                meta.industry,
                meta.benchmark_code,
                float(meta.float_mv),
                int(meta.fundamental_risk),
                meta.fundamental_risk_reason,
                now,
            )
            for meta in metas
        ]
        sql = (
            """
            INSERT INTO instruments (
                code, name, asset_type, exchange, board, limit_pct, price_tick,
                is_st, list_date, delist_date, industry, benchmark_code,
                float_mv, fundamental_risk, fundamental_risk_reason, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = excluded.name,
                asset_type = excluded.asset_type,
                exchange = excluded.exchange,
                board = excluded.board,
                limit_pct = excluded.limit_pct,
                price_tick = excluded.price_tick,
                is_st = excluded.is_st,
                list_date = excluded.list_date,
                delist_date = excluded.delist_date,
                industry = excluded.industry,
                benchmark_code = excluded.benchmark_code,
                float_mv = excluded.float_mv,
                fundamental_risk = excluded.fundamental_risk,
                fundamental_risk_reason = excluded.fundamental_risk_reason,
                updated_at = excluded.updated_at
            """
            if overwrite_manual_fields
            else """
            INSERT INTO instruments (
                code, name, asset_type, exchange, board, limit_pct, price_tick,
                is_st, list_date, delist_date, industry, benchmark_code,
                float_mv, fundamental_risk, fundamental_risk_reason, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(code) DO UPDATE SET
                name = CASE WHEN excluded.name != '' AND excluded.name != excluded.code THEN excluded.name ELSE instruments.name END,
                asset_type = excluded.asset_type,
                exchange = CASE WHEN excluded.exchange != '' THEN excluded.exchange ELSE instruments.exchange END,
                board = CASE WHEN excluded.board != '' THEN excluded.board ELSE instruments.board END,
                limit_pct = excluded.limit_pct,
                price_tick = excluded.price_tick,
                is_st = CASE WHEN excluded.is_st != 0 THEN excluded.is_st ELSE instruments.is_st END,
                list_date = CASE WHEN excluded.list_date != '' THEN excluded.list_date ELSE instruments.list_date END,
                delist_date = CASE WHEN excluded.delist_date != '' THEN excluded.delist_date ELSE instruments.delist_date END,
                industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE instruments.industry END,
                benchmark_code = CASE WHEN excluded.benchmark_code != '' THEN excluded.benchmark_code ELSE instruments.benchmark_code END,
                float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE instruments.float_mv END,
                fundamental_risk = excluded.fundamental_risk,
                fundamental_risk_reason = CASE WHEN excluded.fundamental_risk != 0 OR excluded.fundamental_risk_reason != '' THEN excluded.fundamental_risk_reason ELSE instruments.fundamental_risk_reason END,
                updated_at = excluded.updated_at
            """
        )
        with self.transaction() as conn:
            conn.executemany(sql, rows)
        return len(rows)

    def get_instruments_batch(self, codes: list[str]) -> dict[str, InstrumentMeta]:
        """Batch-load InstrumentMeta rows keyed by code."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, InstrumentMeta] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM instruments WHERE code IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    meta = self._row_to_instrument(r)
                    out[meta.code] = meta
        return out

    def get_instrument(self, code: str) -> InstrumentMeta | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM instruments WHERE code = ?", (code,)).fetchone()
        if not r:
            return None
        return self._row_to_instrument(r)

    def list_instruments(self) -> list[InstrumentMeta]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM instruments ORDER BY code ASC").fetchall()
        return [self._row_to_instrument(r) for r in rows]

    def upsert_universe_snapshots(self, rows: list[UniverseSnapshotRow]) -> int:
        if not rows:
            return 0
        from astock_quant.data.quality import validate_universe_snapshots_contract

        valid_rows, _ = validate_universe_snapshots_contract(rows)
        if not valid_rows:
            return 0
        now = _now_iso()
        payload = [
            (
                r.as_of_date,
                r.universe_name,
                r.code,
                float(r.float_mv),
                str(r.float_mv_status or ("ok" if float(r.float_mv) > 0 else "data_missing")),
                int(r.is_st),
                int(r.fundamental_risk),
                r.industry,
                r.updated_at or now,
            )
            for r in valid_rows
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO universe_snapshots (
                    as_of_date, universe_name, code, float_mv, float_mv_status, is_st,
                    fundamental_risk, industry, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(as_of_date, universe_name, code) DO UPDATE SET
                    float_mv = CASE WHEN excluded.float_mv > 0 THEN excluded.float_mv ELSE universe_snapshots.float_mv END,
                    float_mv_status = CASE
                        WHEN excluded.float_mv > 0 THEN 'ok'
                        WHEN universe_snapshots.float_mv > 0 THEN universe_snapshots.float_mv_status
                        ELSE excluded.float_mv_status
                    END,
                    is_st = excluded.is_st,
                    fundamental_risk = excluded.fundamental_risk,
                    industry = CASE WHEN excluded.industry != '' THEN excluded.industry ELSE universe_snapshots.industry END,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_universe_snapshot_dates(self, universe_name: str | None = None) -> list[str]:
        with self._read_conn() as conn:
            if universe_name:
                rows = conn.execute(
                    "SELECT DISTINCT as_of_date FROM universe_snapshots WHERE universe_name = ? ORDER BY as_of_date ASC",
                    (universe_name,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT as_of_date FROM universe_snapshots ORDER BY as_of_date ASC"
                ).fetchall()
        return [str(r["as_of_date"]) for r in rows]

    @staticmethod
    def _row_to_universe_snapshot(r: sqlite3.Row) -> UniverseSnapshotRow:
        keys = r.keys()
        mv = float(r["float_mv"])
        mv_status = (
            str(r["float_mv_status"])
            if "float_mv_status" in keys and r["float_mv_status"]
            else ("ok" if mv > 0 else "data_missing")
        )
        return UniverseSnapshotRow(
            as_of_date=str(r["as_of_date"]),
            universe_name=str(r["universe_name"]),
            code=str(r["code"]),
            float_mv=mv,
            float_mv_status=mv_status,
            is_st=bool(r["is_st"]),
            fundamental_risk=bool(r["fundamental_risk"]),
            industry=str(r["industry"]),
            updated_at=str(r["updated_at"]),
        )

    def get_universe_snapshot(
        self,
        universe_name: str,
        as_of_date: str | None = None,
    ) -> list[UniverseSnapshotRow]:
        """Return latest snapshot on or before `as_of_date` for `universe_name`."""
        with self._read_conn() as conn:
            if as_of_date:
                dt_row = conn.execute(
                    "SELECT MAX(as_of_date) AS dt FROM universe_snapshots WHERE universe_name = ? AND as_of_date <= ?",
                    (universe_name, as_of_date),
                ).fetchone()
            else:
                dt_row = conn.execute(
                    "SELECT MAX(as_of_date) AS dt FROM universe_snapshots WHERE universe_name = ?",
                    (universe_name,),
                ).fetchone()
            if not dt_row or not dt_row["dt"]:
                return []
            target_dt = str(dt_row["dt"])
            rows = conn.execute(
                "SELECT * FROM universe_snapshots WHERE universe_name = ? AND as_of_date = ? ORDER BY code ASC",
                (universe_name, target_dt),
            ).fetchall()
        return [self._row_to_universe_snapshot(r) for r in rows]

    def list_universe_snapshots_range(
        self,
        universe_name: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, dict[str, UniverseSnapshotRow]]:
        """Load all snapshots grouped as {as_of_date: {code: row}} ordered by date."""
        sql = "SELECT * FROM universe_snapshots WHERE 1=1"
        params: list[object] = []
        if universe_name:
            sql += " AND universe_name = ?"
            params.append(universe_name)
        if end_date:
            sql += " AND as_of_date <= ?"
            params.append(end_date)
        sql += " ORDER BY as_of_date ASC, code ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: dict[str, dict[str, UniverseSnapshotRow]] = {}
        for r in rows:
            item = self._row_to_universe_snapshot(r)
            out.setdefault(item.as_of_date, {})[item.code] = item
        return out

    def upsert_security_status_history(self, records: list[SecurityStatusRecord]) -> int:
        """Upsert PIT security status transitions (ST / DELISTED / NORMAL)."""
        if not records:
            return 0
        now = _now_iso()
        payload = [
            (
                r.code,
                str(r.status_type or "NORMAL").upper(),
                r.effective_from,
                r.effective_to or "9999-12-31",
                r.detail or "",
                r.source or "system",
                r.updated_at or now,
            )
            for r in records
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO security_status_history (
                    code, status_type, effective_from, effective_to, detail, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, status_type, effective_from) DO UPDATE SET
                    effective_to = excluded.effective_to,
                    detail = CASE WHEN excluded.detail != '' THEN excluded.detail ELSE security_status_history.detail END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_security_status_history(
        self,
        code: str | None = None,
        as_of_date: str | None = None,
    ) -> list[SecurityStatusRecord]:
        sql = "SELECT * FROM security_status_history WHERE 1=1"
        params: list[object] = []
        if code:
            sql += " AND code = ?"
            params.append(code)
        if as_of_date:
            sql += " AND effective_from <= ? AND effective_to >= ?"
            params.extend([as_of_date, as_of_date])
        sql += " ORDER BY code ASC, effective_from ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            SecurityStatusRecord(
                code=str(r["code"]),
                status_type=str(r["status_type"]),
                effective_from=str(r["effective_from"]),
                effective_to=str(r["effective_to"]),
                detail=str(r["detail"]),
                source=str(r["source"]),
                updated_at=str(r["updated_at"]),
            )
            for r in rows
        ]

    def get_security_status_as_of(self, code: str, as_of_date: str) -> SecurityStatusRecord | None:
        """Return latest active SecurityStatusRecord for `code` on `as_of_date`, or None."""
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM security_status_history
                WHERE code = ? AND effective_from <= ? AND effective_to >= ?
                ORDER BY effective_from DESC, updated_at DESC
                LIMIT 1
                """,
                (code, as_of_date, as_of_date),
            ).fetchone()
        if not row:
            return None
        return SecurityStatusRecord(
            code=str(row["code"]),
            status_type=str(row["status_type"]),
            effective_from=str(row["effective_from"]),
            effective_to=str(row["effective_to"]),
            detail=str(row["detail"]),
            source=str(row["source"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _row_to_sync_state(r: sqlite3.Row) -> SyncState:
        keys = r.keys()
        return SyncState(
            code=r["code"],
            asset_type=AssetType(r["asset_type"]),
            last_source=r["last_source"],
            earliest_trade_date=r["earliest_trade_date"],
            last_trade_date=r["last_trade_date"],
            bar_count=int(r["bar_count"]),
            status=r["status"],
            last_error=r["last_error"],
            last_synced_at=r["last_synced_at"],
            ca_checked_date=str(r["ca_checked_date"]) if "ca_checked_date" in keys and r["ca_checked_date"] else "",
        )

    def upsert_sync_state(self, state: SyncState) -> None:
        synced_at = state.last_synced_at or _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    code, asset_type, last_source, earliest_trade_date, last_trade_date,
                    bar_count, status, last_error, last_synced_at, ca_checked_date
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    asset_type = excluded.asset_type,
                    last_source = CASE
                        WHEN excluded.last_source != '' THEN excluded.last_source
                        ELSE sync_state.last_source
                    END,
                    earliest_trade_date = CASE
                        WHEN excluded.earliest_trade_date != '' THEN excluded.earliest_trade_date
                        ELSE sync_state.earliest_trade_date
                    END,
                    last_trade_date = CASE
                        WHEN excluded.last_trade_date != '' THEN excluded.last_trade_date
                        ELSE sync_state.last_trade_date
                    END,
                    bar_count = CASE
                        WHEN excluded.bar_count > 0 THEN excluded.bar_count
                        ELSE sync_state.bar_count
                    END,
                    status = excluded.status,
                    last_error = excluded.last_error,
                    last_synced_at = excluded.last_synced_at,
                    ca_checked_date = CASE
                        WHEN excluded.ca_checked_date != '' THEN excluded.ca_checked_date
                        ELSE sync_state.ca_checked_date
                    END
                """,
                (
                    state.code,
                    state.asset_type.value,
                    state.last_source,
                    state.earliest_trade_date,
                    state.last_trade_date,
                    int(state.bar_count),
                    state.status,
                    state.last_error,
                    synced_at,
                    state.ca_checked_date,
                ),
            )

    def get_ca_checked_date(self, code: str) -> str | None:
        """Read per-symbol corporate-action check date from sync_state (fallback to legacy app_meta)."""
        with self._read_conn() as conn:
            row = conn.execute(
                "SELECT ca_checked_date FROM sync_state WHERE code = ?",
                (code,),
            ).fetchone()
            if row and row["ca_checked_date"]:
                return str(row["ca_checked_date"])
            meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (f"ca_checked:{code}",),
            ).fetchone()
        return str(meta_row["value"]) if meta_row and meta_row["value"] else None

    def set_ca_checked_date(self, code: str, checked_date: str) -> None:
        """Persist per-symbol corporate-action check date into sync_state (R1-5)."""
        now = _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE sync_state SET ca_checked_date = ? WHERE code = ?",
                (str(checked_date), code),
            )
            if cur.rowcount == 0:
                conn.execute(
                    """
                    INSERT INTO sync_state (
                        code, asset_type, last_source, earliest_trade_date, last_trade_date,
                        bar_count, status, last_error, last_synced_at, ca_checked_date
                    )
                    VALUES (?, 'stock', '', '', '', 0, 'pending', '', ?, ?)
                    ON CONFLICT(code) DO UPDATE SET ca_checked_date = excluded.ca_checked_date
                    """,
                    (code, now, str(checked_date)),
                )

    def get_sync_states_batch(self, codes: list[str]) -> dict[str, SyncState]:
        """Batch-load SyncState rows keyed by code."""
        unique_codes = list(dict.fromkeys(c for c in codes if c))
        if not unique_codes:
            return {}
        out: dict[str, SyncState] = {}
        chunk_size = 400
        with self._read_conn() as conn:
            for i in range(0, len(unique_codes), chunk_size):
                chunk = unique_codes[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM sync_state WHERE code IN ({placeholders})",
                    chunk,
                ).fetchall()
                for r in rows:
                    st = self._row_to_sync_state(r)
                    out[st.code] = st
        return out

    def get_sync_state(self, code: str) -> SyncState | None:
        with self._read_conn() as conn:
            r = conn.execute("SELECT * FROM sync_state WHERE code = ?", (code,)).fetchone()
        if not r:
            return None
        return self._row_to_sync_state(r)

    def list_sync_states(self) -> list[SyncState]:
        with self._read_conn() as conn:
            rows = conn.execute("SELECT * FROM sync_state ORDER BY code ASC").fetchall()
        return [self._row_to_sync_state(r) for r in rows]

    # ── D2-1: Point-in-Time Financial Statements ──────────────────────────────

    def upsert_pit_financials(self, rows: list[dict[str, object]]) -> int:
        """Upsert PIT financial records keyed by (code, report_date, announce_date)."""
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r["code"]),
                str(r["report_date"])[:10],
                str(r["announce_date"])[:10],
                r.get("eps"),
                r.get("bps"),
                r.get("roe"),
                r.get("ocfps"),
                r.get("revenue"),
                r.get("net_profit"),
                r.get("cfo"),
                r.get("total_assets"),
                r.get("total_equity"),
                r.get("gross_margin"),
                r.get("total_shares"),
                str(r.get("source") or "akshare_em"),
                str(r.get("updated_at") or now),
            )
            for r in rows
        ]
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO pit_financials (
                    code, report_date, announce_date, eps, bps, roe, ocfps,
                    revenue, net_profit, cfo, total_assets, total_equity,
                    gross_margin, total_shares, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, report_date, announce_date) DO UPDATE SET
                    eps = COALESCE(excluded.eps, pit_financials.eps),
                    bps = COALESCE(excluded.bps, pit_financials.bps),
                    roe = COALESCE(excluded.roe, pit_financials.roe),
                    ocfps = COALESCE(excluded.ocfps, pit_financials.ocfps),
                    revenue = COALESCE(excluded.revenue, pit_financials.revenue),
                    net_profit = COALESCE(excluded.net_profit, pit_financials.net_profit),
                    cfo = COALESCE(excluded.cfo, pit_financials.cfo),
                    total_assets = COALESCE(excluded.total_assets, pit_financials.total_assets),
                    total_equity = COALESCE(excluded.total_equity, pit_financials.total_equity),
                    gross_margin = COALESCE(excluded.gross_margin, pit_financials.gross_margin),
                    total_shares = COALESCE(excluded.total_shares, pit_financials.total_shares),
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_pit_financials(
        self,
        *,
        codes: list[str] | None = None,
        end_announce_date: str | None = None,
    ) -> list[dict[str, object]]:
        """Load PIT financial rows ordered by (code, announce_date, report_date)."""
        sql = "SELECT * FROM pit_financials WHERE 1=1"
        params: list[object] = []
        if end_announce_date:
            sql += " AND announce_date <= ?"
            params.append(str(end_announce_date)[:10])
        if codes:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return []
            out: list[dict[str, object]] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"{sql} AND code IN ({ph}) ORDER BY code ASC, announce_date ASC, report_date ASC",
                        [*params, *chunk],
                    ).fetchall()
                    out.extend(dict(r) for r in rows)
            return out
        sql += " ORDER BY code ASC, announce_date ASC, report_date ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def count_pit_financials(self) -> int:
        with self._read_conn() as conn:
            row = conn.execute("SELECT COUNT(*) AS c FROM pit_financials").fetchone()
        return int(row["c"]) if row else 0

    # ── D2-2: Historical Industry Classification ──────────────────────────────

    def upsert_industry_history(self, rows: list[dict[str, str]]) -> int:
        if not rows:
            return 0
        now = _now_iso()
        payload = [
            (
                str(r["code"]),
                str(r["effective_from"])[:10],
                str(r["industry"]).strip(),
                str(r.get("source") or "snapshot"),
                str(r.get("updated_at") or now),
            )
            for r in rows
            if str(r.get("code") or "").strip() and str(r.get("industry") or "").strip()
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO industry_history (code, effective_from, industry, source, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(code, effective_from) DO UPDATE SET
                    industry = excluded.industry,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_industry_history(
        self,
        *,
        codes: list[str] | None = None,
        end_date: str | None = None,
    ) -> list[dict[str, str]]:
        sql = "SELECT code, effective_from, industry, source FROM industry_history WHERE 1=1"
        params: list[object] = []
        if end_date:
            sql += " AND effective_from <= ?"
            params.append(str(end_date)[:10])
        if codes:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return []
            out: list[dict[str, str]] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"{sql} AND code IN ({ph}) ORDER BY code ASC, effective_from ASC",
                        [*params, *chunk],
                    ).fetchall()
                    out.extend(
                        {
                            "code": str(r["code"]),
                            "effective_from": str(r["effective_from"]),
                            "industry": str(r["industry"]),
                            "source": str(r["source"]),
                        }
                        for r in rows
                    )
            return out
        sql += " ORDER BY code ASC, effective_from ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [
            {
                "code": str(r["code"]),
                "effective_from": str(r["effective_from"]),
                "industry": str(r["industry"]),
                "source": str(r["source"]),
            }
            for r in rows
        ]

    # ── P1: Restricted Share Unlocks & Earnings Forecasts (Event Risk) ────────

    def upsert_restricted_unlocks(self, events: list[RestrictedUnlockEvent]) -> int:
        """Upsert restricted share unlock calendar rows keyed by (code, unlock_date)."""
        if not events:
            return 0
        now = _now_iso()
        payload = [
            (
                str(e.code),
                str(e.unlock_date)[:10],
                float(e.unlock_shares),
                float(e.unlock_ratio_float),
                float(e.unlock_ratio_total),
                float(e.unlock_value),
                str(e.share_type or ""),
                str(e.source or "akshare_em"),
                str(e.updated_at or now),
            )
            for e in events
            if str(e.code).strip() and str(e.unlock_date).strip()
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO restricted_unlocks (
                    code, unlock_date, unlock_shares, unlock_ratio_float,
                    unlock_ratio_total, unlock_value, share_type, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, unlock_date) DO UPDATE SET
                    unlock_shares = excluded.unlock_shares,
                    unlock_ratio_float = excluded.unlock_ratio_float,
                    unlock_ratio_total = excluded.unlock_ratio_total,
                    unlock_value = excluded.unlock_value,
                    share_type = CASE WHEN excluded.share_type != '' THEN excluded.share_type ELSE restricted_unlocks.share_type END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_upcoming_unlocks(
        self,
        as_of_date: str,
        end_date: str,
        codes: list[str] | None = None,
    ) -> list[RestrictedUnlockEvent]:
        """Return restricted unlock events with `as_of_date <= unlock_date <= end_date`."""
        start_s = str(as_of_date)[:10]
        end_s = str(end_date)[:10]
        sql = "SELECT * FROM restricted_unlocks WHERE unlock_date >= ? AND unlock_date <= ?"
        params: list[object] = [start_s, end_s]

        def _to_ev(r: sqlite3.Row) -> RestrictedUnlockEvent:
            return RestrictedUnlockEvent(
                code=str(r["code"]),
                unlock_date=str(r["unlock_date"]),
                unlock_shares=float(r["unlock_shares"] or 0.0),
                unlock_ratio_float=float(r["unlock_ratio_float"] or 0.0),
                unlock_ratio_total=float(r["unlock_ratio_total"] or 0.0),
                unlock_value=float(r["unlock_value"] or 0.0),
                share_type=str(r["share_type"] or ""),
                source=str(r["source"] or "akshare_em"),
                updated_at=str(r["updated_at"] or ""),
            )

        if codes is not None:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return []
            out: list[RestrictedUnlockEvent] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"{sql} AND code IN ({ph}) ORDER BY unlock_date ASC, code ASC",
                        [*params, *chunk],
                    ).fetchall()
                    out.extend(_to_ev(r) for r in rows)
            return out

        with self._read_conn() as conn:
            rows = conn.execute(f"{sql} ORDER BY unlock_date ASC, code ASC", params).fetchall()
        return [_to_ev(r) for r in rows]

    def upsert_earnings_forecasts(self, events: list[EarningsForecastEvent]) -> int:
        """Upsert PIT earnings forecast rows keyed by (code, report_date, announce_date)."""
        if not events:
            return 0
        now = _now_iso()
        payload = [
            (
                str(e.code),
                str(e.report_date)[:10],
                str(e.announce_date)[:10],
                str(e.forecast_type or ""),
                float(e.change_min_pct) if e.change_min_pct is not None else None,
                float(e.change_max_pct) if e.change_max_pct is not None else None,
                str(e.summary or ""),
                str(e.source or "akshare_em"),
                str(e.updated_at or now),
            )
            for e in events
            if str(e.code).strip() and str(e.report_date).strip() and str(e.announce_date).strip()
        ]
        if not payload:
            return 0
        with self.transaction() as conn:
            conn.executemany(
                """
                INSERT INTO earnings_forecasts (
                    code, report_date, announce_date, forecast_type,
                    change_min_pct, change_max_pct, summary, source, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code, report_date, announce_date) DO UPDATE SET
                    forecast_type = CASE WHEN excluded.forecast_type != '' THEN excluded.forecast_type ELSE earnings_forecasts.forecast_type END,
                    change_min_pct = COALESCE(excluded.change_min_pct, earnings_forecasts.change_min_pct),
                    change_max_pct = COALESCE(excluded.change_max_pct, earnings_forecasts.change_max_pct),
                    summary = CASE WHEN excluded.summary != '' THEN excluded.summary ELSE earnings_forecasts.summary END,
                    source = excluded.source,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
        return len(payload)

    def list_recent_earnings_forecasts(
        self,
        as_of_date: str,
        *,
        lookback_days: int = 90,
        codes: list[str] | None = None,
    ) -> list[EarningsForecastEvent]:
        """Return strictly causal earnings forecasts (`start_date <= announce_date <= as_of_date`)."""
        from datetime import date, timedelta

        as_of_s = str(as_of_date)[:10]
        try:
            start_s = (date.fromisoformat(as_of_s) - timedelta(days=max(1, int(lookback_days)))).isoformat()
        except ValueError:
            start_s = ""
        sql = "SELECT * FROM earnings_forecasts WHERE announce_date <= ?"
        params: list[object] = [as_of_s]
        if start_s:
            sql += " AND announce_date >= ?"
            params.append(start_s)

        def _to_ev(r: sqlite3.Row) -> EarningsForecastEvent:
            return EarningsForecastEvent(
                code=str(r["code"]),
                report_date=str(r["report_date"]),
                announce_date=str(r["announce_date"]),
                forecast_type=str(r["forecast_type"] or ""),
                change_min_pct=float(r["change_min_pct"]) if r["change_min_pct"] is not None else None,
                change_max_pct=float(r["change_max_pct"]) if r["change_max_pct"] is not None else None,
                summary=str(r["summary"] or ""),
                source=str(r["source"] or "akshare_em"),
                updated_at=str(r["updated_at"] or ""),
            )

        if codes is not None:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return []
            out: list[EarningsForecastEvent] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"{sql} AND code IN ({ph}) ORDER BY announce_date DESC, report_date DESC",
                        [*params, *chunk],
                    ).fetchall()
                    out.extend(_to_ev(r) for r in rows)
            return out

        with self._read_conn() as conn:
            rows = conn.execute(
                f"{sql} ORDER BY announce_date DESC, report_date DESC",
                params,
            ).fetchall()
        return [_to_ev(r) for r in rows]

    def list_pit_earnings_forecasts(
        self,
        *,
        codes: list[str] | None = None,
        end_announce_date: str | None = None,
    ) -> list[dict[str, object]]:
        """Load historical PIT earnings forecasts ordered by (code, announce_date, report_date)."""
        sql = (
            "SELECT code, report_date, announce_date, forecast_type, "
            "change_min_pct, change_max_pct FROM earnings_forecasts WHERE 1=1"
        )
        params: list[object] = []
        if end_announce_date:
            sql += " AND announce_date <= ?"
            params.append(str(end_announce_date)[:10])
        if codes:
            unique_codes = list(dict.fromkeys(c for c in codes if c))
            if not unique_codes:
                return []
            out: list[dict[str, object]] = []
            chunk_size = 400
            with self._read_conn() as conn:
                for i in range(0, len(unique_codes), chunk_size):
                    chunk = unique_codes[i : i + chunk_size]
                    ph = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"{sql} AND code IN ({ph}) ORDER BY code ASC, announce_date ASC, report_date ASC",
                        [*params, *chunk],
                    ).fetchall()
                    out.extend(dict(r) for r in rows)
            return out
        with self._read_conn() as conn:
            rows = conn.execute(
                f"{sql} ORDER BY code ASC, announce_date ASC, report_date ASC",
                params,
            ).fetchall()
        return [dict(r) for r in rows]
