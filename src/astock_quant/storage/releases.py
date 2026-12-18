from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

import yaml

from astock_quant.config import (
    DEFAULT_CONFIG_PATH,
    PROJECT_ROOT,
    USER_CONFIG_PATH,
    AppConfig,
    RiskProfile,
    StrategyConfig,
    UniverseConfig,
    _deep_merge,
)
from astock_quant.core.time_utils import now_cn_iso
from astock_quant.models import (
    ConfigDraft,
    ConfigRelease,
    DraftDiffItem,
    InstrumentMeta,
    ReleaseAuditEntry,
    ReleaseMeta,
    StrategyLineSummary,
    WatchlistItem,
)

logger = logging.getLogger(__name__)

_VERSION_NUM_RE = re.compile(r"^v(\d+)$")


class MissingActiveReleaseError(RuntimeError):
    """Raised in Fail-Closed production paths when no active release is configured."""


class RevisionConflictError(RuntimeError):
    """Raised when optimistic lock expected_revision or expected_active_release_id mismatches."""


class ReleaseValidationError(ValueError):
    """Raised when a draft fails validation before publishing."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


def compute_release_content_hash(
    strategy_json: dict[str, Any],
    profiles_json: dict[str, Any],
    universe_spec_json: dict[str, Any],
    resolved_universe_json: list[dict[str, Any]],
) -> str:
    """Compute deterministic SHA-256 hex digest over normalized release payload."""
    canonical = {
        "strategy": strategy_json,
        "profiles": profiles_json,
        "universe_spec": universe_spec_json,
        "resolved_universe": sorted(
            resolved_universe_json,
            key=lambda x: str(x.get("code", "")),
        ),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(raw).hexdigest()


def _flatten_dict(data: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if isinstance(data, dict):
        for k in sorted(data.keys()):
            key_path = f"{prefix}.{k}" if prefix else str(k)
            val = data[k]
            if isinstance(val, dict):
                out.update(_flatten_dict(val, key_path))
            else:
                out[key_path] = val
    else:
        out[prefix] = data
    return out


def _get_registered_strategy_specs() -> list[tuple[str, str, dict[str, Any]]]:
    try:
        from astock_quant.strategy.bootstrap import bootstrap_strategies
        from astock_quant.strategy.models.base import ALPHA_MODEL_REGISTRY

        bootstrap_strategies()
        return [
            (spec.name, spec.label, dict(spec.default_overrides))
            for spec in ALPHA_MODEL_REGISTRY.list_specs()
        ]
    except Exception:
        return [
            ("alpha_static_pit", "PIT基本面静态 (alpha_static_pit)", {}),
            ("alpha_ml", "机器学习 (alpha_ml)", {}),
        ]


def _apply_model_overrides_to_payload(
    strategy_json: dict[str, Any],
    universe_spec_json: dict[str, Any],
    strategy_key: str,
    spec_overrides: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    strat_copy = json.loads(json.dumps(strategy_json))
    univ_copy = json.loads(json.dumps(universe_spec_json))
    merged_ov: dict[str, Any] = dict(spec_overrides or {})
    raw_model_ov = (strategy_json.get("model_overrides") or {}).get(strategy_key)
    if isinstance(raw_model_ov, dict):
        merged_ov.update(raw_model_ov)
    strat_fields = set(StrategyConfig.model_fields.keys())
    univ_fields = set(UniverseConfig.model_fields.keys())
    for k, v in merged_ov.items():
        if k in strat_copy or k in strat_fields:
            strat_copy[k] = v
        elif k in univ_copy or k in univ_fields:
            univ_copy[k] = v
    strat_copy["scoring_mode"] = strategy_key
    strat_copy["model_overrides"] = {}
    return strat_copy, univ_copy


def _build_frozen_etf_snapshot(
    strat_payload: dict[str, Any],
    *,
    refresh_from_yaml: bool = False,
    yaml_path: str | Path | None = None,
) -> dict[str, Any]:
    """Freeze full EtfStrategyConfig (core assets, pools, instruments/fallbacks, etc.) synced with scalar strategy_json."""
    from astock_quant.services.etf_research_adapter import build_etf_config_from_app_config
    from etf_quant.config import EtfStrategyConfig, load_etf_config

    existing_snap = strat_payload.get("etf_config_snapshot")
    if refresh_from_yaml or not (isinstance(existing_snap, dict) and existing_snap):
        base_cfg = load_etf_config(yaml_path)
        base_snap = base_cfg.model_dump(mode="json")
    else:
        base_cfg = EtfStrategyConfig.model_validate(existing_snap)
        base_snap = base_cfg.model_dump(mode="json")

    tmp_strat = dict(strat_payload)
    tmp_strat["etf_config_snapshot"] = base_snap
    app_cfg = AppConfig(strategy=StrategyConfig.model_validate(tmp_strat))
    merged_cfg = build_etf_config_from_app_config(app_cfg, db_path="data/quant.db")
    return merged_cfg.model_dump(mode="json")


class ReleaseRepository:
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

    def resolve_draft_key(
        self,
        draft_id: str = "default",
        strategy_key: str | None = None,
    ) -> tuple[str, str]:
        """Resolve (canonical_draft_id, strategy_key) preserving legacy 'default' alias."""
        clean_sk = str(strategy_key or "").strip()
        clean_did = str(draft_id or "default").strip() or "default"
        if clean_sk:
            return (clean_sk if clean_did == "default" else clean_did), clean_sk
        if clean_did == "default":
            sk = self.get_active_strategy_key()
            return sk, sk
        if self.has_strategy(clean_did):
            return clean_did, clean_did
        return clean_did, self.get_active_strategy_key()

    def get_draft(
        self,
        draft_id: str = "default",
        *,
        strategy_key: str | None = None,
    ) -> ConfigDraft:
        canonical_id, eff_sk = self.resolve_draft_key(draft_id=draft_id, strategy_key=strategy_key)
        with self.db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM config_drafts WHERE draft_id = ?",
                (canonical_id,),
            ).fetchone()
        if row:
            return self._row_to_draft(row)

        # Auto-seed draft from that strategy's active release if absent
        active = self.get_active_release(strategy_key=eff_sk)
        now = now_cn_iso()
        draft = ConfigDraft(
            draft_id=canonical_id,
            strategy_key=eff_sk,
            base_release_id=active.release_id,
            revision=1,
            strategy_json=dict(active.strategy_json),
            profiles_json=dict(active.profiles_json),
            universe_spec_json=dict(active.universe_spec_json),
            resolved_universe_json=list(active.resolved_universe_json),
            updated_at=now,
        )
        with self.db.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO config_drafts (
                    draft_id, strategy_key, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.draft_id,
                    draft.strategy_key,
                    draft.base_release_id,
                    draft.revision,
                    json.dumps(draft.strategy_json, ensure_ascii=False),
                    json.dumps(draft.profiles_json, ensure_ascii=False),
                    json.dumps(draft.universe_spec_json, ensure_ascii=False),
                    json.dumps(draft.resolved_universe_json, ensure_ascii=False),
                    draft.updated_at,
                ),
            )
        return self.get_draft(draft_id=canonical_id, strategy_key=eff_sk)

    def save_draft(self, draft: ConfigDraft, expected_revision: int) -> ConfigDraft:
        now = now_cn_iso()
        strat_payload = dict(draft.strategy_json)
        if draft.strategy_key and self.has_strategy(draft.strategy_key):
            strat_payload["scoring_mode"] = draft.strategy_key
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT revision, strategy_key FROM config_drafts WHERE draft_id = ?",
                (draft.draft_id,),
            ).fetchone()
            if row is None:
                raise RevisionConflictError(f"草稿不存在: {draft.draft_id}")
            current_rev = int(row["revision"])
            if current_rev != int(expected_revision):
                raise RevisionConflictError(
                    f"草稿版本冲突: expected_revision={expected_revision}, actual={current_rev}"
                )
            eff_sk = str(draft.strategy_key or row["strategy_key"] or strat_payload.get("scoring_mode") or "alpha_static_pit")
            new_rev = current_rev + 1
            conn.execute(
                """
                UPDATE config_drafts
                SET strategy_key = ?,
                    base_release_id = ?,
                    revision = ?,
                    strategy_json = ?,
                    profiles_json = ?,
                    universe_spec_json = ?,
                    resolved_universe_json = ?,
                    updated_at = ?
                WHERE draft_id = ? AND revision = ?
                """,
                (
                    eff_sk,
                    int(draft.base_release_id),
                    new_rev,
                    json.dumps(strat_payload, ensure_ascii=False),
                    json.dumps(draft.profiles_json, ensure_ascii=False),
                    json.dumps(draft.universe_spec_json, ensure_ascii=False),
                    json.dumps(draft.resolved_universe_json, ensure_ascii=False),
                    now,
                    draft.draft_id,
                    current_rev,
                ),
            )
        return draft.model_copy(
            update={
                "strategy_key": eff_sk,
                "strategy_json": strat_payload,
                "revision": new_rev,
                "updated_at": now,
            }
        )

    def reset_draft(
        self,
        draft_id: str = "default",
        *,
        strategy_key: str | None = None,
    ) -> ConfigDraft:
        canonical_id, eff_sk = self.resolve_draft_key(draft_id=draft_id, strategy_key=strategy_key)
        active = self.get_active_release(strategy_key=eff_sk)
        now = now_cn_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM config_drafts WHERE draft_id = ?",
                (canonical_id,),
            ).fetchone()
            new_rev = int(row["revision"]) + 1 if row else 1
            conn.execute(
                """
                INSERT INTO config_drafts (
                    draft_id, strategy_key, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    strategy_key = excluded.strategy_key,
                    base_release_id = excluded.base_release_id,
                    revision = excluded.revision,
                    strategy_json = excluded.strategy_json,
                    profiles_json = excluded.profiles_json,
                    universe_spec_json = excluded.universe_spec_json,
                    resolved_universe_json = excluded.resolved_universe_json,
                    updated_at = excluded.updated_at
                """,
                (
                    canonical_id,
                    eff_sk,
                    active.release_id,
                    new_rev,
                    json.dumps(active.strategy_json, ensure_ascii=False),
                    json.dumps(active.profiles_json, ensure_ascii=False),
                    json.dumps(active.universe_spec_json, ensure_ascii=False),
                    json.dumps(active.resolved_universe_json, ensure_ascii=False),
                    now,
                ),
            )
        return self.get_draft(draft_id=canonical_id, strategy_key=eff_sk)

    @staticmethod
    def validate_release_payload(
        strategy_json: dict[str, Any],
        profiles_json: dict[str, Any],
        universe_spec_json: dict[str, Any],
        resolved_universe_json: list[dict[str, Any]],
    ) -> list[str]:
        errors: list[str] = []
        try:
            strat = StrategyConfig.model_validate(strategy_json)
            w_sum = (
                strat.weights.trend_quality
                + strat.weights.tail_stability
                + strat.weights.volume_price_alpha
                + strat.weights.pullback_control
            )
            if w_sum <= 0.0:
                errors.append("策略因子权重总和必须大于 0。")
            if strat.scoring_mode == "etf_rotation":
                if (strat.etf_core_weight + strat.etf_satellite_weight) <= 0.0:
                    errors.append("ETF 轮动 Core 与 Satellite 权重之和必须大于 0。")
                try:
                    from etf_quant.engines import normalize_etf_engine_version

                    normalize_etf_engine_version(strat.etf_engine_version)
                except ValueError as exc:
                    errors.append(f"etf_engine_version 校验失败: {exc}")
                if strat.etf_config_snapshot is not None:
                    try:
                        from etf_quant.config import EtfStrategyConfig

                        snap_cfg = EtfStrategyConfig.model_validate(strat.etf_config_snapshot)
                        if strat.etf_satellite_pool_name not in snap_cfg.pools:
                            errors.append(
                                f"etf_satellite_pool_name={strat.etf_satellite_pool_name} 不存在于 ETF 配置快照 pools 中。"
                            )
                    except Exception as exc:
                        errors.append(f"etf_config_snapshot 校验失败: {exc}")
        except Exception as exc:
            errors.append(f"strategy_json 校验失败: {exc}")
            strat = None

        if not profiles_json:
            errors.append("profiles_json 不能为空。")
        else:
            for pname, pval in profiles_json.items():
                try:
                    RiskProfile.model_validate(pval)
                except Exception as exc:
                    errors.append(f"风控档位 {pname} 校验失败: {exc}")
            if strat is not None and strat.active_profile not in profiles_json:
                errors.append(f"active_profile={strat.active_profile} 不存在于 profiles_json 中。")

        try:
            UniverseConfig.model_validate(universe_spec_json)
        except Exception as exc:
            errors.append(f"universe_spec_json 校验失败: {exc}")

        if not resolved_universe_json:
            errors.append("禁止发布空标的池（resolved_universe_json 不能为空）。")
        else:
            seen_codes: set[str] = set()
            for idx, item in enumerate(resolved_universe_json):
                try:
                    wl = WatchlistItem.model_validate(item)
                    if wl.code in seen_codes:
                        errors.append(f"标的池存在重复代码: {wl.code}")
                    seen_codes.add(wl.code)
                except Exception as exc:
                    errors.append(f"resolved_universe_json[{idx}] 校验失败: {exc}")

        return errors

    @staticmethod
    def compute_draft_diff(
        draft: ConfigDraft,
        active_release: ConfigRelease,
    ) -> list[DraftDiffItem]:
        diffs: list[DraftDiffItem] = []

        for section, old_obj, new_obj in (
            ("strategy", active_release.strategy_json, draft.strategy_json),
            ("profiles", active_release.profiles_json, draft.profiles_json),
            ("universe_spec", active_release.universe_spec_json, draft.universe_spec_json),
        ):
            old_flat = _flatten_dict(old_obj)
            new_flat = _flatten_dict(new_obj)
            all_keys = sorted(set(old_flat.keys()) | set(new_flat.keys()))
            for k in all_keys:
                in_old = k in old_flat
                in_new = k in new_flat
                if not in_old and in_new:
                    diffs.append(
                        DraftDiffItem(
                            section=section,
                            path=k,
                            change_type="added",
                            old_value=None,
                            new_value=new_flat[k],
                        )
                    )
                elif in_old and not in_new:
                    diffs.append(
                        DraftDiffItem(
                            section=section,
                            path=k,
                            change_type="removed",
                            old_value=old_flat[k],
                            new_value=None,
                        )
                    )
                elif old_flat[k] != new_flat[k]:
                    diffs.append(
                        DraftDiffItem(
                            section=section,
                            path=k,
                            change_type="modified",
                            old_value=old_flat[k],
                            new_value=new_flat[k],
                        )
                    )

        old_u = {str(x["code"]): x for x in active_release.resolved_universe_json if x.get("code")}
        new_u = {str(x["code"]): x for x in draft.resolved_universe_json if x.get("code")}
        for code in sorted(set(old_u.keys()) | set(new_u.keys())):
            if code not in old_u:
                diffs.append(
                    DraftDiffItem(
                        section="resolved_universe",
                        path=code,
                        change_type="added",
                        old_value=None,
                        new_value=new_u[code],
                    )
                )
            elif code not in new_u:
                diffs.append(
                    DraftDiffItem(
                        section="resolved_universe",
                        path=code,
                        change_type="removed",
                        old_value=old_u[code],
                        new_value=None,
                    )
                )
            elif old_u[code] != new_u[code]:
                diffs.append(
                    DraftDiffItem(
                        section="resolved_universe",
                        path=code,
                        change_type="modified",
                        old_value=old_u[code],
                        new_value=new_u[code],
                    )
                )

        return diffs

    @staticmethod
    def _next_version_tag_for_strategy(conn, strategy_key: str) -> str:
        rows = conn.execute(
            "SELECT version_tag FROM config_releases WHERE strategy_key = ?",
            (strategy_key,),
        ).fetchall()
        max_num = 0
        for r in rows:
            m = _VERSION_NUM_RE.match(str(r["version_tag"] or "").strip())
            if m:
                max_num = max(max_num, int(m.group(1)))
        return f"v{max_num + 1}"

    def publish_draft(
        self,
        note: str,
        expected_revision: int,
        expected_active_release_id: int | None = None,
        draft_id: str = "default",
        *,
        strategy_key: str | None = None,
        activate_strategy: bool = False,
    ) -> ConfigRelease:
        now = now_cn_iso()
        canonical_id, eff_sk = self.resolve_draft_key(draft_id=draft_id, strategy_key=strategy_key)
        with self.db.transaction() as conn:
            d_row = conn.execute(
                "SELECT * FROM config_drafts WHERE draft_id = ?",
                (canonical_id,),
            ).fetchone()
            if d_row is None:
                raise RevisionConflictError(f"草稿不存在: {canonical_id}")
            draft = self._row_to_draft(d_row)
            eff_sk = draft.strategy_key or eff_sk
            if draft.revision != int(expected_revision):
                raise RevisionConflictError(
                    f"发布失败：草稿版本冲突 expected_revision={expected_revision}, actual={draft.revision}"
                )

            sk_meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (f"active_release_id:{eff_sk}",),
            ).fetchone()
            current_sk_active_id = (
                int(sk_meta_row["value"])
                if (sk_meta_row and str(sk_meta_row["value"]).strip().isdigit())
                else None
            )
            if current_sk_active_id is None:
                latest_sk = conn.execute(
                    "SELECT MAX(release_id) AS rid FROM config_releases WHERE strategy_key = ?",
                    (eff_sk,),
                ).fetchone()
                if latest_sk and latest_sk["rid"] is not None:
                    current_sk_active_id = int(latest_sk["rid"])

            if (
                expected_active_release_id is not None
                and current_sk_active_id != int(expected_active_release_id)
            ):
                raise RevisionConflictError(
                    f"发布失败：当前生效版本已变更 expected_active_release_id={expected_active_release_id}, actual={current_sk_active_id}"
                )

            strat_payload = dict(draft.strategy_json)
            strat_payload["scoring_mode"] = eff_sk

            errors = self.validate_release_payload(
                strat_payload,
                draft.profiles_json,
                draft.universe_spec_json,
                draft.resolved_universe_json,
            )
            if errors:
                raise ReleaseValidationError(errors)

            if eff_sk == "etf_rotation":
                from etf_quant.engines import normalize_etf_engine_version

                strat_payload["etf_engine_version"] = normalize_etf_engine_version(
                    strat_payload.get("etf_engine_version")
                )
                strat_payload["etf_config_snapshot"] = _build_frozen_etf_snapshot(
                    strat_payload, refresh_from_yaml=False
                )

            version_tag = self._next_version_tag_for_strategy(conn, eff_sk)
            content_hash = compute_release_content_hash(
                strat_payload,
                draft.profiles_json,
                draft.universe_spec_json,
                draft.resolved_universe_json,
            )

            cur = conn.execute(
                """
                INSERT INTO config_releases (
                    strategy_key, version_tag, parent_release_id, content_hash,
                    strategy_json, profiles_json, universe_spec_json,
                    resolved_universe_json, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    eff_sk,
                    version_tag,
                    current_sk_active_id,
                    content_hash,
                    json.dumps(strat_payload, ensure_ascii=False),
                    json.dumps(draft.profiles_json, ensure_ascii=False),
                    json.dumps(draft.universe_spec_json, ensure_ascii=False),
                    json.dumps(draft.resolved_universe_json, ensure_ascii=False),
                    str(note or ""),
                    now,
                ),
            )
            new_release_id = int(cur.lastrowid)

            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"active_release_id:{eff_sk}", str(new_release_id)),
            )

            global_sk_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'active_strategy_key'"
            ).fetchone()
            global_active_sk = (
                str(global_sk_row["value"]).strip()
                if (global_sk_row and str(global_sk_row["value"]).strip())
                else eff_sk
            )
            if activate_strategy or eff_sk == global_active_sk:
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_strategy_key', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (eff_sk,),
                )
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(new_release_id),),
                )

            conn.execute(
                """
                INSERT INTO release_audit_log (action, strategy_key, from_release_id, to_release_id, note, created_at)
                VALUES ('publish', ?, ?, ?, ?, ?)
                """,
                (eff_sk, current_sk_active_id, new_release_id, str(note or ""), now),
            )
            conn.execute(
                """
                UPDATE config_drafts
                SET base_release_id = ?, revision = revision + 1, strategy_json = ?, updated_at = ?
                WHERE draft_id = ?
                """,
                (new_release_id, json.dumps(strat_payload, ensure_ascii=False), now, canonical_id),
            )

        release = self.get_release(new_release_id)
        assert release is not None
        return release

    def rollback_to_release(
        self,
        target_release_id: int,
        note: str = "",
        expected_active_release_id: int | None = None,
    ) -> ConfigRelease:
        """Pure O(1) atomic pointer switch back to an existing immutable release row within its strategy line."""
        now = now_cn_iso()
        with self.db.transaction() as conn:
            target_row = conn.execute(
                "SELECT * FROM config_releases WHERE release_id = ?",
                (int(target_release_id),),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"目标回滚版本不存在: release_id={target_release_id}")

            target_sk = str(target_row["strategy_key"] or "alpha_static_pit")
            sk_meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = ?",
                (f"active_release_id:{target_sk}",),
            ).fetchone()
            current_sk_active_id = (
                int(sk_meta_row["value"])
                if (sk_meta_row and str(sk_meta_row["value"]).strip().isdigit())
                else None
            )
            if current_sk_active_id is None:
                global_meta = conn.execute(
                    "SELECT value FROM app_meta WHERE key = 'active_release_id'"
                ).fetchone()
                if global_meta and str(global_meta["value"]).strip().isdigit():
                    current_sk_active_id = int(str(global_meta["value"]).strip())

            if (
                expected_active_release_id is not None
                and current_sk_active_id != int(expected_active_release_id)
            ):
                raise RevisionConflictError(
                    f"回滚失败：当前生效版本已变更 expected_active_release_id={expected_active_release_id}, actual={current_sk_active_id}"
                )

            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (f"active_release_id:{target_sk}", str(int(target_release_id))),
            )

            global_sk_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'active_strategy_key'"
            ).fetchone()
            global_active_sk = (
                str(global_sk_row["value"]).strip()
                if (global_sk_row and str(global_sk_row["value"]).strip())
                else target_sk
            )
            if target_sk == global_active_sk:
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (str(int(target_release_id)),),
                )

            conn.execute(
                """
                INSERT INTO release_audit_log (action, strategy_key, from_release_id, to_release_id, note, created_at)
                VALUES ('rollback', ?, ?, ?, ?, ?)
                """,
                (target_sk, current_sk_active_id, int(target_release_id), str(note or ""), now),
            )

        return self._row_to_release(target_row)

    def sync_etf_yaml_to_draft(
        self,
        *,
        draft_id: str = "default",
        strategy_key: str = "etf_rotation",
        expected_revision: int | None = None,
        yaml_path: str | Path | None = None,
        sync_resolved_universe: bool = True,
    ) -> ConfigDraft:
        """Reload live config/etf_strategy.yaml into the etf_rotation draft snapshot & scalar fields."""
        from astock_quant.strategy.models.etf_rotation import build_etf_rotation_watchlist_items
        from etf_quant.config import load_etf_config
        from etf_quant.engines import normalize_etf_engine_version

        draft = self.get_draft(draft_id=draft_id, strategy_key=strategy_key)
        yaml_cfg = load_etf_config(yaml_path)
        yaml_cfg.meta.db_path = "data/quant.db"
        snap = yaml_cfg.model_dump(mode="json")

        strat = dict(draft.strategy_json)
        strat["scoring_mode"] = draft.strategy_key
        strat["etf_engine_version"] = normalize_etf_engine_version(yaml_cfg.meta.engine_version)
        strat["etf_config_snapshot"] = snap
        strat["etf_allocation_mode"] = yaml_cfg.portfolio.allocation_mode
        strat["etf_core_weight"] = float(yaml_cfg.portfolio.core_weight)
        strat["etf_satellite_weight"] = float(yaml_cfg.portfolio.satellite_weight)
        strat["etf_dynamic_vol_window"] = int(yaml_cfg.portfolio.dynamic_vol_window)
        strat["etf_core_weighting_method"] = yaml_cfg.core.weighting_method
        strat["etf_core_vol_window"] = int(yaml_cfg.core.vol_window)
        strat["etf_core_max_asset_weight"] = (
            1.0 if yaml_cfg.core.max_asset_weight is None else float(yaml_cfg.core.max_asset_weight)
        )
        strat["etf_core_rebalance_freq"] = yaml_cfg.core.rebalance_freq
        strat["etf_core_drift_deadband"] = float(yaml_cfg.core.drift_deadband)
        strat["etf_satellite_pool_name"] = str(yaml_cfg.satellite.pool_name)
        strat["etf_satellite_score_method"] = yaml_cfg.satellite.score_method
        strat["etf_satellite_lookback_days"] = int(yaml_cfg.satellite.lookback_days)
        strat["etf_satellite_volume_factor_weight"] = (
            0.0 if yaml_cfg.satellite.volume_factor == "none" else float(yaml_cfg.satellite.volume_factor_weight)
        )
        strat["etf_satellite_trend_filter"] = yaml_cfg.satellite.trend_filter
        strat["etf_satellite_ma_window"] = int(yaml_cfg.satellite.ma_window)
        strat["etf_satellite_vol_percentile_cap"] = (
            1.0 if yaml_cfg.satellite.vol_percentile_cap is None else float(yaml_cfg.satellite.vol_percentile_cap)
        )
        strat["etf_satellite_top_k"] = int(yaml_cfg.satellite.top_k)
        strat["etf_satellite_weighting_method"] = yaml_cfg.satellite.weighting_method
        strat["etf_satellite_rebalance_freq"] = yaml_cfg.satellite.rebalance_freq
        strat["etf_satellite_exit_rank"] = int(yaml_cfg.satellite.exit_rank)
        strat["etf_max_premium_rate"] = float(yaml_cfg.portfolio.max_premium_rate)
        strat["etf_holding_high_premium_rotate_rate"] = float(
            yaml_cfg.portfolio.holding_high_premium_rotate_rate or 0.08
        )
        strat["etf_min_trade_amount"] = float(yaml_cfg.portfolio.min_trade_amount)
        strat["cash_buffer_ratio"] = float(yaml_cfg.portfolio.cash_buffer_ratio)
        strat["etf_slippage_rate"] = float(yaml_cfg.execution.slippage_rate)
        strat["etf_exempt_min5"] = bool(yaml_cfg.execution.exempt_min5)

        updates: dict[str, Any] = {"strategy_json": strat}
        if sync_resolved_universe:
            updates["resolved_universe_json"] = [
                it.model_dump() for it in build_etf_rotation_watchlist_items(yaml_cfg)
            ]
        eff_rev = draft.revision if expected_revision is None else int(expected_revision)
        return self.save_draft(draft.model_copy(update=updates), expected_revision=eff_rev)

    def build_app_config_from_release(
        self,
        infra_config: AppConfig,
        release: ConfigRelease,
    ) -> AppConfig:
        """Assemble immutable AppConfig by overlaying control-plane release onto infra_config."""
        strategy = StrategyConfig.model_validate(release.strategy_json)
        profiles = {
            k: RiskProfile.model_validate(v) for k, v in release.profiles_json.items()
        }
        universe = UniverseConfig.model_validate(release.universe_spec_json)
        return infra_config.model_copy(
            update={
                "strategy": strategy,
                "profiles": profiles,
                "universe": universe,
            }
        )

    def build_app_config_from_draft(
        self,
        infra_config: AppConfig,
        draft: ConfigDraft,
    ) -> AppConfig:
        strategy = StrategyConfig.model_validate(draft.strategy_json)
        profiles = {
            k: RiskProfile.model_validate(v) for k, v in draft.profiles_json.items()
        }
        universe = UniverseConfig.model_validate(draft.universe_spec_json)
        return infra_config.model_copy(
            update={
                "strategy": strategy,
                "profiles": profiles,
                "universe": universe,
            }
        )

    def bootstrap_initial_release(
        self,
        config_dir: Path | str | None = None,
        *,
        seed_all_strategies: bool = False,
    ) -> ConfigRelease:
        """Idempotently import default.yaml + user.yaml (read-only) + watchlist into independent per-strategy v1 releases."""
        active_id = self.get_active_release_id()
        if active_id is not None:
            existing = self.get_release(active_id)
            if existing is not None:
                return existing

        cdir = Path(config_dir) if config_dir is not None else (PROJECT_ROOT / "config")
        default_path = cdir / "default.yaml" if (cdir / "default.yaml").exists() else DEFAULT_CONFIG_PATH
        user_path = cdir / "user.yaml" if config_dir is not None else USER_CONFIG_PATH

        raw: dict[str, Any] = {}
        if default_path.exists():
            raw = yaml.safe_load(default_path.read_text(encoding="utf-8")) or {}
        if user_path.exists():
            user_raw = yaml.safe_load(user_path.read_text(encoding="utf-8")) or {}
            if isinstance(user_raw, dict):
                raw = _deep_merge(raw, user_raw)
        cfg = AppConfig.model_validate(raw)

        # Read watchlist (read-only) or fall back to default_watchlist seeds
        wl_items = self.db.list_watchlist(enabled_only=True)
        if not wl_items and cfg.default_watchlist:
            from astock_quant.data.symbol import default_limit_pct, detect_asset_type, normalize_code

            for seed in cfg.default_watchlist:
                code = normalize_code(seed.code)
                atype = detect_asset_type(code)
                wl_items.append(
                    WatchlistItem(
                        code=code,
                        name=seed.name or code,
                        asset_type=atype,
                        limit_pct=default_limit_pct(code, atype, seed.name),
                        use_market_regime=seed.use_market_regime,
                        enabled=True,
                        benchmark_code=seed.benchmark_code,
                    )
                )

        if wl_items:
            metas = [
                InstrumentMeta(
                    code=w.code,
                    name=w.name,
                    asset_type=w.asset_type,
                    limit_pct=w.limit_pct,
                    benchmark_code=w.benchmark_code,
                )
                for w in wl_items
            ]
            self.db.upsert_instruments_batch(metas, overwrite_manual_fields=False)

        base_strategy_json = cfg.strategy.model_dump(mode="json")
        profiles_json = {k: v.model_dump(mode="json") for k, v in cfg.profiles.items()}
        base_universe_spec_json = cfg.universe.model_dump(mode="json")
        resolved_universe_json = [
            {
                "code": w.code,
                "name": w.name,
                "asset_type": w.asset_type.value,
                "limit_pct": float(w.limit_pct),
                "use_market_regime": bool(w.use_market_regime),
                "enabled": True,
                "notes": w.notes,
                "benchmark_code": w.benchmark_code,
            }
            for w in wl_items
        ]
        now = now_cn_iso()

        primary_sk = str(cfg.strategy.scoring_mode or "alpha_static_pit")
        specs = _get_registered_strategy_specs()
        spec_ov_map = {name: ov for name, _, ov in specs}
        strategy_order: list[str] = [primary_sk]
        if seed_all_strategies:
            for name, _, _ in specs:
                if name not in strategy_order:
                    strategy_order.append(name)

        with self.db.transaction() as conn:
            existing_row = conn.execute(
                "SELECT * FROM config_releases ORDER BY release_id ASC LIMIT 1"
            ).fetchone()
            if existing_row is not None:
                rid = int(existing_row["release_id"])
                sk = str(existing_row["strategy_key"] or primary_sk)
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (str(rid),),
                )
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_strategy_key', ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (sk,),
                )
                return self._row_to_release(existing_row)

            primary_rid: int | None = None
            for sk in strategy_order:
                strat_json, univ_json = _apply_model_overrides_to_payload(
                    base_strategy_json,
                    base_universe_spec_json,
                    sk,
                    spec_ov_map.get(sk, {}),
                )
                res_u_for_sk = resolved_universe_json
                if sk == "etf_rotation":
                    from astock_quant.strategy.models.etf_rotation import build_etf_rotation_watchlist_items
                    from etf_quant.config import EtfStrategyConfig

                    snap = _build_frozen_etf_snapshot(strat_json, refresh_from_yaml=True)
                    strat_json["etf_config_snapshot"] = snap
                    strat_json["etf_engine_version"] = str(
                        snap.get("meta", {}).get("engine_version") or strat_json.get("etf_engine_version") or "v1.6"
                    )
                    res_u_for_sk = [
                        it.model_dump()
                        for it in build_etf_rotation_watchlist_items(EtfStrategyConfig.model_validate(snap))
                    ]
                c_hash = compute_release_content_hash(
                    strat_json,
                    profiles_json,
                    univ_json,
                    res_u_for_sk,
                )
                strat_s = json.dumps(strat_json, ensure_ascii=False)
                prof_s = json.dumps(profiles_json, ensure_ascii=False)
                univ_s = json.dumps(univ_json, ensure_ascii=False)
                res_u_s = json.dumps(res_u_for_sk, ensure_ascii=False)
                note = (
                    "初始化引导导入（default.yaml + user.yaml + watchlist）"
                    if sk == primary_sk
                    else f"多策略独立初始化 ({sk})"
                )
                cur = conn.execute(
                    """
                    INSERT INTO config_releases (
                        strategy_key, version_tag, parent_release_id, content_hash,
                        strategy_json, profiles_json, universe_spec_json,
                        resolved_universe_json, note, created_at
                    ) VALUES (?, 'v1', NULL, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sk, c_hash, strat_s, prof_s, univ_s, res_u_s, note, now),
                )
                rid = int(cur.lastrowid)
                if sk == primary_sk:
                    primary_rid = rid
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
                    (sk, rid, f"Initial bootstrap v1 ({sk})", now),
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

            assert primary_rid is not None
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_strategy_key', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (primary_sk,),
            )
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(primary_rid),),
            )

        res = self.get_release(primary_rid)
        assert res is not None
        return res
