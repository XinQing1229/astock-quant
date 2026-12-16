from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

from astock_quant.core.time_utils import now_cn, now_cn_iso

LATEST_SCHEMA_VERSION = 15

logger = logging.getLogger(__name__)


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _exec_statements(conn: sqlite3.Connection, statements: list[str]) -> None:
    """Execute DDL/DML statements individually without implicit executescript() commits."""
    for stmt in statements:
        cleaned = stmt.strip()
        if cleaned:
            conn.execute(cleaned)


def _backup_before_migration(
    conn: sqlite3.Connection,
    db_path: Path | str | None,
    current_version: int,
) -> Path | None:
    """Create a consistent SQLite backup before migrating an existing non-empty database."""
    if db_path is None or current_version <= 0:
        return None
    src_path = Path(db_path)
    if not src_path.exists() or src_path.stat().st_size <= 0:
        return None
    backup_dir = src_path.parent / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = now_cn().strftime("%Y%m%d_%H%M%S_%f")
    dest = backup_dir / f"{src_path.stem}_pre_v{LATEST_SCHEMA_VERSION}_from_v{current_version}_{stamp}.db"
    dst_conn = sqlite3.connect(dest)
    try:
        conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
    logger.info("Created pre-migration backup: %s", dest)
    return dest


def _run_migration_atomically(
    conn: sqlite3.Connection,
    target_version: int,
    migrate_fn,
) -> None:
    """Run a single schema migration step atomically (BEGIN IMMEDIATE or SAVEPOINT)."""
    if conn.in_transaction:
        sp = f"sp_migrate_v{target_version}"
        conn.execute(f"SAVEPOINT {sp};")
        try:
            migrate_fn(conn)
            conn.execute(f"PRAGMA user_version = {int(target_version)};")
        except Exception:
            conn.execute(f"ROLLBACK TO SAVEPOINT {sp};")
            conn.execute(f"RELEASE SAVEPOINT {sp};")
            raise
        else:
            conn.execute(f"RELEASE SAVEPOINT {sp};")
        return

    prev_iso = conn.isolation_level
    try:
        if prev_iso is not None:
            conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE;")
        try:
            migrate_fn(conn)
            conn.execute(f"PRAGMA user_version = {int(target_version)};")
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
    finally:
        if prev_iso is not None:
            conn.isolation_level = prev_iso


