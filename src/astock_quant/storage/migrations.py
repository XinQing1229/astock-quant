from __future__ import annotations

import sqlite3

LATEST_SCHEMA_VERSION = 6


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r[1]) for r in rows}


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _migrate_to_v1(conn: sqlite3.Connection) -> None:
    conn.executescript(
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
        );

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
        );

        CREATE TABLE IF NOT EXISTS accounts (
            account TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            initial_capital REAL NOT NULL,
            cash REAL NOT NULL,
            fees_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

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
        );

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
        );

        CREATE INDEX IF NOT EXISTS idx_trades_account_date
        ON trades (account, trade_date DESC);

        CREATE TABLE IF NOT EXISTS nav_history (
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            cash REAL NOT NULL,
            market_value REAL NOT NULL,
            total_equity REAL NOT NULL,
            daily_return REAL NOT NULL DEFAULT 0.0,
            PRIMARY KEY (account, trade_date),
            FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS daily_signals (
            account TEXT NOT NULL,
            trade_date TEXT NOT NULL,
            mode TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (account, trade_date, mode)
        );

        CREATE TABLE IF NOT EXISTS app_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS corporate_actions (
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            cash_dividend_per_share REAL NOT NULL DEFAULT 0.0,
            bonus_shares_ratio REAL NOT NULL DEFAULT 0.0,
            source TEXT NOT NULL DEFAULT 'inferred',
            note TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (code, ex_date)
        );

        CREATE TABLE IF NOT EXISTS applied_corporate_actions (
            account TEXT NOT NULL,
            code TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            PRIMARY KEY (account, code, ex_date),
            FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
        );
        """
    )

    wl_cols = _table_columns(conn, "watchlist")
    if "benchmark_code" not in wl_cols:
        conn.execute(
            "ALTER TABLE watchlist ADD COLUMN benchmark_code TEXT NOT NULL DEFAULT ''"
        )
    conn.execute("PRAGMA user_version = 1;")


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    # 1. Drop redundant index duplicating daily_bars PRIMARY KEY(code, trade_date),
    #    and add date index for cross-sectional / global latest-date queries.
    conn.execute("DROP INDEX IF EXISTS idx_daily_bars_code_date;")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_daily_bars_date ON daily_bars (trade_date);"
    )

    # 2. Add source and updated_at provenance columns to daily_bars.
    bar_cols = _table_columns(conn, "daily_bars")
    if "source" not in bar_cols:
        conn.execute(
            "ALTER TABLE daily_bars ADD COLUMN source TEXT NOT NULL DEFAULT ''"
        )
    if "updated_at" not in bar_cols:
        conn.execute(
            "ALTER TABLE daily_bars ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
        )

    # 3. Extend daily_signals primary key to include profile_name.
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
        ON daily_signals (account, mode, profile_name, trade_date DESC, created_at DESC);
        """
    )

    # 4. Create new P1/P2 tables: trading_calendar, instruments, sync_state, intraday_snapshots.
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS trading_calendar (
            trade_date TEXT PRIMARY KEY,
            exchange TEXT NOT NULL DEFAULT 'SSE',
            is_open INTEGER NOT NULL DEFAULT 1
        );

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
        );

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
        );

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
        );

        CREATE INDEX IF NOT EXISTS idx_intraday_snapshots_date
        ON intraday_snapshots (trade_date DESC, code);

        INSERT OR IGNORE INTO app_meta (key, value) VALUES ('bars_revision', '1');
        """
    )
    conn.execute("PRAGMA user_version = 2;")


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

    conn.executescript(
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
        );

        CREATE INDEX IF NOT EXISTS idx_cash_flows_account_date
        ON cash_flows (account, flow_date DESC, id DESC);

        CREATE TABLE IF NOT EXISTS stop_loss_cooldowns (
            account TEXT NOT NULL,
            code TEXT NOT NULL,
            trigger_date TEXT NOT NULL,
            cooldown_until TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            PRIMARY KEY (account, code),
            FOREIGN KEY (account) REFERENCES accounts(account) ON DELETE CASCADE
        );
        """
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

    conn.execute("PRAGMA user_version = 3;")


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    conn.executescript(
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
        );

        CREATE INDEX IF NOT EXISTS idx_research_experiments_run_at
        ON research_experiments (run_at DESC, id DESC);
        """
    )

    if _table_exists(conn, "daily_signals"):
        conn.execute(
            """
            DELETE FROM daily_signals
            WHERE payload_json LIKE '%v2_adaptive%'
               OR payload_json LIKE '%v1_legacy%'
            """
        )

    conn.execute("PRAGMA user_version = 4;")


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

    conn.executescript(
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
        );

        CREATE INDEX IF NOT EXISTS idx_universe_snapshots_lookup
        ON universe_snapshots (universe_name, as_of_date, code);
        """
    )
    conn.execute("PRAGMA user_version = 5;")


def _migrate_to_v6(conn: sqlite3.Connection) -> None:
    """D1-2 / D1-3 / D1-4: Add PIT limit_rules, data_quarantine, and data_versions tables."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS limit_rules (
            board TEXT NOT NULL,
            effective_from TEXT NOT NULL,
            effective_to TEXT NOT NULL,
            is_st INTEGER NOT NULL DEFAULT 0,
            limit_pct REAL NOT NULL,
            note TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (board, effective_from, is_st)
        );

        CREATE TABLE IF NOT EXISTS data_quarantine (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quarantined_at TEXT NOT NULL,
            code TEXT NOT NULL,
            trade_date TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '',
            payload_json TEXT NOT NULL DEFAULT '{}'
        );

        CREATE INDEX IF NOT EXISTS idx_data_quarantine_code_date
        ON data_quarantine (code, trade_date DESC);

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
        );

        CREATE INDEX IF NOT EXISTS idx_data_versions_hash
        ON data_versions (dataset_hash);
        """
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
    conn.execute("PRAGMA user_version = 6;")


def apply_migrations(conn: sqlite3.Connection) -> int:
    """Apply pending SQLite schema migrations sequentially and return current user_version."""
    row = conn.execute("PRAGMA user_version").fetchone()
    current = int(row[0]) if row else 0

    if current < 1:
        _migrate_to_v1(conn)
        current = 1
    if current < 2:
        _migrate_to_v2(conn)
        current = 2
    if current < 3:
        _migrate_to_v3(conn)
        current = 3
    if current < 4:
        _migrate_to_v4(conn)
        current = 4
    if current < 5:
        _migrate_to_v5(conn)
        current = 5
    if current < 6:
        _migrate_to_v6(conn)
        current = 6

    return current
