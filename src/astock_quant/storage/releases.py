"""SQLite persistence & governance repository for config releases, drafts, and audit log."""

from __future__ import annotations

import json
import logging
from typing import Any

from astock_quant.config import StrategyConfig
from astock_quant.core.time_utils import now_cn_iso
from astock_quant.models import (
    ConfigDraft,
    ConfigRelease,
    ReleaseAuditEntry,
    ReleaseMeta,
    StrategyLineSummary,
)
from astock_quant.storage.release_drafts import ReleaseDraftPublishMixin
from astock_quant.storage.release_helpers import (
    _VERSION_NUM_RE,
    MissingActiveReleaseError,
    ReleaseValidationError,
    RevisionConflictError,
    _apply_model_overrides_to_payload,
    _build_frozen_etf_snapshot,
    _flatten_dict,
    _get_registered_strategy_specs,
    compute_release_content_hash,
)

logger = logging.getLogger(__name__)

__all__ = [
    "MissingActiveReleaseError",
    "ReleaseDraftPublishMixin",
    "ReleaseRepository",
    "ReleaseValidationError",
    "RevisionConflictError",
    "_VERSION_NUM_RE",
    "_apply_model_overrides_to_payload",
    "_build_frozen_etf_snapshot",
    "_flatten_dict",
    "_get_registered_strategy_specs",
    "compute_release_content_hash",
]


