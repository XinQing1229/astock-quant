"""每日决策报告、尾盘指令确认与研究实验记录仓储。"""

from __future__ import annotations

import base64
import json
import sqlite3
import zlib
from datetime import date, timedelta

from astock_quant.core.time_utils import now_cn_iso, today_cn
from astock_quant.models import (
    ExperimentRecord,
    OrderConfirmationRecord,
    OrderSide,
)

_SIGNAL_ZLIB_PREFIX = "zlib:"


def _now_iso() -> str:
    return now_cn_iso()


def _encode_signal_payload(payload: dict) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return _SIGNAL_ZLIB_PREFIX + base64.b64encode(zlib.compress(raw, level=6)).decode("ascii")


def _decode_signal_payload(raw_text: str) -> dict:
    if raw_text.startswith(_SIGNAL_ZLIB_PREFIX):
        compressed = base64.b64decode(raw_text[len(_SIGNAL_ZLIB_PREFIX) :].encode("ascii"))
        return json.loads(zlib.decompress(compressed).decode("utf-8"))
    return json.loads(raw_text)


class SignalResearchRepoMixin:
    """Signal reports, order confirmations, and research experiment persistence."""

    def save_signal_report(
        self,
        account: str,
        trade_date: str,
        mode: str,
        payload: dict,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> None:
        prof = profile_name if profile_name is not None else str(payload.get("profile_name", ""))
        raw_rid = release_id if release_id is not None else payload.get("release_id")
        rid = int(raw_rid) if raw_rid is not None else 0
        encoded = _encode_signal_payload(payload)
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO daily_signals (account, trade_date, mode, profile_name, release_id, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, trade_date, mode, profile_name, release_id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    created_at = excluded.created_at
                """,
                (account, trade_date, mode, prof, rid, encoded, _now_iso()),
            )

    def get_latest_signal_report_meta(
        self,
        account: str,
        mode: str | None = None,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> tuple[str, str, int, str] | None:
        """Return lightweight (trade_date, created_at, release_id, profile_name) for cache validation."""
        sql = "SELECT trade_date, created_at, release_id, profile_name FROM daily_signals WHERE account = ?"
        params: list[object] = [account]
        if mode is not None:
            sql += " AND mode = ?"
            params.append(mode)
        if profile_name is not None:
            sql += " AND profile_name = ?"
            params.append(profile_name)
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY trade_date DESC, created_at DESC LIMIT 1"

        with self._read_conn() as conn:
            r = conn.execute(sql, params).fetchone()
        if not r:
            return None
        return (
            str(r["trade_date"]),
            str(r["created_at"]),
            int(r["release_id"]),
            str(r["profile_name"]),
        )

    def get_latest_signal_report(
        self,
        account: str,
        mode: str | None = None,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        sql = "SELECT payload_json FROM daily_signals WHERE account = ?"
        params: list[object] = [account]
        if mode is not None:
            sql += " AND mode = ?"
            params.append(mode)
        if profile_name is not None:
            sql += " AND profile_name = ?"
            params.append(profile_name)
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY trade_date DESC, created_at DESC LIMIT 1"

        with self._read_conn() as conn:
            r = conn.execute(sql, params).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    def get_signal_report_for_date(
        self,
        account: str,
        trade_date: str,
        mode: str,
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        """Fetch saved signal report for a specific account, trade_date, mode, and optional release_id."""
        sql = "SELECT payload_json FROM daily_signals WHERE account = ? AND trade_date = ? AND mode = ?"
        params: list[object] = [account, trade_date, mode]
        if profile_name is not None:
            sql += " AND profile_name = ?"
            params.append(profile_name)
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY created_at DESC LIMIT 1"

        with self._read_conn() as conn:
            r = conn.execute(sql, params).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    def list_signal_reports(
        self,
        account: str,
        start_date: str | None = None,
        end_date: str | None = None,
        mode: str | None = None,
    ) -> list[dict]:
        """List decoded signal reports for an account in [start_date, end_date] ordered by trade_date."""
        sql = "SELECT trade_date, mode, payload_json, created_at FROM daily_signals WHERE account = ?"
        params: list[object] = [account]
        if start_date:
            sql += " AND trade_date >= ?"
            params.append(str(start_date)[:10])
        if end_date:
            sql += " AND trade_date <= ?"
            params.append(str(end_date)[:10])
        if mode:
            sql += " AND mode = ?"
            params.append(mode)
        sql += " ORDER BY trade_date ASC, created_at DESC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[dict] = []
        for r in rows:
            try:
                payload = _decode_signal_payload(str(r["payload_json"]))
            except Exception:
                continue
            payload.setdefault("trade_date", str(r["trade_date"]))
            payload.setdefault("mode", str(r["mode"]))
            out.append(payload)
        return out

    def get_previous_signal_report(
        self,
        account: str,
        before_date: str,
        mode: str = "review",
        profile_name: str | None = None,
        release_id: int | None = None,
    ) -> dict | None:
        """Fetch the latest saved signal report strictly before `before_date`."""
        with self._read_conn() as conn:
            r = None
            if profile_name is not None and release_id is not None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? AND profile_name = ? AND release_id = ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date, profile_name, int(release_id)),
                ).fetchone()
            if r is None and profile_name is not None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? AND profile_name = ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date, profile_name),
                ).fetchone()
            if r is None:
                r = conn.execute(
                    "SELECT payload_json FROM daily_signals WHERE account = ? AND mode = ? AND trade_date < ? ORDER BY trade_date DESC, created_at DESC LIMIT 1",
                    (account, mode, before_date),
                ).fetchone()
        return _decode_signal_payload(str(r["payload_json"])) if r else None

    @staticmethod
    def _row_to_order_confirmation(r: sqlite3.Row) -> OrderConfirmationRecord:
        return OrderConfirmationRecord(
            account=str(r["account"]),
            trade_date=str(r["trade_date"]),
            release_id=int(r["release_id"]),
            code=str(r["code"]),
            side=OrderSide(str(r["side"])),
            suggested_shares=int(r["suggested_shares"]),
            confirmed_shares=int(r["confirmed_shares"]),
            remaining_shares=int(r["remaining_shares"]),
            status=str(r["status"]),
            trade_ids=[int(x) for x in json.loads(r["trade_ids_json"] or "[]")],
            updated_at=str(r["updated_at"]),
        )

    def upsert_order_confirmation(self, rec: OrderConfirmationRecord) -> None:
        now = rec.updated_at or _now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO order_confirmations (
                    account, trade_date, release_id, code, side,
                    suggested_shares, confirmed_shares, remaining_shares,
                    status, trade_ids_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(account, trade_date, release_id, code, side) DO UPDATE SET
                    suggested_shares = excluded.suggested_shares,
                    confirmed_shares = excluded.confirmed_shares,
                    remaining_shares = excluded.remaining_shares,
                    status = excluded.status,
                    trade_ids_json = excluded.trade_ids_json,
                    updated_at = excluded.updated_at
                """,
                (
                    rec.account,
                    rec.trade_date,
                    int(rec.release_id),
                    rec.code,
                    rec.side.value,
                    int(rec.suggested_shares),
                    int(rec.confirmed_shares),
                    int(rec.remaining_shares),
                    rec.status,
                    json.dumps([int(x) for x in rec.trade_ids]),
                    now,
                ),
            )

    def get_order_confirmation(
        self,
        account: str,
        trade_date: str,
        release_id: int,
        code: str,
        side: OrderSide | str,
    ) -> OrderConfirmationRecord | None:
        side_val = side.value if isinstance(side, OrderSide) else str(side).upper()
        with self._read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM order_confirmations
                WHERE account = ? AND trade_date = ? AND release_id = ? AND code = ? AND side = ?
                """,
                (account, trade_date, int(release_id), code, side_val),
            ).fetchone()
        return self._row_to_order_confirmation(row) if row else None

    def list_order_confirmations(
        self,
        account: str,
        trade_date: str,
        release_id: int | None = None,
    ) -> list[OrderConfirmationRecord]:
        sql = "SELECT * FROM order_confirmations WHERE account = ? AND trade_date = ?"
        params: list[object] = [account, trade_date]
        if release_id is not None:
            sql += " AND release_id = ?"
            params.append(int(release_id))
        sql += " ORDER BY release_id DESC, code ASC, side ASC"
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_order_confirmation(r) for r in rows]

    def mark_order_confirmations_superseded(
        self,
        account: str,
        trade_date: str,
        active_release_id: int,
    ) -> int:
        """Mark unfinalized order_confirmations from other releases on the same trade_date as superseded."""
        now = _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                UPDATE order_confirmations
                SET status = 'superseded', updated_at = ?
                WHERE account = ?
                  AND trade_date = ?
                  AND release_id != ?
                  AND status IN ('pending', 'partial')
                """,
                (now, account, trade_date, int(active_release_id)),
            )
            return int(cur.rowcount or 0)

    def prune_old_signal_reports(
        self,
        keep_days: int = 90,
        reference_date: str | None = None,
    ) -> int:
        """Delete daily_signals rows strictly older than `keep_days` from `reference_date` (R0-10)."""
        days = max(1, int(keep_days))
        try:
            ref_d = date.fromisoformat(str(reference_date)[:10]) if reference_date else today_cn()
        except ValueError:
            ref_d = today_cn()
        cutoff_date = (ref_d - timedelta(days=days)).isoformat()
        with self.transaction() as conn:
            cur = conn.execute(
                "DELETE FROM daily_signals WHERE trade_date < ?",
                (cutoff_date,),
            )
            return int(cur.rowcount)

    def save_experiment(self, exp: ExperimentRecord) -> ExperimentRecord:
        run_at = exp.run_at or _now_iso()
        with self.transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO research_experiments (
                    run_at, tag, scoring_mode, profile_name, fill_mode,
                    start_date, end_date, split_type, params_json, metrics_json,
                    dsr, trial_count, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_at,
                    exp.tag,
                    exp.scoring_mode,
                    exp.profile_name,
                    exp.fill_mode,
                    exp.start_date,
                    exp.end_date,
                    exp.split_type,
                    json.dumps(exp.params, ensure_ascii=False),
                    json.dumps(exp.metrics, ensure_ascii=False),
                    exp.dsr,
                    int(max(1, exp.trial_count)),
                    exp.notes,
                ),
            )
            exp_id = int(cur.lastrowid)
        return exp.model_copy(update={"id": exp_id, "run_at": run_at})

    def list_experiments(
        self,
        limit: int = 50,
        split_type: str | None = None,
        dataset_hash: str | None = None,
    ) -> list[ExperimentRecord]:
        sql = "SELECT * FROM research_experiments WHERE 1=1"
        params: list[object] = []
        if split_type:
            sql += " AND split_type = ?"
            params.append(split_type)
        if dataset_hash:
            sql += " AND json_extract(params_json, '$.data_version.dataset_hash') = ?"
            params.append(str(dataset_hash))
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(max(1, int(limit)))
        with self._read_conn() as conn:
            rows = conn.execute(sql, params).fetchall()
        out: list[ExperimentRecord] = []
        for r in rows:
            out.append(
                ExperimentRecord(
                    id=int(r["id"]),
                    run_at=str(r["run_at"]),
                    tag=str(r["tag"]),
                    scoring_mode=str(r["scoring_mode"]),
                    profile_name=str(r["profile_name"]),
                    fill_mode=str(r["fill_mode"]),
                    start_date=str(r["start_date"]),
                    end_date=str(r["end_date"]),
                    split_type=str(r["split_type"]),
                    params=json.loads(r["params_json"]) if r["params_json"] else {},
                    metrics=json.loads(r["metrics_json"]) if r["metrics_json"] else {},
                    dsr=float(r["dsr"]) if r["dsr"] is not None else None,
                    trial_count=int(r["trial_count"]),
                    notes=str(r["notes"]),
                )
            )
        return out

    def count_experiments(
        self,
        *,
        dataset_hash: str | None = None,
        split_type: str | None = None,
    ) -> int:
        sql = "SELECT COUNT(*) AS cnt FROM research_experiments WHERE 1=1"
        params: list[object] = []
        if split_type:
            sql += " AND split_type = ?"
            params.append(split_type)
        if dataset_hash:
            sql += " AND json_extract(params_json, '$.data_version.dataset_hash') = ?"
            params.append(str(dataset_hash))
        with self._read_conn() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["cnt"]) if row else 0

    def delete_experiment(self, exp_id: int) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM research_experiments WHERE id = ?", (int(exp_id),))
            return cur.rowcount > 0
