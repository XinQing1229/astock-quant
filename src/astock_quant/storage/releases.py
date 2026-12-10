from __future__ import annotations

import hashlib
import json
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
from astock_quant.models import (
    AssetType,
    ConfigDraft,
    ConfigRelease,
    DraftDiffItem,
    InstrumentMeta,
    ReleaseAuditEntry,
    ReleaseMeta,
    WatchlistItem,
)
from astock_quant.core.time_utils import now_cn_iso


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


class ReleaseRepository:
    """SQLite persistence & governance repository for config_releases, config_drafts, and audit log."""

    def __init__(self, db) -> None:
        self.db = db

    @staticmethod
    def _row_to_release(row) -> ConfigRelease:
        return ConfigRelease(
            release_id=int(row["release_id"]),
            version_tag=str(row["version_tag"]),
            parent_release_id=(
                int(row["parent_release_id"]) if row["parent_release_id"] is not None else None
            ),
            content_hash=str(row["content_hash"]),
            strategy_json=json.loads(row["strategy_json"]),
            profiles_json=json.loads(row["profiles_json"]),
            universe_spec_json=json.loads(row["universe_spec_json"]),
            resolved_universe_json=json.loads(row["resolved_universe_json"]),
            note=str(row["note"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_draft(row) -> ConfigDraft:
        return ConfigDraft(
            draft_id=str(row["draft_id"]),
            base_release_id=int(row["base_release_id"]),
            revision=int(row["revision"]),
            strategy_json=json.loads(row["strategy_json"]),
            profiles_json=json.loads(row["profiles_json"]),
            universe_spec_json=json.loads(row["universe_spec_json"]),
            resolved_universe_json=json.loads(row["resolved_universe_json"]),
            updated_at=str(row["updated_at"]),
        )

    def get_active_release_id(self) -> int | None:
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

    def get_active_release(self) -> ConfigRelease:
        active_id = self.get_active_release_id()
        if active_id is None:
            raise MissingActiveReleaseError(
                "未配置 active_release_id；请先运行 Schema v8 初始化引导（bootstrap_initial_release）。"
            )
        release = self.get_release(active_id)
        if release is None:
            raise MissingActiveReleaseError(
                f"active_release_id={active_id} 对应的发布快照不存在。"
            )
        return release

    def list_releases(self, limit: int = 50) -> list[ReleaseMeta]:
        active_id = self.get_active_release_id()
        with self.db._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT release_id, version_tag, parent_release_id, content_hash,
                       resolved_universe_json, note, created_at
                FROM config_releases
                ORDER BY release_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        out: list[ReleaseMeta] = []
        for r in rows:
            rid = int(r["release_id"])
            universe = json.loads(r["resolved_universe_json"])
            out.append(
                ReleaseMeta(
                    release_id=rid,
                    version_tag=str(r["version_tag"]),
                    parent_release_id=(
                        int(r["parent_release_id"])
                        if r["parent_release_id"] is not None
                        else None
                    ),
                    content_hash=str(r["content_hash"]),
                    note=str(r["note"]),
                    created_at=str(r["created_at"]),
                    is_active=(rid == active_id),
                    universe_count=len(universe),
                )
            )
        return out

    def list_audit_log(self, limit: int = 100) -> list[ReleaseAuditEntry]:
        with self.db._read_conn() as conn:
            rows = conn.execute(
                """
                SELECT audit_id, action, from_release_id, to_release_id, note, created_at
                FROM release_audit_log
                ORDER BY audit_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [
            ReleaseAuditEntry(
                audit_id=int(r["audit_id"]),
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

    def get_draft(self, draft_id: str = "default") -> ConfigDraft:
        with self.db._read_conn() as conn:
            row = conn.execute(
                "SELECT * FROM config_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
        if row:
            return self._row_to_draft(row)
        # Auto-seed draft from active release if absent
        active = self.get_active_release()
        now = now_cn_iso()
        draft = ConfigDraft(
            draft_id=draft_id,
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
                    draft_id, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft.draft_id,
                    draft.base_release_id,
                    draft.revision,
                    json.dumps(draft.strategy_json, ensure_ascii=False),
                    json.dumps(draft.profiles_json, ensure_ascii=False),
                    json.dumps(draft.universe_spec_json, ensure_ascii=False),
                    json.dumps(draft.resolved_universe_json, ensure_ascii=False),
                    draft.updated_at,
                ),
            )
        return self.get_draft(draft_id=draft_id)

    def save_draft(self, draft: ConfigDraft, expected_revision: int) -> ConfigDraft:
        now = now_cn_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM config_drafts WHERE draft_id = ?",
                (draft.draft_id,),
            ).fetchone()
            if row is None:
                raise RevisionConflictError(f"草稿不存在: {draft.draft_id}")
            current_rev = int(row["revision"])
            if current_rev != int(expected_revision):
                raise RevisionConflictError(
                    f"草稿版本冲突: expected_revision={expected_revision}, actual={current_rev}"
                )
            new_rev = current_rev + 1
            conn.execute(
                """
                UPDATE config_drafts
                SET base_release_id = ?,
                    revision = ?,
                    strategy_json = ?,
                    profiles_json = ?,
                    universe_spec_json = ?,
                    resolved_universe_json = ?,
                    updated_at = ?
                WHERE draft_id = ? AND revision = ?
                """,
                (
                    int(draft.base_release_id),
                    new_rev,
                    json.dumps(draft.strategy_json, ensure_ascii=False),
                    json.dumps(draft.profiles_json, ensure_ascii=False),
                    json.dumps(draft.universe_spec_json, ensure_ascii=False),
                    json.dumps(draft.resolved_universe_json, ensure_ascii=False),
                    now,
                    draft.draft_id,
                    current_rev,
                ),
            )
        return draft.model_copy(update={"revision": new_rev, "updated_at": now})

    def reset_draft(self, draft_id: str = "default") -> ConfigDraft:
        active = self.get_active_release()
        now = now_cn_iso()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT revision FROM config_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            new_rev = int(row["revision"]) + 1 if row else 1
            conn.execute(
                """
                INSERT INTO config_drafts (
                    draft_id, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    base_release_id = excluded.base_release_id,
                    revision = excluded.revision,
                    strategy_json = excluded.strategy_json,
                    profiles_json = excluded.profiles_json,
                    universe_spec_json = excluded.universe_spec_json,
                    resolved_universe_json = excluded.resolved_universe_json,
                    updated_at = excluded.updated_at
                """,
                (
                    draft_id,
                    active.release_id,
                    new_rev,
                    json.dumps(active.strategy_json, ensure_ascii=False),
                    json.dumps(active.profiles_json, ensure_ascii=False),
                    json.dumps(active.universe_spec_json, ensure_ascii=False),
                    json.dumps(active.resolved_universe_json, ensure_ascii=False),
                    now,
                ),
            )
        return self.get_draft(draft_id=draft_id)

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

    def publish_draft(
        self,
        note: str,
        expected_revision: int,
        expected_active_release_id: int | None = None,
        draft_id: str = "default",
    ) -> ConfigRelease:
        now = now_cn_iso()
        with self.db.transaction() as conn:
            d_row = conn.execute(
                "SELECT * FROM config_drafts WHERE draft_id = ?",
                (draft_id,),
            ).fetchone()
            if d_row is None:
                raise RevisionConflictError(f"草稿不存在: {draft_id}")
            draft = self._row_to_draft(d_row)
            if draft.revision != int(expected_revision):
                raise RevisionConflictError(
                    f"发布失败：草稿版本冲突 expected_revision={expected_revision}, actual={draft.revision}"
                )

            meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'active_release_id'"
            ).fetchone()
            current_active_id = int(meta_row["value"]) if meta_row and meta_row["value"] else None
            if (
                expected_active_release_id is not None
                and current_active_id != int(expected_active_release_id)
            ):
                raise RevisionConflictError(
                    f"发布失败：当前生效版本已变更 expected_active_release_id={expected_active_release_id}, actual={current_active_id}"
                )

            errors = self.validate_release_payload(
                draft.strategy_json,
                draft.profiles_json,
                draft.universe_spec_json,
                draft.resolved_universe_json,
            )
            if errors:
                raise ReleaseValidationError(errors)

            max_row = conn.execute(
                "SELECT COALESCE(MAX(release_id), 0) AS max_id FROM config_releases"
            ).fetchone()
            next_num = int(max_row["max_id"]) + 1 if max_row else 1
            version_tag = f"v{next_num}"
            content_hash = compute_release_content_hash(
                draft.strategy_json,
                draft.profiles_json,
                draft.universe_spec_json,
                draft.resolved_universe_json,
            )

            cur = conn.execute(
                """
                INSERT INTO config_releases (
                    version_tag, parent_release_id, content_hash,
                    strategy_json, profiles_json, universe_spec_json,
                    resolved_universe_json, note, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version_tag,
                    current_active_id,
                    content_hash,
                    json.dumps(draft.strategy_json, ensure_ascii=False),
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
                INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(new_release_id),),
            )
            conn.execute(
                """
                INSERT INTO release_audit_log (action, from_release_id, to_release_id, note, created_at)
                VALUES ('publish', ?, ?, ?, ?)
                """,
                (current_active_id, new_release_id, str(note or ""), now),
            )
            conn.execute(
                """
                UPDATE config_drafts
                SET base_release_id = ?, revision = revision + 1, updated_at = ?
                WHERE draft_id = ?
                """,
                (new_release_id, now, draft_id),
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
        """Pure O(1) atomic pointer switch back to an existing immutable release row."""
        now = now_cn_iso()
        with self.db.transaction() as conn:
            target_row = conn.execute(
                "SELECT * FROM config_releases WHERE release_id = ?",
                (int(target_release_id),),
            ).fetchone()
            if target_row is None:
                raise KeyError(f"目标回滚版本不存在: release_id={target_release_id}")

            meta_row = conn.execute(
                "SELECT value FROM app_meta WHERE key = 'active_release_id'"
            ).fetchone()
            current_active_id = int(meta_row["value"]) if meta_row and meta_row["value"] else None
            if (
                expected_active_release_id is not None
                and current_active_id != int(expected_active_release_id)
            ):
                raise RevisionConflictError(
                    f"回滚失败：当前生效版本已变更 expected_active_release_id={expected_active_release_id}, actual={current_active_id}"
                )

            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(int(target_release_id)),),
            )
            conn.execute(
                """
                INSERT INTO release_audit_log (action, from_release_id, to_release_id, note, created_at)
                VALUES ('rollback', ?, ?, ?, ?)
                """,
                (current_active_id, int(target_release_id), str(note or ""), now),
            )

        return self._row_to_release(target_row)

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
    ) -> ConfigRelease:
        """Idempotently import default.yaml + user.yaml (read-only) + watchlist into release v1."""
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

        # Sync instrument metadata into data-plane `instruments` table (watchlist becomes deprecated/read-only)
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

        strategy_json = cfg.strategy.model_dump(mode="json")
        profiles_json = {k: v.model_dump(mode="json") for k, v in cfg.profiles.items()}
        universe_spec_json = cfg.universe.model_dump(mode="json")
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
        content_hash = compute_release_content_hash(
            strategy_json,
            profiles_json,
            universe_spec_json,
            resolved_universe_json,
        )
        now = now_cn_iso()

        with self.db.transaction() as conn:
            # Double-check inside transaction for concurrency safety
            existing_row = conn.execute(
                "SELECT * FROM config_releases ORDER BY release_id ASC LIMIT 1"
            ).fetchone()
            if existing_row is not None:
                rid = int(existing_row["release_id"])
                conn.execute(
                    """
                    INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                    ON CONFLICT(key) DO NOTHING
                    """,
                    (str(rid),),
                )
                return self._row_to_release(existing_row)

            cur = conn.execute(
                """
                INSERT INTO config_releases (
                    version_tag, parent_release_id, content_hash,
                    strategy_json, profiles_json, universe_spec_json,
                    resolved_universe_json, note, created_at
                ) VALUES ('v1', NULL, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    content_hash,
                    json.dumps(strategy_json, ensure_ascii=False),
                    json.dumps(profiles_json, ensure_ascii=False),
                    json.dumps(universe_spec_json, ensure_ascii=False),
                    json.dumps(resolved_universe_json, ensure_ascii=False),
                    "Schema v8 无损引导导入（default.yaml + user.yaml + watchlist）",
                    now,
                ),
            )
            rid = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (str(rid),),
            )
            conn.execute(
                """
                INSERT INTO release_audit_log (action, from_release_id, to_release_id, note, created_at)
                VALUES ('publish', NULL, ?, 'Initial bootstrap v1', ?)
                """,
                (rid, now),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO config_drafts (
                    draft_id, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES ('default', ?, 1, ?, ?, ?, ?, ?)
                """,
                (
                    rid,
                    json.dumps(strategy_json, ensure_ascii=False),
                    json.dumps(profiles_json, ensure_ascii=False),
                    json.dumps(universe_spec_json, ensure_ascii=False),
                    json.dumps(resolved_universe_json, ensure_ascii=False),
                    now,
                ),
            )

        res = self.get_release(rid)
        assert res is not None
        return res