class ReleaseRepository(ReleaseDraftPublishMixin):
    """SQLite persistence & governance repository for per-strategy config_releases, config_drafts, and audit log."""

    def __init__(self, db) -> None:
        self.db = db

    @staticmethod
    def _hydrate_strategy_json(raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(raw, dict):
            return raw
        out = dict(raw)
        defaults = StrategyConfig().model_dump(mode="json")
        for k, v in defaults.items():
            if k.startswith("etf_") and k not in out:
                out[k] = v
        return out

    @staticmethod
    def _row_to_release(row) -> ConfigRelease:
        strat_json = ReleaseRepository._hydrate_strategy_json(json.loads(row["strategy_json"]))
        keys = row.keys() if hasattr(row, "keys") else ()
        sk = (
            str(row["strategy_key"])
            if "strategy_key" in keys and row["strategy_key"]
            else str(strat_json.get("scoring_mode") or "alpha_static_pit")
        )
        return ConfigRelease(
            release_id=int(row["release_id"]),
            strategy_key=sk,
            version_tag=str(row["version_tag"]),
            parent_release_id=(
                int(row["parent_release_id"]) if row["parent_release_id"] is not None else None
            ),
            content_hash=str(row["content_hash"]),
            strategy_json=strat_json,
            profiles_json=json.loads(row["profiles_json"]),
            universe_spec_json=json.loads(row["universe_spec_json"]),
            resolved_universe_json=json.loads(row["resolved_universe_json"]),
            note=str(row["note"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_draft(row) -> ConfigDraft:
        strat_json = ReleaseRepository._hydrate_strategy_json(json.loads(row["strategy_json"]))
        keys = row.keys() if hasattr(row, "keys") else ()
        sk = (
            str(row["strategy_key"])
            if "strategy_key" in keys and row["strategy_key"]
            else str(strat_json.get("scoring_mode") or "alpha_static_pit")
        )
        return ConfigDraft(
            draft_id=str(row["draft_id"]),
            strategy_key=sk,
            base_release_id=int(row["base_release_id"]),
            revision=int(row["revision"]),
            strategy_json=strat_json,
            profiles_json=json.loads(row["profiles_json"]),
            universe_spec_json=json.loads(row["universe_spec_json"]),
            resolved_universe_json=json.loads(row["resolved_universe_json"]),
            updated_at=str(row["updated_at"]),
        )

    def get_active_strategy_key(self) -> str:
        raw = self.db.get_meta("active_strategy_key")
        if raw and str(raw).strip():
            return str(raw).strip()
        active_id = self.get_active_release_id()
        if active_id is not None:
            rel = self.get_release(active_id)
            if rel is not None and rel.strategy_key:
                return rel.strategy_key
        return "alpha_static_pit"

    def has_strategy(self, strategy_key: str) -> bool:
        clean = str(strategy_key or "").strip()
        if not clean:
            return False
        with self.db._read_conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM config_releases WHERE strategy_key = ? LIMIT 1",
                (clean,),
            ).fetchone()
        if row is not None:
            return True
        return any(name == clean for name, _, _ in _get_registered_strategy_specs())

    def ensure_strategy_line(self, strategy_key: str) -> ConfigRelease | None:
        """Lazily seed a v1 release + draft for a registered strategy if DB is already bootstrapped."""
        sk = str(strategy_key or "").strip()
        if not sk:
            return None
        existing_id = self.get_active_release_id(strategy_key=sk)
        if existing_id is not None:
            return self.get_release(existing_id)

        specs = _get_registered_strategy_specs()
        spec_ov_map = {name: ov for name, _, ov in specs}
        if sk not in spec_ov_map:
            return None

        global_active_id = self.get_active_release_id()
        if global_active_id is None:
            return None
        base_rel = self.get_release(global_active_id)
        if base_rel is None:
            return None

        strat_json, univ_json = _apply_model_overrides_to_payload(
            base_rel.strategy_json,
            base_rel.universe_spec_json,
            sk,
            spec_ov_map.get(sk, {}),
        )
        resolved_u_payload = base_rel.resolved_universe_json
        if sk == "etf_rotation":
            from astock_quant.strategy.models.etf_rotation import build_etf_rotation_watchlist_items
            from etf_quant.config import EtfStrategyConfig

            snap = _build_frozen_etf_snapshot(strat_json, refresh_from_yaml=True)
            strat_json["etf_config_snapshot"] = snap
            strat_json["etf_engine_version"] = str(
                snap.get("meta", {}).get("engine_version") or strat_json.get("etf_engine_version") or "v1.6"
            )
            resolved_u_payload = [
                it.model_dump()
                for it in build_etf_rotation_watchlist_items(EtfStrategyConfig.model_validate(snap))
            ]
        c_hash = compute_release_content_hash(
            strat_json,
            base_rel.profiles_json,
            univ_json,
            resolved_u_payload,
        )
        now = now_cn_iso()
        strat_s = json.dumps(strat_json, ensure_ascii=False)
        prof_s = json.dumps(base_rel.profiles_json, ensure_ascii=False)
        univ_s = json.dumps(univ_json, ensure_ascii=False)
        res_u_s = json.dumps(resolved_u_payload, ensure_ascii=False)

        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT release_id FROM config_releases WHERE strategy_key = ? ORDER BY release_id DESC LIMIT 1",
                (sk,),
            ).fetchone()
            if row is not None:
                rid = int(row["release_id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO config_releases (
                        strategy_key, version_tag, parent_release_id, content_hash,
                        strategy_json, profiles_json, universe_spec_json,
                        resolved_universe_json, note, created_at
                    ) VALUES (?, 'v1', NULL, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        sk,
                        c_hash,
                        strat_s,
                        prof_s,
                        univ_s,
                        res_u_s,
                        f"多策略独立初始化 ({sk})",
                        now,
                    ),
                )
                rid = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES (?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (f"active_release_id:{sk}", str(rid)),
                )
                conn.execute(
                    """
                    INSERT INTO release_audit_log (action, strategy_key, from_release_id, to_release_id, note, created_at)
                    VALUES ('publish', ?, NULL, ?, ?, ?)
                    """,
                    (sk, rid, f"Auto-seed v1 ({sk})", now),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO config_drafts (
                        draft_id, strategy_key, base_release_id, revision, strategy_json,
                        profiles_json, universe_spec_json, resolved_universe_json, updated_at
                    ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (sk, sk, rid, strat_s, prof_s, univ_s, res_u_s, now),
                )
        return self.get_release(rid)

    def get_active_release_id(self, strategy_key: str | None = None) -> int | None:
        if strategy_key is not None and str(strategy_key).strip():
            sk = str(strategy_key).strip()
            raw = self.db.get_meta(f"active_release_id:{sk}")
            if raw is not None and str(raw).strip():
                try:
                    return int(str(raw).strip())
                except ValueError:
                    pass
            with self.db._read_conn() as conn:
                row = conn.execute(
                    "SELECT MAX(release_id) AS rid FROM config_releases WHERE strategy_key = ?",
                    (sk,),
                ).fetchone()
            if row and row["rid"] is not None:
                return int(row["rid"])
            return None

        raw = self.db.get_meta("active_release_id")
        if raw is None or not str(raw).strip():
            return None
        try:
            return int(str(raw).strip())
        except ValueError:
            return None

    def get_release(self, release_id: int) -> ConfigRelease | None:
        with self.db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM config_releases WHERE release_id = ?",
                (int(release_id),),
            ).fetchone()
        return self._row_to_release(row) if row else None

    def get_active_release(self, strategy_key: str | None = None) -> ConfigRelease:
        active_id = self.get_active_release_id(strategy_key=strategy_key)
        if active_id is None and strategy_key and str(strategy_key).strip():
            seeded = self.ensure_strategy_line(str(strategy_key).strip())
            if seeded is not None:
                return seeded
        if active_id is None:
            if strategy_key:
                raise MissingActiveReleaseError(
                    f"策略 {strategy_key} 尚未配置活跃发布版本。"
                )
            raise MissingActiveReleaseError(
                "未配置 active_release_id；请先运行初始化引导（bootstrap_initial_release）。"
            )
        release = self.get_release(active_id)
        if release is None:
            raise MissingActiveReleaseError(
                f"active_release_id={active_id} 对应的发布快照不存在。"
            )
        return release

    def set_active_strategy(self, strategy_key: str, note: str = "") -> ConfigRelease:
        """Atomically switch the global active production strategy to `strategy_key`'s active release."""
        sk = str(strategy_key or "").strip()
        if not sk:
            raise ValueError("strategy_key 不能为空")
        self.ensure_strategy_line(sk)
        now = now_cn_iso()
        with self.db.transaction() as conn:
            meta_sk = conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (f"active_release_id:{sk}",),
            ).fetchone()
            target_rid: int | None = None
            if meta_sk and str(meta_sk["value"]).strip().isdigit():
                target_rid = int(str(meta_sk["value"]).strip())
            if target_rid is None:
                latest_row = conn.execute(
                    "SELECT release_id FROM config_releases WHERE strategy_key = ? ORDER BY release_id DESC LIMIT 1",
                    (sk,),
                ).fetchone()
                if latest_row is not None:
                    target_rid = int(latest_row["release_id"])
            if target_rid is None:
                raise KeyError(f"策略 {sk} 不存在已发布版本，无法切换为生产策略。")

            target_row = conn.execute(
                "SELECT * FROM config_releases WHERE release_id = ?",
                (target_rid,),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"策略 {sk} 的活跃版本 #{target_rid} 不存在。")

            prev_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'active_release_id'"
            ).fetchone()
            prev_rid = (
                int(prev_row["value"])
                if (prev_row and str(prev_row["value"]).strip().isdigit())
                else None
            )

            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_strategy_key', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (sk,),
            )
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(target_rid),),
            )
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"active_release_id:{sk}", str(target_rid)),
            )
            conn.execute(
                """
                INSERT INTO release_audit_log (action, strategy_key, from_release_id, to_release_id, note, created_at)
                VALUES ('switch_strategy', ?, ?, ?, ?, ?)
                """,
                (sk, prev_rid, target_rid, str(note or f"切换生产策略至 {sk}"), now),
            )
        return self._row_to_release(target_row)

    def list_releases(
        self,
        limit: int = 50,
        *,
        strategy_key: str | None = None,
        all_strategies: bool = False,
    ) -> list[ReleaseMeta]:
        global_active_id = self.get_active_release_id()
        eff_sk = None if all_strategies else (
            str(strategy_key).strip()
            if strategy_key is not None and str(strategy_key).strip()
            else self.get_active_strategy_key()
        )

        with self.db._read_conn() as conn:
            if eff_sk is None:
                rows = conn.execute(
                    """
                    SELECT release_id, strategy_key, version_tag, parent_release_id, content_hash,
                           resolved_universe_json, note, created_at
                    FROM config_releases
                    ORDER BY release_id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT release_id, strategy_key, version_tag, parent_release_id, content_hash,
                           resolved_universe_json, note, created_at
                    FROM config_releases
                    WHERE strategy_key = ?
                    ORDER BY release_id DESC
                    LIMIT ?
                    """,
                    (eff_sk, max(1, int(limit))),
                ).fetchall()
            meta_rows = conn.execute(
                "SELECT key, value FROM app_meta WHERE key LIKE 'active_release_id:%'"
            ).fetchall()
            latest_rows = conn.execute(
                "SELECT strategy_key, MAX(release_id) AS rid FROM config_releases GROUP BY strategy_key"
            ).fetchall()

        active_by_sk: dict[str, int | None] = {
            str(r["strategy_key"]): int(r["rid"])
            for r in latest_rows
            if r["strategy_key"] and r["rid"] is not None
        }
        prefix = "active_release_id:"
        for mr in meta_rows:
            k_str = str(mr["key"] or "")
            v_str = str(mr["value"] or "").strip()
            if k_str.startswith(prefix) and v_str.isdigit():
                active_by_sk[k_str[len(prefix):]] = int(v_str)

        out: list[ReleaseMeta] = []
        for r in rows:
            rid = int(r["release_id"])
            sk = str(r["strategy_key"] or "alpha_static_pit")
            universe = json.loads(r["resolved_universe_json"])
            out.append(
                ReleaseMeta(
                    release_id=rid,
                    strategy_key=sk,
                    version_tag=str(r["version_tag"]),
                    parent_release_id=(
                        int(r["parent_release_id"])
                        if r["parent_release_id"] is not None
                        else None
                    ),
                    content_hash=str(r["content_hash"]),
                    note=str(r["note"]),
                    created_at=str(r["created_at"]),
                    is_active=(rid == active_by_sk[sk]),
                    is_global_active=(rid == global_active_id),
                    universe_count=len(universe),
                )
            )
        return out

    def list_audit_log(
        self,
        limit: int = 100,
        *,
        strategy_key: str | None = None,
    ) -> list[ReleaseAuditEntry]:
        with self.db._read_conn() as conn:
            if strategy_key is not None and str(strategy_key).strip():
                rows = conn.execute(
                    """
                    SELECT audit_id, strategy_key, action, from_release_id, to_release_id, note, created_at
                    FROM release_audit_log
                    WHERE strategy_key = ?
                    ORDER BY audit_id DESC
                    LIMIT ?
                    """,
                    (str(strategy_key).strip(), max(1, int(limit))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT audit_id, strategy_key, action, from_release_id, to_release_id, note, created_at
                    FROM release_audit_log
                    ORDER BY audit_id DESC
                    LIMIT ?
                    """,
                    (max(1, int(limit)),),
                ).fetchall()
        return [
            ReleaseAuditEntry(
                audit_id=int(r["audit_id"]),
                strategy_key=str(r["strategy_key"] or ""),
                action=str(r["action"]),
                from_release_id=(
                    int(r["from_release_id"]) if r["from_release_id"] is not None else None
                ),
                to_release_id=int(r["to_release_id"]),
                note=str(r["note"]),
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]

    def get_deleted_strategy_keys(self) -> set[str]:
        raw = self.db.get_meta("deleted_strategy_keys")
        if not raw:
            return set()
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                return {str(x).strip() for x in items if str(x).strip()}
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Ignoring malformed deleted_strategy_keys meta: %s", exc)
        return set()

    def delete_strategy_line(self, strategy_key: str) -> dict[str, int]:
        """Permanently delete a non-active strategy line and prevent auto-reseeding."""
        sk = str(strategy_key or "").strip()
        if not sk:
            raise ValueError("strategy_key 不能为空")
        active_sk = self.get_active_strategy_key()
        if sk == active_sk:
            raise ValueError(f"无法删除当前线上生产策略 {sk}，请先切换生产策略")

        with self.db.transaction() as conn:
            bound = conn.execute(
                "SELECT account FROM accounts WHERE strategy_key = ? AND status = 'active'",
                (sk,),
            ).fetchall()
            if bound:
                acct_names = ", ".join(str(r["account"]) for r in bound)
                raise ValueError(f"策略 {sk} 仍被活跃账户 ({acct_names}) 绑定，无法删除")

            rel_ids = [
                int(r["release_id"])
                for r in conn.execute(
                    "SELECT release_id FROM config_releases WHERE strategy_key = ?",
                    (sk,),
                ).fetchall()
            ]
            if rel_ids:
                placeholders = ",".join("?" for _ in rel_ids)
                conn.execute(
                    f"UPDATE config_releases SET parent_release_id = NULL WHERE parent_release_id IN ({placeholders})",
                    rel_ids,
                )

            drafts_deleted = conn.execute(
                "DELETE FROM config_drafts WHERE strategy_key = ?",
                (sk,),
            ).rowcount
            releases_deleted = conn.execute(
                "DELETE FROM config_releases WHERE strategy_key = ?",
                (sk,),
            ).rowcount
            audits_deleted = conn.execute(
                "DELETE FROM release_audit_log WHERE strategy_key = ?",
                (sk,),
            ).rowcount
            conn.execute(
                "DELETE FROM app_meta WHERE key = ?",
                (f"active_release_id:{sk}",),
            )

            deleted_keys = self.get_deleted_strategy_keys()
            deleted_keys.add(sk)
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('deleted_strategy_keys', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(sorted(deleted_keys), ensure_ascii=False),),
            )

        return {
            "drafts_deleted": int(drafts_deleted),
            "releases_deleted": int(releases_deleted),
            "audits_deleted": int(audits_deleted),
        }

    def list_strategy_lines(self, *, ensure_registered: bool = False) -> list[StrategyLineSummary]:
        """Return per-strategy summary across all registered & persisted strategy lines."""
        active_sk = self.get_active_strategy_key()
        deleted_keys = self.get_deleted_strategy_keys()
        specs = _get_registered_strategy_specs()
        label_map = {name: label for name, label, _ in specs}
        ordered_keys: list[str] = [name for name, _, _ in specs if name not in deleted_keys]

        if ensure_registered and self.get_active_release_id() is not None:
            for name in ordered_keys:
                self.ensure_strategy_line(name)

        with self.db._read_conn() as conn:
            db_keys = [
                str(r["strategy_key"])
                for r in conn.execute(
                    "SELECT DISTINCT strategy_key FROM config_releases ORDER BY strategy_key ASC"
                ).fetchall()
                if r["strategy_key"]
            ]
            rel_counts = {
                str(r["strategy_key"]): int(r["cnt"])
                for r in conn.execute(
                    "SELECT strategy_key, COUNT(*) AS cnt FROM config_releases GROUP BY strategy_key"
                ).fetchall()
            }

        for k in db_keys:
            if k not in ordered_keys and k not in deleted_keys:
                ordered_keys.append(k)

        summaries: list[StrategyLineSummary] = []
        for sk in ordered_keys:
            if sk not in rel_counts:
                continue
            active_rel = self.get_active_release(strategy_key=sk)
            draft = self.get_draft(strategy_key=sk)
            diffs = self.compute_draft_diff(draft, active_rel)
            summaries.append(
                StrategyLineSummary(
                    strategy_key=sk,
                    label=label_map.get(sk, sk),
                    is_active_strategy=(sk == active_sk),
                    active_release_id=active_rel.release_id,
                    active_version_tag=active_rel.version_tag,
                    active_content_hash=active_rel.content_hash,
                    draft_id=draft.draft_id,
                    draft_revision=draft.revision,
                    draft_changes_count=len(diffs),
                    release_count=rel_counts.get(sk, 0),
                    universe_count=len(active_rel.resolved_universe_json),
                    updated_at=draft.updated_at or active_rel.created_at,
                )
            )
        # Keep active production strategy first for UX clarity
        summaries.sort(key=lambda s: (0 if s.is_active_strategy else 1))
        return summaries