def _migrate_to_v1(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS watchlist (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                limit_pct REAL NOT NULL DEFAULT 0.10,
                use_market_regime INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                notes TEXT NOT NULL DEFAULT '',
                benchmark_code TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS daily_bars (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                raw_open REAL NOT NULL,
                raw_high REAL NOT NULL,
                raw_low REAL NOT NULL,
                raw_close REAL NOT NULL,
                adj_open REAL NOT NULL,
                adj_high REAL NOT NULL,
                adj_low REAL NOT NULL,
                adj_close REAL NOT NULL,
                adj_factor REAL NOT NULL DEFAULT 1.0,
                volume REAL NOT NULL DEFAULT 0.0,
                amount REAL NOT NULL DEFAULT 0.0,
                turnover_rate REAL,
                is_suspended INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (code, trade_date)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS accounts (
                account TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                initial_capital REAL NOT NULL,
                cash REAL NOT NULL,
                fees_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS positions (
                account TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                total_shares INTEGER NOT NULL,
                available_shares INTEGER NOT NULL,
                avg_cost REAL NOT NULL,
                entry_date TEXT NOT NULL,
                entry_atr REAL NOT NULL DEFAULT 0.0,
                peak_price REAL NOT NULL DEFAULT 0.0,
                last_trade_date TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (account, code),
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                code TEXT NOT NULL,
                name TEXT NOT NULL,
                asset_type TEXT NOT NULL,
                side TEXT NOT NULL,
                shares INTEGER NOT NULL,
                price REAL NOT NULL,
                gross_amount REAL NOT NULL,
                commission REAL NOT NULL,
                stamp_duty REAL NOT NULL,
                transfer_fee REAL NOT NULL,
                total_fee REAL NOT NULL,
                net_cash_flow REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_trades_account_date
            ON trades (account, trade_date DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS nav_history (
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                cash REAL NOT NULL,
                market_value REAL NOT NULL,
                total_equity REAL NOT NULL,
                daily_return REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (account, trade_date),
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS daily_signals (
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                mode TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account, trade_date, mode)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS app_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS corporate_actions (
                code TEXT NOT NULL,
                ex_date TEXT NOT NULL,
                cash_dividend_per_share REAL NOT NULL DEFAULT 0.0,
                bonus_shares_ratio REAL NOT NULL DEFAULT 0.0,
                source TEXT NOT NULL DEFAULT 'inferred',
                note TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, ex_date)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS applied_corporate_actions (
                account TEXT NOT NULL,
                code TEXT NOT NULL,
                ex_date TEXT NOT NULL,
                applied_at TEXT NOT NULL,
                PRIMARY KEY (account, code, ex_date),
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
        ],
    )

    wl_cols = _table_columns(conn, "watchlist")
    if "benchmark_code" not in wl_cols:
        conn.execute(
            "ALTER TABLE watchlist ADD COLUMN benchmark_code TEXT NOT NULL DEFAULT ''"
        )


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    conn.execute("DROP INDEX IF EXISTS idx_daily_bars_code_date")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars (trade_date)"
    )

    bar_cols = _table_columns(conn, "daily_bars")
    if "source" not in bar_cols:
        conn.execute(
            "ALTER TABLE daily_bars ADD COLUMN source TEXT NOT NULL DEFAULT ''"
        )
    if "updated_at" not in bar_cols:
        conn.execute(
            "ALTER TABLE daily_bars ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
        )

    if _table_exists(conn, "daily_signals"):
        sig_cols = _table_columns(conn, "daily_signals")
        if "profile_name" not in sig_cols:
            conn.execute(
                """
                CREATE TABLE daily_signals_v2 (
                    account TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    profile_name TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (account, trade_date, mode, profile_name)
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_signals_v2 (
                    account, trade_date, mode, profile_name, payload_json, created_at
                )
                SELECT
                    account,
                    trade_date,
                    mode,
                    COALESCE(json_extract(payload_json, '$.profile_name'), ''),
                    payload_json,
                    created_at
                FROM daily_signals
                """
            )
            conn.execute("DROP TABLE daily_signals")
            conn.execute("ALTER TABLE daily_signals_v2 RENAME TO daily_signals")
    else:
        conn.execute(
            """
            CREATE TABLE daily_signals (
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                mode TEXT NOT NULL,
                profile_name TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account, trade_date, mode, profile_name)
            )
            """
        )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_daily_signals_lookup
        ON daily_signals (account, mode, profile_name, trade_date DESC, created_at DESC)
        """
    )

    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS trading_calendar (
                trade_date TEXT PRIMARY KEY,
                exchange TEXT NOT NULL DEFAULT 'SSE',
                is_open INTEGER NOT NULL DEFAULT 1
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS instruments (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                asset_type TEXT NOT NULL,
                exchange TEXT NOT NULL DEFAULT '',
                board TEXT NOT NULL DEFAULT 'MAIN',
                limit_pct REAL NOT NULL DEFAULT 0.10,
                price_tick REAL NOT NULL DEFAULT 0.01,
                is_st INTEGER NOT NULL DEFAULT 0,
                list_date TEXT NOT NULL DEFAULT '',
                delist_date TEXT NOT NULL DEFAULT '',
                industry TEXT NOT NULL DEFAULT '',
                benchmark_code TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sync_state (
                code TEXT PRIMARY KEY,
                asset_type TEXT NOT NULL,
                last_source TEXT NOT NULL DEFAULT '',
                earliest_trade_date TEXT NOT NULL DEFAULT '',
                last_trade_date TEXT NOT NULL DEFAULT '',
                bar_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'ok',
                last_error TEXT NOT NULL DEFAULT '',
                last_synced_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS intraday_snapshots (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                quote_time TEXT NOT NULL,
                price REAL NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                prev_close REAL NOT NULL,
                volume REAL NOT NULL DEFAULT 0.0,
                amount REAL NOT NULL DEFAULT 0.0,
                volume_scale REAL NOT NULL DEFAULT 1.0,
                iopv REAL,
                premium_rate REAL,
                source TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (code, trade_date, quote_time)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_intraday_snapshots_date
            ON intraday_snapshots (trade_date DESC, code)
            """,
            "INSERT OR IGNORE INTO app_meta (key, value) VALUES ('bars_revision', '1')",
        ],
    )


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    acct_cols = _table_columns(conn, "accounts")
    if "total_shares" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN total_shares REAL NOT NULL DEFAULT 0.0"
        )

    pos_cols = _table_columns(conn, "positions")
    if "trailing_activated" not in pos_cols:
        conn.execute(
            "ALTER TABLE positions ADD COLUMN trailing_activated INTEGER NOT NULL DEFAULT 0"
        )

    nav_cols = _table_columns(conn, "nav_history")
    if "shares" not in nav_cols:
        conn.execute(
            "ALTER TABLE nav_history ADD COLUMN shares REAL NOT NULL DEFAULT 0.0"
        )
    if "unit_nav" not in nav_cols:
        conn.execute(
            "ALTER TABLE nav_history ADD COLUMN unit_nav REAL NOT NULL DEFAULT 1.0"
        )

    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS cash_flows (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                flow_date TEXT NOT NULL,
                amount REAL NOT NULL,
                shares_delta REAL NOT NULL DEFAULT 0.0,
                unit_nav REAL NOT NULL DEFAULT 1.0,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_cash_flows_account_date
            ON cash_flows (account, flow_date DESC, id DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS stop_loss_cooldowns (
                account TEXT NOT NULL,
                code TEXT NOT NULL,
                trigger_date TEXT NOT NULL,
                cooldown_until TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                PRIMARY KEY (account, code),
                FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
            )
            """,
        ],
    )

    conn.execute(
        """
        UPDATE accounts
        SET total_shares = initial_capital
        WHERE total_shares <= 0.0
          AND initial_capital > 0.0
          AND NOT EXISTS (SELECT 1 FROM cash_flows cf WHERE cf.account = accounts.account)
        """
    )

    conn.execute(
        """
        UPDATE nav_history
        SET
            shares = COALESCE((SELECT a.initial_capital FROM accounts a WHERE a.account = nav_history.account), 0.0),
            unit_nav = CASE
                WHEN COALESCE((SELECT a.initial_capital FROM accounts a WHERE a.account = nav_history.account), 0.0) > 0.0
                THEN total_equity / (SELECT a.initial_capital FROM accounts a WHERE a.account = nav_history.account)
                ELSE 1.0
            END
        WHERE shares <= 0.0
          AND NOT EXISTS (SELECT 1 FROM cash_flows cf WHERE cf.account = nav_history.account)
        """
    )


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS research_experiments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_at TEXT NOT NULL,
                tag TEXT NOT NULL DEFAULT '',
                scoring_mode TEXT NOT NULL,
                profile_name TEXT NOT NULL,
                fill_mode TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                split_type TEXT NOT NULL DEFAULT 'full',
                params_json TEXT NOT NULL,
                metrics_json TEXT NOT NULL,
                dsr REAL,
                trial_count INTEGER NOT NULL DEFAULT 1,
                notes TEXT NOT NULL DEFAULT ''
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_research_experiments_run_at
            ON research_experiments (run_at DESC, id DESC)
            """,
        ],
    )

    if _table_exists(conn, "daily_signals"):
        conn.execute(
            """
            DELETE FROM daily_signals
            WHERE payload_json LIKE '%v2_adaptive%'
               OR payload_json LIKE '%v1_legacy%'
            """
        )


def _migrate_to_v5(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "instruments"):
        inst_cols = _table_columns(conn, "instruments")
        if "float_mv" not in inst_cols:
            conn.execute(
                "ALTER TABLE instruments ADD COLUMN float_mv REAL NOT NULL DEFAULT 0.0"
            )
        if "fundamental_risk" not in inst_cols:
            conn.execute(
                "ALTER TABLE instruments ADD COLUMN fundamental_risk INTEGER NOT NULL DEFAULT 0"
            )
        if "fundamental_risk_reason" not in inst_cols:
            conn.execute(
                "ALTER TABLE instruments ADD COLUMN fundamental_risk_reason TEXT NOT NULL DEFAULT ''"
            )

    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS universe_snapshots (
                as_of_date TEXT NOT NULL,
                universe_name TEXT NOT NULL,
                code TEXT NOT NULL,
                float_mv REAL NOT NULL DEFAULT 0.0,
                is_st INTEGER NOT NULL DEFAULT 0,
                fundamental_risk INTEGER NOT NULL DEFAULT 0,
                industry TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (as_of_date, universe_name, code)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_universe_snapshots_lookup
            ON universe_snapshots (universe_name, as_of_date, code)
            """,
        ],
    )


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """D1-2 / D1-3 / D1-4: Add PIT limit_rules, data_quarantine, and data_versions tables."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS limit_rules (
                board TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                effective_to TEXT NOT NULL,
                is_st INTEGER NOT NULL DEFAULT 0,
                limit_pct REAL NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (board, effective_from, is_st)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS data_quarantine (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                quarantined_at TEXT NOT NULL,
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_data_quarantine_code_date
            ON data_quarantine (code, trade_date DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS data_versions (
                version_id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                bars_revision INTEGER NOT NULL DEFAULT 1,
                bars_count INTEGER NOT NULL DEFAULT 0,
                bars_max_date TEXT NOT NULL DEFAULT '',
                ca_count INTEGER NOT NULL DEFAULT 0,
                calendar_max_date TEXT NOT NULL DEFAULT '',
                universe_snapshot_date TEXT NOT NULL DEFAULT '',
                adj_method TEXT NOT NULL DEFAULT '',
                dataset_hash TEXT NOT NULL,
                manifest_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_data_versions_hash
            ON data_versions (dataset_hash)
            """,
        ],
    )

    seed_rules = [
        ("MAIN", "1990-01-01", "9999-12-31", 0, 0.10, "主板常规10%涨跌停"),
        ("MAIN", "1990-01-01", "9999-12-31", 1, 0.05, "主板ST 5%涨跌停"),
        ("CHINEXT", "1990-01-01", "2020-08-23", 0, 0.10, "创业板注册制前10%涨跌停"),
        ("CHINEXT", "1990-01-01", "2020-08-23", 1, 0.05, "创业板注册制前ST 5%涨跌停"),
        ("CHINEXT", "2020-08-24", "9999-12-31", 0, 0.20, "创业板注册制20%涨跌停"),
        ("CHINEXT", "2020-08-24", "9999-12-31", 1, 0.20, "创业板注册制ST 20%涨跌停"),
        ("STAR", "2019-07-22", "9999-12-31", 0, 0.20, "科创板20%涨跌停"),
        ("STAR", "2019-07-22", "9999-12-31", 1, 0.20, "科创板ST 20%涨跌停"),
        ("BSE", "2021-11-15", "9999-12-31", 0, 0.30, "北交所30%涨跌停"),
        ("BSE", "2021-11-15", "9999-12-31", 1, 0.30, "北交所ST 30%涨跌停"),
        ("ETF", "1990-01-01", "9999-12-31", 0, 0.10, "常规ETF 10%涨跌停"),
        ("INDEX", "1990-01-01", "9999-12-31", 0, 0.10, "指数默认参考"),
    ]
    conn.executemany(
        """
        INSERT OR IGNORE INTO limit_rules (board, effective_from, effective_to, is_st, limit_pct, note)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        seed_rules,
    )


def _migrate_to_v7(conn: sqlite3.Connection) -> None:
    """R1-1 / R1-5: Add security_status_history, universe_snapshots.float_mv_status, sync_state.ca_checked_date."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS security_status_history (
                code TEXT NOT NULL,
                status_type TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                effective_to TEXT NOT NULL DEFAULT '9999-12-31',
                detail TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'system',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, status_type, effective_from)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_security_status_history_lookup
            ON security_status_history (status_type, effective_from, effective_to, code)
            """,
        ],
    )
    if _table_exists(conn, "universe_snapshots"):
        snap_cols = _table_columns(conn, "universe_snapshots")
        if "float_mv_status" not in snap_cols:
            conn.execute(
                "ALTER TABLE universe_snapshots ADD COLUMN float_mv_status TEXT NOT NULL DEFAULT 'ok'"
            )
        conn.execute(
            "UPDATE universe_snapshots SET float_mv_status = 'data_missing' WHERE float_mv <= 0.0"
        )
    if _table_exists(conn, "sync_state"):
        sync_cols = _table_columns(conn, "sync_state")
        if "ca_checked_date" not in sync_cols:
            conn.execute(
                "ALTER TABLE sync_state ADD COLUMN ca_checked_date TEXT NOT NULL DEFAULT ''"
            )


def _migrate_to_v8(conn: sqlite3.Connection) -> None:
    """P0 Release Governance: config_releases, release_audit_log, config_drafts, order_confirmations, trades idempotency, versioned daily_signals."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS config_releases (
                release_id INTEGER PRIMARY KEY AUTOINCREMENT,
                version_tag TEXT NOT NULL UNIQUE,
                parent_release_id INTEGER,
                content_hash TEXT NOT NULL,
                strategy_json TEXT NOT NULL,
                profiles_json TEXT NOT NULL,
                universe_spec_json TEXT NOT NULL,
                resolved_universe_json TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS release_audit_log (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                action TEXT NOT NULL,
                from_release_id INTEGER,
                to_release_id INTEGER NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_release_audit_log_created
            ON release_audit_log (created_at DESC, audit_id DESC)
            """,
            """
            CREATE TABLE IF NOT EXISTS config_drafts (
                draft_id TEXT PRIMARY KEY,
                base_release_id INTEGER NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1,
                strategy_json TEXT NOT NULL,
                profiles_json TEXT NOT NULL,
                universe_spec_json TEXT NOT NULL,
                resolved_universe_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS order_confirmations (
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                release_id INTEGER NOT NULL,
                code TEXT NOT NULL,
                side TEXT NOT NULL,
                suggested_shares INTEGER NOT NULL,
                confirmed_shares INTEGER NOT NULL DEFAULT 0,
                remaining_shares INTEGER NOT NULL,
                status TEXT NOT NULL,
                trade_ids_json TEXT NOT NULL DEFAULT '[]',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (account, trade_date, release_id, code, side)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_order_confirmations_lookup
            ON order_confirmations (account, trade_date DESC, release_id)
            """,
        ],
    )

    if _table_exists(conn, "trades"):
        trade_cols = _table_columns(conn, "trades")
        if "idempotency_key" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN idempotency_key TEXT")
        if "release_id" not in trade_cols:
            conn.execute("ALTER TABLE trades ADD COLUMN release_id INTEGER")
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_account_idemp
            ON trades (account, idempotency_key) WHERE idempotency_key IS NOT NULL
            """
        )

    if _table_exists(conn, "daily_signals"):
        sig_cols = _table_columns(conn, "daily_signals")
        if "release_id" not in sig_cols:
            conn.execute(
                """
                CREATE TABLE daily_signals_v8 (
                    account TEXT NOT NULL,
                    trade_date TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    profile_name TEXT NOT NULL DEFAULT '',
                    release_id INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (account, trade_date, mode, profile_name, release_id)
                )
                """
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO daily_signals_v8 (
                    account, trade_date, mode, profile_name, release_id, payload_json, created_at
                )
                SELECT
                    account,
                    trade_date,
                    mode,
                    profile_name,
                    0,
                    payload_json,
                    created_at
                FROM daily_signals
                """
            )
            conn.execute("DROP TABLE daily_signals")
            conn.execute("ALTER TABLE daily_signals_v8 RENAME TO daily_signals")
    else:
        conn.execute(
            """
            CREATE TABLE daily_signals (
                account TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                mode TEXT NOT NULL,
                profile_name TEXT NOT NULL DEFAULT '',
                release_id INTEGER NOT NULL DEFAULT 0,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY (account, trade_date, mode, profile_name, release_id)
            )
            """
        )

    conn.execute("DROP INDEX IF EXISTS idx_daily_signals_lookup")
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_daily_signals_lookup
        ON daily_signals (account, mode, profile_name, trade_date DESC, release_id DESC, created_at DESC)
        """
    )


def _migrate_to_v9(conn: sqlite3.Connection) -> None:
    """D2-1 / D2-2: Add PIT financial statements (preserving restatements) and historical industry table."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS pit_financials (
                code TEXT NOT NULL,
                report_date TEXT NOT NULL,
                announce_date TEXT NOT NULL,
                eps REAL,
                bps REAL,
                roe REAL,
                ocfps REAL,
                revenue REAL,
                net_profit REAL,
                cfo REAL,
                total_assets REAL,
                total_equity REAL,
                gross_margin REAL,
                total_shares REAL,
                source TEXT NOT NULL DEFAULT 'akshare_em',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, report_date, announce_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_pit_financials_announce
            ON pit_financials (announce_date, code, report_date)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_pit_financials_code_announce
            ON pit_financials (code, announce_date, report_date)
            """,
            """
            CREATE TABLE IF NOT EXISTS industry_history (
                code TEXT NOT NULL,
                effective_from TEXT NOT NULL,
                industry TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'snapshot',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, effective_from)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_industry_history_lookup
            ON industry_history (effective_from, code)
            """,
        ],
    )


def _migrate_to_v10(conn: sqlite3.Connection) -> None:
    """P1 Event Risk: Add restricted_unlocks and earnings_forecasts tables for pretrade gate."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS restricted_unlocks (
                code TEXT NOT NULL,
                unlock_date TEXT NOT NULL,
                unlock_shares REAL NOT NULL DEFAULT 0.0,
                unlock_ratio_float REAL NOT NULL DEFAULT 0.0,
                unlock_ratio_total REAL NOT NULL DEFAULT 0.0,
                unlock_value REAL NOT NULL DEFAULT 0.0,
                share_type TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'akshare_em',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, unlock_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_restricted_unlocks_date
            ON restricted_unlocks (unlock_date, code)
            """,
            """
            CREATE TABLE IF NOT EXISTS earnings_forecasts (
                code TEXT NOT NULL,
                report_date TEXT NOT NULL,
                announce_date TEXT NOT NULL,
                forecast_type TEXT NOT NULL DEFAULT '',
                change_min_pct REAL,
                change_max_pct REAL,
                summary TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT 'akshare_em',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, report_date, announce_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_earnings_forecasts_lookup
            ON earnings_forecasts (code, announce_date DESC)
            """,
        ],
    )


def _migrate_to_v11(conn: sqlite3.Connection) -> None:
    """P2-1: Partition Main-Board ST limit_rules at 2026-07-06 (5% -> 10% per SSE/SZSE 2026-04-24 revision)."""
    if not _table_exists(conn, "limit_rules"):
        return
    conn.execute(
        """
        UPDATE limit_rules
        SET effective_to = '2026-07-05',
            note = '主板ST 5%涨跌停（2026-07-06前）'
        WHERE board = 'MAIN'
          AND is_st = 1
          AND effective_from = '1990-01-01'
          AND effective_to = '9999-12-31'
        """
    )
    conn.execute(
        """
        INSERT OR IGNORE INTO limit_rules (board, effective_from, effective_to, is_st, limit_pct, note)
        VALUES ('MAIN', '2026-07-06', '9999-12-31', 1, 0.10, '主板风险警示10%涨跌停（2026-07-06起施行，沪深2026-04-24修订）')
        """
    )


def _v12_content_hash(
    strategy_json: dict,
    profiles_json: dict,
    universe_spec_json: dict,
    resolved_universe_json: list,
) -> str:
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


def _migrate_to_v12(conn: sqlite3.Connection) -> None:
    """Multi-strategy full isolation: per-strategy config_releases, config_drafts, release_audit_log & active pointers."""
    # 1. Rebuild config_releases with strategy_key and UNIQUE(strategy_key, version_tag)
    if _table_exists(conn, "config_releases"):
        rel_cols = _table_columns(conn, "config_releases")
        if "strategy_key" not in rel_cols:
            conn.execute(
                """
                CREATE TABLE config_releases_v12 (
                    release_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    strategy_key TEXT NOT NULL DEFAULT 'alpha_static_pit',
                    version_tag TEXT NOT NULL,
                    parent_release_id INTEGER,
                    content_hash TEXT NOT NULL,
                    strategy_json TEXT NOT NULL,
                    profiles_json TEXT NOT NULL,
                    universe_spec_json TEXT NOT NULL,
                    resolved_universe_json TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE (strategy_key, version_tag)
                )
                """
            )
            conn.execute(
                """
                INSERT INTO config_releases_v12 (
                    release_id, strategy_key, version_tag, parent_release_id,
                    content_hash, strategy_json, profiles_json, universe_spec_json,
                    resolved_universe_json, note, created_at
                )
                SELECT
                    release_id,
                    COALESCE(NULLIF(json_extract(strategy_json, '$.scoring_mode'), ''), 'alpha_static_pit'),
                    version_tag,
                    parent_release_id,
                    content_hash,
                    strategy_json,
                    profiles_json,
                    universe_spec_json,
                    resolved_universe_json,
                    note,
                    created_at
                FROM config_releases
                """
            )
            conn.execute("DROP TABLE config_releases")
            conn.execute("ALTER TABLE config_releases_v12 RENAME TO config_releases")
    else:
        conn.execute(
            """
            CREATE TABLE config_releases (
                release_id INTEGER PRIMARY KEY AUTOINCREMENT,
                strategy_key TEXT NOT NULL DEFAULT 'alpha_static_pit',
                version_tag TEXT NOT NULL,
                parent_release_id INTEGER,
                content_hash TEXT NOT NULL,
                strategy_json TEXT NOT NULL,
                profiles_json TEXT NOT NULL,
                universe_spec_json TEXT NOT NULL,
                resolved_universe_json TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (strategy_key, version_tag)
            )
            """
        )

    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_config_releases_strategy
        ON config_releases (strategy_key, release_id DESC)
        """
    )

    # Clear cross-strategy parent_release_id pointers inherited from pre-v12 single-line history
    conn.execute(
        """
        UPDATE config_releases
        SET parent_release_id = NULL
        WHERE parent_release_id IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM config_releases parent
              WHERE parent.release_id = config_releases.parent_release_id
                AND parent.strategy_key != config_releases.strategy_key
          )
        """
    )

    # 2. Add strategy_key to release_audit_log and backfill
    if _table_exists(conn, "release_audit_log"):
        audit_cols = _table_columns(conn, "release_audit_log")
        if "strategy_key" not in audit_cols:
            conn.execute(
                "ALTER TABLE release_audit_log ADD COLUMN strategy_key TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            UPDATE release_audit_log
            SET strategy_key = COALESCE(
                (SELECT cr.strategy_key FROM config_releases cr WHERE cr.release_id = release_audit_log.to_release_id),
                'alpha_static_pit'
            )
            WHERE strategy_key = ''
            """
        )

    # 3. Add strategy_key to config_drafts and migrate legacy 'default' draft to its strategy_key
    if _table_exists(conn, "config_drafts"):
        draft_cols = _table_columns(conn, "config_drafts")
        if "strategy_key" not in draft_cols:
            conn.execute(
                "ALTER TABLE config_drafts ADD COLUMN strategy_key TEXT NOT NULL DEFAULT ''"
            )
        conn.execute(
            """
            UPDATE config_drafts
            SET strategy_key = COALESCE(
                NULLIF(json_extract(strategy_json, '$.scoring_mode'), ''),
                'alpha_static_pit'
            )
            WHERE strategy_key = ''
            """
        )
        default_row = conn.execute(
            """
            SELECT draft_id, strategy_key, base_release_id, revision, strategy_json,
                   profiles_json, universe_spec_json, resolved_universe_json, updated_at
            FROM config_drafts
            WHERE draft_id = 'default'
            """
        ).fetchone()
        if default_row is not None:
            def_sk = str(default_row[1] or "alpha_static_pit")
            exists_sk = conn.execute(
                "SELECT 1 FROM config_drafts WHERE draft_id = ?",
                (def_sk,),
            ).fetchone()
            if exists_sk is None:
                conn.execute(
                    """
                    INSERT INTO config_drafts (
                        draft_id, strategy_key, base_release_id, revision, strategy_json,
                        profiles_json, universe_spec_json, resolved_universe_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        def_sk,
                        def_sk,
                        default_row[2],
                        default_row[3],
                        default_row[4],
                        default_row[5],
                        default_row[6],
                        default_row[7],
                        default_row[8],
                    ),
                )
            conn.execute("DELETE FROM config_drafts WHERE draft_id = 'default'")

    # 4. Sync per-strategy active pointers & seed missing built-in strategies if DB is already bootstrapped
    existing_releases = conn.execute(
        """
        SELECT release_id, strategy_key, strategy_json, profiles_json,
               universe_spec_json, resolved_universe_json
        FROM config_releases
        ORDER BY release_id ASC
        """
    ).fetchall()
    if not existing_releases:
        return

    meta_active = conn.execute(
        "SELECT value FROM app_meta WHERE key = 'active_release_id'"
    ).fetchone()
    global_active_rid = int(meta_active[0]) if (meta_active and str(meta_active[0]).strip().isdigit()) else None

    template_row = None
    active_sk = ""
    by_strategy: dict[str, list[tuple]] = {}
    for row in existing_releases:
        rid = int(row[0])
        sk = str(row[1] or "alpha_static_pit")
        by_strategy.setdefault(sk, []).append(row)
        if global_active_rid is not None and rid == global_active_rid:
            template_row = row
            active_sk = sk

    if template_row is None:
        template_row = existing_releases[-1]
        global_active_rid = int(template_row[0])
        active_sk = str(template_row[1] or "alpha_static_pit")

    conn.execute(
        """
        INSERT INTO app_meta (key, value) VALUES ('active_strategy_key', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (active_sk,),
    )
    conn.execute(
        """
        INSERT INTO app_meta (key, value) VALUES ('active_release_id', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (str(global_active_rid),),
    )

    now = now_cn_iso()
    for sk, rows in by_strategy.items():
        sk_active_rid = (
            int(global_active_rid)
            if (sk == active_sk and global_active_rid is not None)
            else int(rows[-1][0])
        )
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO NOTHING
            """,
            (f"active_release_id:{sk}", str(sk_active_rid)),
        )
        has_draft = conn.execute(
            "SELECT 1 FROM config_drafts WHERE draft_id = ?",
            (sk,),
        ).fetchone()
        if has_draft is None:
            src_row = next((r for r in rows if int(r[0]) == sk_active_rid), rows[-1])
            conn.execute(
                """
                INSERT OR IGNORE INTO config_drafts (
                    draft_id, strategy_key, base_release_id, revision, strategy_json,
                    profiles_json, universe_spec_json, resolved_universe_json, updated_at
                ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (sk, sk, sk_active_rid, src_row[2], src_row[3], src_row[4], src_row[5], now),
            )

    try:
        from astock_quant.strategy.bootstrap import bootstrap_strategies
        from astock_quant.strategy.models.base import ALPHA_MODEL_REGISTRY

        registered_keys = bootstrap_strategies()
    except Exception:
        registered_keys = ["alpha_static_pit", "alpha_ml"]
        ALPHA_MODEL_REGISTRY = None

    tmpl_strat = json.loads(template_row[2])
    tmpl_profiles = json.loads(template_row[3])
    tmpl_universe_spec = json.loads(template_row[4])
    tmpl_resolved_u = json.loads(template_row[5])

    try:
        from astock_quant.config import StrategyConfig, UniverseConfig

        strat_fields = set(StrategyConfig.model_fields.keys())
        univ_fields = set(UniverseConfig.model_fields.keys())
    except Exception:
        strat_fields = set()
        univ_fields = set()

    for sk in registered_keys:
        if sk in by_strategy:
            continue
        strat_copy = json.loads(json.dumps(tmpl_strat))
        univ_copy = json.loads(json.dumps(tmpl_universe_spec))
        overrides: dict = {}
        if ALPHA_MODEL_REGISTRY is not None and ALPHA_MODEL_REGISTRY.has(sk):
            overrides.update(dict(ALPHA_MODEL_REGISTRY.get_spec(sk).default_overrides))
        raw_model_ov = (tmpl_strat.get("model_overrides") or {}).get(sk)
        if isinstance(raw_model_ov, dict):
            overrides.update(raw_model_ov)
        for k, v in overrides.items():
            if k in strat_copy or k in strat_fields:
                strat_copy[k] = v
            elif k in univ_copy or k in univ_fields:
                univ_copy[k] = v
        strat_copy["scoring_mode"] = sk
        strat_copy["model_overrides"] = {}
        c_hash = _v12_content_hash(strat_copy, tmpl_profiles, univ_copy, tmpl_resolved_u)
        strat_s = json.dumps(strat_copy, ensure_ascii=False)
        prof_s = json.dumps(tmpl_profiles, ensure_ascii=False)
        univ_s = json.dumps(univ_copy, ensure_ascii=False)
        res_u_s = json.dumps(tmpl_resolved_u, ensure_ascii=False)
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
                f"Schema v12 多策略分离自动初始化 ({sk})",
                now,
            ),
        )
        new_rid = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO app_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (f"active_release_id:{sk}", str(new_rid)),
        )
        conn.execute(
            """
            INSERT INTO release_audit_log (action, strategy_key, from_release_id, to_release_id, note, created_at)
            VALUES ('publish', ?, NULL, ?, ?, ?)
            """,
            (sk, new_rid, f"Schema v12 多策略分离自动初始化 ({sk})", now),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO config_drafts (
                draft_id, strategy_key, base_release_id, revision, strategy_json,
                profiles_json, universe_spec_json, resolved_universe_json, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
            """,
            (sk, sk, new_rid, strat_s, prof_s, univ_s, res_u_s, now),
        )


def _migrate_to_v13(conn: sqlite3.Connection) -> None:
    """Multi-paper-account support: per-account type, strategy/release/profile binding, auto_fill_mode & status."""
    if not _table_exists(conn, "accounts"):
        return
    acct_cols = _table_columns(conn, "accounts")
    if "account_type" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN account_type TEXT NOT NULL DEFAULT 'paper'"
        )
    if "strategy_key" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN strategy_key TEXT"
        )
    if "release_id" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN release_id INTEGER"
        )
    if "profile_name" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN profile_name TEXT"
        )
    if "auto_fill_mode" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN auto_fill_mode TEXT NOT NULL DEFAULT 'manual'"
        )
    if "status" not in acct_cols:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"
        )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_accounts_type_status
        ON accounts (account_type, status, account)
        """
    )


def archive_intraday_premium_to_daily(
    conn: sqlite3.Connection,
    *,
    before_date: str | None = None,
    source: str = "intraday_rollup",
) -> None:
    """Shared SQL helper archiving latest daily non-null premium_rate from intraday_snapshots."""
    from astock_quant.core.time_utils import now_cn_iso

    where_extra = " AND trade_date < ?" if before_date else ""
    params: list[object] = [source, now_cn_iso()]
    if before_date:
        params.append(before_date)
    conn.execute(
        f"""
        INSERT OR IGNORE INTO daily_etf_premium
            (code, trade_date, close_price, iopv, premium_rate, quote_time, source, updated_at)
        SELECT code, trade_date, price, iopv, premium_rate, quote_time, ?, COALESCE(created_at, ?)
        FROM (
            SELECT code, trade_date, price, iopv, premium_rate, quote_time, created_at,
                   ROW_NUMBER() OVER (PARTITION BY code, trade_date ORDER BY quote_time DESC, created_at DESC) AS rn
            FROM intraday_snapshots
            WHERE premium_rate IS NOT NULL{where_extra}
        )
        WHERE rn = 1
        """,
        params,
    )


def _migrate_to_v14(conn: sqlite3.Connection) -> None:
    """Schema v14: Permanent daily_etf_premium archive & etf_catchup_runs audit log."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS daily_etf_premium (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                close_price REAL,
                iopv REAL,
                premium_rate REAL NOT NULL,
                quote_time TEXT,
                source TEXT NOT NULL DEFAULT 'intraday_rollup',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, trade_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_daily_etf_premium_date
            ON daily_etf_premium (trade_date DESC, code)
            """,
            """
            CREATE TABLE IF NOT EXISTS etf_catchup_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                release_id INTEGER,
                trigger_mode TEXT NOT NULL DEFAULT 'catchup',
                from_date TEXT,
                to_date TEXT NOT NULL,
                days_replayed INTEGER NOT NULL DEFAULT 0,
                trades_executed INTEGER NOT NULL DEFAULT 0,
                ca_applied INTEGER NOT NULL DEFAULT 0,
                skipped_orders_count INTEGER NOT NULL DEFAULT 0,
                skipped_orders_json TEXT NOT NULL DEFAULT '[]',
                incomplete_codes_json TEXT NOT NULL DEFAULT '[]',
                ran_at TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_etf_catchup_runs_acct
            ON etf_catchup_runs (account, id DESC)
            """,
        ],
    )
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "intraday_snapshots" in tables:
        archive_intraday_premium_to_daily(conn, source="intraday_rollup")


