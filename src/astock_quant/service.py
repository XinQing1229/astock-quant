"""应用层统一入口 QuantService：负责初始化、发布/草稿上下文绑定，并组合各业务领域子服务。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from astock_quant.config import AppConfig, load_config, save_user_config
from astock_quant.data.market_data import MarketDataService
from astock_quant.data.symbol import (
    build_instrument_meta,
    default_limit_pct,
    detect_asset_type,
    normalize_code,
)
from astock_quant.models import WatchlistItem
from astock_quant.portfolio.ledger import LedgerManager
from astock_quant.services import (
    DecisionServiceMixin,
    DiagnosticsAndDtoServiceMixin,
    LedgerServiceMixin,
    MarketDataServiceMixin,
    OpsServiceMixin,
    ResearchServiceMixin,
    ReviewAndOrderServiceMixin,
)
from astock_quant.storage.db import QuantDB
from astock_quant.strategy.bootstrap import bootstrap_strategies


class QuantService(
    MarketDataServiceMixin,
    DecisionServiceMixin,
    ReviewAndOrderServiceMixin,
    LedgerServiceMixin,
    ResearchServiceMixin,
    DiagnosticsAndDtoServiceMixin,
    OpsServiceMixin,
):
    """High-level application facade shared by CLI and Web API."""

    def __init__(
        self,
        config: AppConfig | None = None,
        db_path: Path | str | None = None,
        market_data: MarketDataService | None = None,
        *,
        db: QuantDB | None = None,
        tracked_items: list[WatchlistItem] | None = None,
        release_id: int | None = None,
        release_version_tag: str = "",
        release_content_hash: str = "",
        strategy_key: str = "",
        is_draft: bool = False,
    ) -> None:
        bootstrap_strategies()
        self.config = config or load_config()
        if db is not None:
            self.db = db
        else:
            resolved_db = Path(db_path) if db_path else self.config.resolve_db_path()
            self.db = QuantDB(
                resolved_db,
                busy_timeout_ms=self.config.database.busy_timeout_ms,
                synchronous=self.config.database.synchronous,
            )
        self._tracked_items: list[WatchlistItem] | None = (
            list(tracked_items) if tracked_items is not None else None
        )
        self.release_id: int | None = release_id
        self.release_version_tag: str = str(release_version_tag or "")
        self.release_content_hash: str = str(release_content_hash or "")
        self.strategy_key: str = str(strategy_key or self.config.strategy.scoring_mode or "")
        self.is_draft: bool = bool(is_draft)
        self.market_data = market_data or MarketDataService(self.db, self.config)
        # LedgerManager.__init__ is side-effect-free; default accounts are ensured via
        # init_workspace() or lazily on demand in LedgerManager._require_account().
        self.ledger = LedgerManager(self.db, self.config)

    @classmethod
    def for_release(
        cls,
        db: QuantDB,
        infra_config: AppConfig,
        release_id: int | None = None,
        *,
        strategy_key: str | None = None,
        market_data: MarketDataService | None = None,
    ) -> QuantService:
        """Build a stateless release-bound QuantService (Fail-Closed when no active release exists)."""
        from astock_quant.storage.releases import (
            MissingActiveReleaseError,
            ReleaseRepository,
        )

        repo = ReleaseRepository(db)
        if release_id is None:
            release = repo.get_active_release(strategy_key=strategy_key)
        else:
            release = repo.get_release(int(release_id))
            if release is None:
                raise MissingActiveReleaseError(f"Release #{release_id} 不存在。")
        eff_config = repo.build_app_config_from_release(infra_config, release)
        tracked = [WatchlistItem.model_validate(item) for item in release.resolved_universe_json]
        return cls(
            config=eff_config,
            db=db,
            market_data=market_data,
            tracked_items=tracked,
            release_id=release.release_id,
            release_version_tag=release.version_tag,
            release_content_hash=release.content_hash,
            strategy_key=release.strategy_key,
            is_draft=False,
        )

    @staticmethod
    def resolve_account_release(db: QuantDB, account: str):
        """Resolve the effective ConfigRelease bound to an account (falling back to global active release)."""
        from astock_quant.storage.releases import (
            MissingActiveReleaseError,
            ReleaseRepository,
        )

        repo = ReleaseRepository(db)
        acct_row = db.get_account(account)
        if acct_row is not None:
            bound_rid = acct_row.get("release_id")
            if bound_rid is not None:
                rel = repo.get_release(int(bound_rid))
                if rel is not None:
                    return rel
                raise MissingActiveReleaseError(
                    f"账户 {account!r} 绑定的发布版本 #{bound_rid} 不存在。"
                )
            bound_sk = acct_row.get("strategy_key")
            if bound_sk:
                return repo.get_active_release(strategy_key=str(bound_sk))
        return repo.get_active_release()

    @classmethod
    def for_account(
        cls,
        db: QuantDB,
        infra_config: AppConfig,
        account: str,
        *,
        market_data: MarketDataService | None = None,
    ) -> QuantService:
        """Build a stateless QuantService bound to the account's configured strategy/release (or global active)."""
        from astock_quant.storage.releases import ReleaseRepository

        release = cls.resolve_account_release(db, account)
        repo = ReleaseRepository(db)
        eff_config = repo.build_app_config_from_release(infra_config, release)
        acct_row = db.get_account(account)
        if acct_row is not None and acct_row.get("profile_name"):
            bound_prof = str(acct_row["profile_name"]).strip()
            if bound_prof in eff_config.profiles:
                eff_config = eff_config.model_copy(
                    update={
                        "strategy": eff_config.strategy.model_copy(
                            update={"active_profile": bound_prof}
                        )
                    }
                )
        tracked = [WatchlistItem.model_validate(item) for item in release.resolved_universe_json]
        return cls(
            config=eff_config,
            db=db,
            market_data=market_data,
            tracked_items=tracked,
            release_id=release.release_id,
            release_version_tag=release.version_tag,
            release_content_hash=release.content_hash,
            strategy_key=release.strategy_key,
            is_draft=False,
        )

    @classmethod
    def for_draft(
        cls,
        db: QuantDB,
        infra_config: AppConfig,
        draft_id: str = "default",
        *,
        strategy_key: str | None = None,
        market_data: MarketDataService | None = None,
    ) -> QuantService:
        """Build a stateless draft-bound QuantService for studio research/backtest/preview."""
        from astock_quant.storage.releases import (
            ReleaseRepository,
            compute_release_content_hash,
        )

        repo = ReleaseRepository(db)
        draft = repo.get_draft(draft_id, strategy_key=strategy_key)
        eff_config = repo.build_app_config_from_draft(infra_config, draft)
        tracked = [WatchlistItem.model_validate(item) for item in draft.resolved_universe_json]
        draft_hash = compute_release_content_hash(
            draft.strategy_json,
            draft.profiles_json,
            draft.universe_spec_json,
            draft.resolved_universe_json,
        )
        return cls(
            config=eff_config,
            db=db,
            market_data=market_data,
            tracked_items=tracked,
            release_id=None,
            release_version_tag=f"draft:{draft.draft_id}@r{draft.revision}",
            release_content_hash=draft_hash,
            strategy_key=draft.strategy_key,
            is_draft=True,
        )

    def reload_config(self) -> AppConfig:
        self.config = load_config()
        self.market_data.reload_config(self.config)
        self.ledger.config = self.config
        return self.config

    def update_user_settings(self, overrides: dict[str, Any]) -> AppConfig:
        save_user_config(overrides)
        return self.reload_config()

    def init_workspace(self, seed_watchlist: bool = True) -> dict[str, Any]:
        self.ledger.init_default_accounts()
        seeded = 0
        existing = self.db.list_watchlist(enabled_only=False)
        if seed_watchlist and not existing:
            for item in self.config.default_watchlist:
                norm = normalize_code(item.code)
                atype = detect_asset_type(norm)
                wl = WatchlistItem(
                    code=norm,
                    name=item.name or norm,
                    asset_type=atype,
                    limit_pct=default_limit_pct(norm, atype, item.name),
                    use_market_regime=item.use_market_regime,
                    enabled=True,
                )
                self.db.upsert_watchlist(wl)
                self.db.upsert_instrument(
                    build_instrument_meta(
                        code=norm,
                        name=wl.name,
                        asset_type=atype,
                        limit_pct=wl.limit_pct,
                        benchmark_code=wl.benchmark_code,
                    ),
                    overwrite_manual_fields=False,
                )
                seeded += 1
        from astock_quant.storage.migrations import bootstrap_initial_release

        initial_release = bootstrap_initial_release(self.db)
        return {
            "db_path": str(self.db.db_path),
            "accounts": [a["account"] for a in self.db.list_accounts()],
            "watchlist_count": len(self.db.list_watchlist(enabled_only=False)),
            "seeded": seeded,
            "release_version_tag": initial_release.version_tag,
        }
