"""Draft lifecycle, validation, diffing, publish/rollback, and bootstrap mixin for ReleaseRepository."""

from __future__ import annotations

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
from astock_quant.core.time_utils import now_cn_iso
from astock_quant.models import (
    ConfigDraft,
    ConfigRelease,
    DraftDiffItem,
    InstrumentMeta,
    WatchlistItem,
)
from astock_quant.storage.release_helpers import (
    _VERSION_NUM_RE,
    ReleaseValidationError,
    RevisionConflictError,
    _apply_model_overrides_to_payload,
    _build_frozen_etf_snapshot,
    _flatten_dict,
    _get_registered_strategy_specs,
    compute_release_content_hash,
)


class ReleaseDraftPublishMixin:
    """Draft editing, diff/validation, release publishing, rollback, and initial bootstrap."""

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