def _migrate_to_v15(conn: sqlite3.Connection) -> None:
    """Schema v15: Orthogonal ETF datasets — daily_etf_shares (primary flows) & daily_etf_iv (QVIX)."""
    _exec_statements(
        conn,
        [
            """
            CREATE TABLE IF NOT EXISTS daily_etf_shares (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                shares REAL NOT NULL,
                share_change REAL,
                share_change_pct REAL,
                net_inflow_est REAL,
                source TEXT NOT NULL DEFAULT 'akshare_exchange_scale',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, trade_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_daily_etf_shares_date
            ON daily_etf_shares (trade_date DESC, code)
            """,
            """
            CREATE TABLE IF NOT EXISTS daily_etf_iv (
                code TEXT NOT NULL,
                trade_date TEXT NOT NULL,
                iv_open REAL,
                iv_high REAL,
                iv_low REAL,
                iv_close REAL NOT NULL,
                source TEXT NOT NULL DEFAULT 'akshare_qvix',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (code, trade_date)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_daily_etf_iv_date
            ON daily_etf_iv (trade_date DESC, code)
            """,
        ],
    )


def apply_migrations(
    conn: sqlite3.Connection,
    db_path: Path | str | None = None,
) -> int:
    """Apply pending SQLite schema migrations atomically with pre-migration backup."""
    row = conn.execute("PRAGMA user_version").fetchone()
    current = int(row[0]) if row else 0
    if current >= LATEST_SCHEMA_VERSION:
        return current

    _backup_before_migration(conn, db_path, current)

    steps = (
        (1, _migrate_to_v1),
        (2, _migrate_to_v2),
        (3, _migrate_to_v3),
        (4, _migrate_to_v4),
        (5, _migrate_to_v5),
        (6, _migrate_to_v6),
        (7, _migrate_to_v7),
        (8, _migrate_to_v8),
        (9, _migrate_to_v9),
        (10, _migrate_to_v10),
        (11, _migrate_to_v11),
        (12, _migrate_to_v12),
        (13, _migrate_to_v13),
        (14, _migrate_to_v14),
        (15, _migrate_to_v15),
    )
    migrated = False
    for target_ver, fn in steps:
        if current < target_ver:
            _run_migration_atomically(conn, target_ver, fn)
            current = target_ver
            migrated = True

    if migrated:
        try:
            conn.execute("PRAGMA analysis_limit=400;")
            conn.execute("ANALYZE;")
        except sqlite3.Error as exc:
            logger.warning("Post-migration ANALYZE skipped: %s", exc)

    return current


def bootstrap_initial_release(db, config_dir: Path | str | None = None):
    """Idempotently bootstrap initial release v1 from default.yaml + user.yaml + watchlist."""
    from astock_quant.storage.releases import ReleaseRepository

    return ReleaseRepository(db).bootstrap_initial_release(config_dir=config_dir)
