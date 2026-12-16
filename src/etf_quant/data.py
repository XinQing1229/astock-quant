"""只读 SQLite 数据装载层与 PIT 上市过滤。

本模块对 `data/quant.db` 严格保持只读访问，不修改主数据库任何表。
同时支持通过纯内存 DataFrame 构造 `MarketDataBundle`，便于单元测试与离线研究。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from pathlib import Path
import sqlite3
import threading

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CorporateActionEvent:
    code: str
    ex_date: str
    cash_dividend_per_share: float = 0.0
    bonus_shares_ratio: float = 0.0


@dataclass(frozen=True)
class OpenBarSnapshot:
    """Public read-only snapshot of open-bar tradability fields for a single symbol/date."""

    is_suspended: bool
    raw_open: float
    raw_high: float | None
    raw_low: float | None
    prev_raw_close: float
    adj_high: float
    adj_low: float


@dataclass
class MarketDataBundle:
    """对齐后的 ETF 日线面板集合（索引为升序 YYYY-MM-DD 交易日）。"""

    adj_close: pd.DataFrame
    adj_high: pd.DataFrame
    adj_low: pd.DataFrame
    raw_open: pd.DataFrame
    raw_close: pd.DataFrame
    amount: pd.DataFrame
    is_suspended: pd.DataFrame
    corporate_actions: dict[str, dict[str, CorporateActionEvent]] = field(default_factory=dict)
    premium_rates: pd.DataFrame = field(default_factory=pd.DataFrame)
    raw_high: pd.DataFrame | None = None
    raw_low: pd.DataFrame | None = None
    adj_open: pd.DataFrame | None = None
    etf_share_change_pct: pd.DataFrame = field(default_factory=pd.DataFrame)
    etf_iv_close: pd.DataFrame = field(default_factory=pd.DataFrame)

    def __post_init__(self) -> None:
        self.dates: list[str] = [str(d) for d in self.adj_close.index.tolist()]
        self.codes: list[str] = list(self.adj_close.columns)
        self._code_to_idx: dict[str, int] = {c: i for i, c in enumerate(self.codes)}
        self._date_to_idx: dict[str, int] = {d: i for i, d in enumerate(self.dates)}

        # Pure float64/int NumPy views for zero-overhead inner loops
        self._adj_close_np: np.ndarray = self.adj_close.to_numpy(dtype=np.float64, copy=False)
        self._adj_high_np: np.ndarray = self.adj_high.to_numpy(dtype=np.float64, copy=False)
        self._adj_low_np: np.ndarray = self.adj_low.to_numpy(dtype=np.float64, copy=False)
        if self.adj_open is not None and not self.adj_open.empty:
            adj_open_aligned = (
                self.adj_open.reindex(index=self.adj_close.index, columns=self.codes)
                .combine_first(self.adj_close)
            )
            self._adj_open_np: np.ndarray = adj_open_aligned.to_numpy(dtype=np.float64, copy=False)
        else:
            self._adj_open_np = self._adj_close_np
        self._raw_open_np: np.ndarray = self.raw_open.to_numpy(dtype=np.float64, copy=False)
        self._raw_close_np: np.ndarray = self.raw_close.to_numpy(dtype=np.float64, copy=False)
        self._raw_high_np: np.ndarray | None = (
            self.raw_high.reindex(index=self.adj_close.index, columns=self.codes).to_numpy(dtype=np.float64, copy=False)
            if self.raw_high is not None and not self.raw_high.empty
            else None
        )
        self._raw_low_np: np.ndarray | None = (
            self.raw_low.reindex(index=self.adj_close.index, columns=self.codes).to_numpy(dtype=np.float64, copy=False)
            if self.raw_low is not None and not self.raw_low.empty
            else None
        )
        self._amount_np: np.ndarray = self.amount.to_numpy(dtype=np.float64, copy=False)
        self._is_suspended_np: np.ndarray = (
            self.is_suspended.reindex(index=self.adj_close.index, columns=self.codes)
            .fillna(0)
            .to_numpy(dtype=np.int8, copy=False)
        )

        # Precompute cumulative valid bar counts per symbol for O(1) PIT listing checks
        valid_mask = self.adj_close.notna() & (self.adj_close > 0)
        self._cum_valid_bars: pd.DataFrame = valid_mask.cumsum()
        self._cum_valid_np: np.ndarray = self._cum_valid_bars.to_numpy(dtype=np.int32, copy=False)

        # Precompute compressed non-NaN price & (price, amount) arrays for O(1) exact tail slicing
        n_rows, n_cols = self._adj_close_np.shape
        notna_c = ~np.isnan(self._adj_close_np)
        self._cum_notna_close: np.ndarray = np.cumsum(notna_c, axis=0, dtype=np.int32)
        self._clean_close_by_col: list[np.ndarray] = [
            np.ascontiguousarray(self._adj_close_np[notna_c[:, j], j], dtype=np.float64)
            for j in range(n_cols)
        ]

        notna_ca = notna_c & (~np.isnan(self._amount_np))
        self._cum_notna_ca: np.ndarray = np.cumsum(notna_ca, axis=0, dtype=np.int32)
        self._clean_ca_close_by_col: list[np.ndarray] = [
            np.ascontiguousarray(self._adj_close_np[notna_ca[:, j], j], dtype=np.float64)
            for j in range(n_cols)
        ]
        self._clean_ca_amt_by_col: list[np.ndarray] = [
            np.ascontiguousarray(self._amount_np[notna_ca[:, j], j], dtype=np.float64)
            for j in range(n_cols)
        ]

        notna_ohlc = (
            notna_c
            & np.isfinite(self._adj_open_np)
            & np.isfinite(self._adj_high_np)
            & np.isfinite(self._adj_low_np)
            & (self._adj_close_np > 0.0)
            & (self._adj_open_np > 0.0)
            & (self._adj_high_np > 0.0)
            & (self._adj_low_np > 0.0)
        )
        self._cum_notna_ohlc: np.ndarray = np.cumsum(notna_ohlc, axis=0, dtype=np.int32)
        self._clean_ohlc_by_col: list[tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = [
            (
                np.ascontiguousarray(self._adj_open_np[notna_ohlc[:, j], j], dtype=np.float64),
                np.ascontiguousarray(self._adj_high_np[notna_ohlc[:, j], j], dtype=np.float64),
                np.ascontiguousarray(self._adj_low_np[notna_ohlc[:, j], j], dtype=np.float64),
                np.ascontiguousarray(self._adj_close_np[notna_ohlc[:, j], j], dtype=np.float64),
            )
            for j in range(n_cols)
        ]

        # Fast O(1) index maps for live premium_rates lookup (mutation-safe)
        if not self.premium_rates.empty:
            self._prem_shape: tuple[int, int] = self.premium_rates.shape
            self._prem_date_to_idx: dict[str, int] = {
                str(d): i for i, d in enumerate(self.premium_rates.index.tolist())
            }
            self._prem_code_to_idx: dict[str, int] = {
                str(c): i for i, c in enumerate(self.premium_rates.columns.tolist())
            }
        else:
            self._prem_shape = (0, 0)
            self._prem_date_to_idx = {}
            self._prem_code_to_idx = {}

        # Precompute calendar schedule flags (eliminating thousands of pd.Timestamp parses)
        ts_list = [pd.Timestamp(d) for d in self.dates]
        self._timestamps: list[pd.Timestamp] = ts_list
        month_end = np.zeros(n_rows, dtype=bool)
        quarter_end = np.zeros(n_rows, dtype=bool)
        for i in range(n_rows):
            cur = ts_list[i]
            nxt = cur + pd.tseries.offsets.BDay(1) if i == n_rows - 1 else ts_list[i + 1]
            month_end[i] = (cur.year, cur.month) != (nxt.year, nxt.month)
            quarter_end[i] = (cur.year, (cur.month - 1) // 3) != (nxt.year, (nxt.month - 1) // 3)
        self._is_month_end: np.ndarray = month_end
        self._is_quarter_end: np.ndarray = quarter_end
        self._cache_lock = threading.Lock()
        self._week_rebalance_cache: dict[int, np.ndarray] = {}
        self._rolling_vol_cache: dict[int, list[np.ndarray]] = {}

    def is_period_end(self, date_idx: int, freq: str) -> bool:
        if date_idx < 0 or date_idx >= len(self.dates):
            return False
        if freq == "monthly":
            return bool(self._is_month_end[date_idx])
        if freq == "quarterly":
            return bool(self._is_quarter_end[date_idx])
        raise ValueError(f"Unsupported period freq: {freq}")

    def is_week_rebalance_day(self, date_idx: int, target_weekday: int = 4) -> bool:
        n_rows = len(self.dates)
        if date_idx < 0 or date_idx >= n_rows:
            return False
        mask = self._week_rebalance_cache.get(target_weekday)
        if mask is None:
            with self._cache_lock:
                mask = self._week_rebalance_cache.get(target_weekday)
                if mask is None:
                    arr = np.zeros(n_rows, dtype=bool)
                    ts_list = self._timestamps
                    for i in range(n_rows):
                        cur = ts_list[i]
                        if i == n_rows - 1:
                            arr[i] = cur.weekday() >= target_weekday
                        else:
                            nxt = ts_list[i + 1]
                            if cur.isocalendar()[:2] != nxt.isocalendar()[:2]:
                                arr[i] = True
                            elif target_weekday < 4 and cur.weekday() == target_weekday:
                                arr[i] = True
                    self._week_rebalance_cache[target_weekday] = arr
                    mask = arr
        return bool(mask[date_idx])

    def get_clean_close_prefix(self, date_idx: int, code: str) -> np.ndarray | None:
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return None
        k = int(self._cum_notna_close[date_idx, col_i])
        return self._clean_close_by_col[col_i][:k]

    def get_clean_ca_prefix(self, date_idx: int, code: str) -> tuple[np.ndarray, np.ndarray] | None:
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return None
        k = int(self._cum_notna_ca[date_idx, col_i])
        return self._clean_ca_close_by_col[col_i][:k], self._clean_ca_amt_by_col[col_i][:k]

    def get_clean_ohlc_prefix(
        self, date_idx: int, code: str
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None:
        """O(1) strictly causal prefix of positive finite adjusted (open, high, low, close)."""
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return None
        k = int(self._cum_notna_ohlc[date_idx, col_i])
        o_arr, h_arr, l_arr, c_arr = self._clean_ohlc_by_col[col_i]
        return o_arr[:k], h_arr[:k], l_arr[:k], c_arr[:k]

    def get_clean_rolling_vol_prefix(self, date_idx: int, code: str, vol_window: int) -> np.ndarray | None:
        """Return precomputed rolling std(ddof=1) of clean returns up to date_idx (exact pandas match)."""
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return None
        per_col = self._rolling_vol_cache.get(vol_window)
        if per_col is None:
            with self._cache_lock:
                per_col = self._rolling_vol_cache.get(vol_window)
                if per_col is None:
                    built: list[np.ndarray] = []
                    for c_arr in self._clean_close_by_col:
                        if len(c_arr) < vol_window + 1:
                            built.append(np.empty(0, dtype=np.float64))
                        else:
                            rets = c_arr[1:] / c_arr[:-1] - 1.0
                            rvol = pd.Series(rets).rolling(vol_window).std(ddof=1).to_numpy(dtype=np.float64)
                            built.append(rvol)
                    self._rolling_vol_cache[vol_window] = built
                    per_col = built
        k = int(self._cum_notna_close[date_idx, col_i])
        n_rets = k - 1
        if n_rets < vol_window:
            return None
        rvol_arr = per_col[col_i]
        # Valid rolling std starts at index vol_window - 1
        return rvol_arr[vol_window - 1 : n_rets]

    def is_eligible_pit(
        self,
        date_idx: int,
        code: str,
        min_listing_days: int = 60,
    ) -> bool:
        """严格 PIT 校验：截至 date_idx 当日，标的须已上市满 min_listing_days 且当日有效未停牌。"""
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return False
        price = self._adj_close_np[date_idx, col_i]
        if math.isnan(price) or price <= 0.0:
            return False
        if self._is_suspended_np[date_idx, col_i] != 0:
            return False
        return int(self._cum_valid_np[date_idx, col_i]) >= min_listing_days

    def get_open_bar_snapshot(self, date_idx: int, code: str) -> OpenBarSnapshot | None:
        """Return a public read-only snapshot for open tradability & limit-lock checks."""
        col_i = self._code_to_idx.get(code)
        if col_i is None or date_idx < 0 or date_idx >= len(self.dates):
            return None
        is_susp = int(self._is_suspended_np[date_idx, col_i]) != 0
        raw_op = float(self._raw_open_np[date_idx, col_i])
        raw_hi = (
            float(self._raw_high_np[date_idx, col_i])
            if self._raw_high_np is not None
            else None
        )
        raw_lo = (
            float(self._raw_low_np[date_idx, col_i])
            if self._raw_low_np is not None
            else None
        )
        prev_close = 0.0
        if date_idx > 0:
            prev_ser = self._raw_close_np[:date_idx, col_i]
            valid_prev = prev_ser[np.isfinite(prev_ser) & (prev_ser > 0.0)]
            if len(valid_prev) > 0:
                prev_close = float(valid_prev[-1])
        return OpenBarSnapshot(
            is_suspended=is_susp,
            raw_open=raw_op,
            raw_high=raw_hi,
            raw_low=raw_lo,
            prev_raw_close=prev_close,
            adj_high=float(self._adj_high_np[date_idx, col_i]),
            adj_low=float(self._adj_low_np[date_idx, col_i]),
        )

    def latest_premium_rate(self, trade_date: str, code: str) -> float | None:
        prem = self.premium_rates
        if prem.empty:
            return None
        r_i = self._prem_date_to_idx.get(trade_date)
        c_i = self._prem_code_to_idx.get(code)
        if r_i is not None and c_i is not None and prem.shape == self._prem_shape:
            val = prem.iat[r_i, c_i]
            if pd.isna(val):
                return None
            return float(val)
        if code not in prem.columns or trade_date not in prem.index:
            return None
        val = prem.at[trade_date, code]
        if pd.isna(val):
            return None
        return float(val)

    def latest_share_change_pct(
        self, date_idx: int, code: str, *, lag_days: int = 1
    ) -> float | None:
        """PIT-safe daily ETF share change rate (default lag_days=1 since exchange publishes T shares on T+1)."""
        df = self.etf_share_change_pct
        eff_idx = date_idx - max(0, int(lag_days))
        if df.empty or eff_idx < 0 or eff_idx >= len(self.dates) or code not in df.columns:
            return None
        td = self.dates[eff_idx]
        if td not in df.index:
            return None
        val = df.at[td, code]
        return None if pd.isna(val) else float(val)

    def latest_iv_close(self, date_idx: int, code: str) -> float | None:
        """Strictly causal option implied volatility (QVIX) close available at `date_idx`."""
        df = self.etf_iv_close
        if df.empty or date_idx < 0 or date_idx >= len(self.dates) or code not in df.columns:
            return None
        td = self.dates[date_idx]
        if td not in df.index:
            return None
        val = df.at[td, code]
        return None if pd.isna(val) else float(val)

    def latest_pit_premium_rate(
        self,
        date_idx: int,
        code: str,
        *,
        qdii_codes: frozenset[str] = frozenset(
            {"SH513100", "SZ159941", "SH513500", "SZ159655", "SH513180", "SH513010"}
        ),
        qdii_lag_days: int = 2,
    ) -> float | None:
        """PIT-safe historical NAV premium lookup (lags QDII NAV by `qdii_lag_days` to avoid timezone leakage)."""
        lag = max(0, int(qdii_lag_days)) if code in qdii_codes else 0
        eff_idx = date_idx - lag
        if eff_idx < 0 or eff_idx >= len(self.dates):
            return None
        return self.latest_premium_rate(self.dates[eff_idx], code)


DEFAULT_QDII_PREMIUM_CODES: frozenset[str] = frozenset(
    {"SH513100", "SZ159941", "SH513500", "SZ159655", "SH513180", "SH513010"}
)
DEFAULT_US_TIMEZONE_IV_CODES: frozenset[str] = frozenset({"SH513500", "SH518880"})


def _align_iv_series_causal(
    obs_dates: np.ndarray,
    obs_vals: np.ndarray,
    target_dates: np.ndarray,
    *,
    strict_lt: bool,
) -> np.ndarray:
    """Strictly causal as-of alignment for daily IV series (`strict_lt=True` for US-close CBOE IV)."""
    if len(obs_dates) == 0:
        return np.full(len(target_dates), np.nan, dtype=np.float64)
    side = "left" if strict_lt else "right"
    pos = np.searchsorted(obs_dates, target_dates, side=side) - 1
    out = np.full(len(target_dates), np.nan, dtype=np.float64)
    valid = pos >= 0
    out[valid] = obs_vals[pos[valid]]
    return out


def load_etf_data_from_sqlite(
    db_path: str | Path,
    codes: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    warmup_calendar_days: int = 420,
    *,
    as_of_date: str | None = None,
    pit_lag_nav_backfill: bool = True,
    qdii_nav_lag_days: int = 2,
    domestic_nav_lag_days: int = 1,
) -> MarketDataBundle:
    """只读加载指定 ETF 池的复权/未复权日线、除权除息与盘中 IOPV 溢价率。"""
    from astock_quant.core.query_semantics import validate_window_args

    norm_start, eff_end, _ = validate_window_args(
        start_date=start_date,
        end_date=end_date,
        as_of_date=as_of_date,
    )
    resolved = Path(db_path)
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")

    unique_codes = list(dict.fromkeys(codes))
    if not unique_codes:
        raise ValueError("codes must not be empty")

    # Fetch extra warmup bars before start_date so indicators (60d/252d) are ready on day 1
    query_start: str | None = None
    if norm_start:
        ts = pd.Timestamp(norm_start) - pd.Timedelta(days=warmup_calendar_days)
        query_start = ts.strftime("%Y-%m-%d")

    uri = f"file:{resolved.resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        placeholders = ",".join("?" for _ in unique_codes)
        params: list[object] = list(unique_codes)
        where_clauses = [f"code IN ({placeholders})"]
        if query_start:
            where_clauses.append("trade_date >= ?")
            params.append(query_start)
        if eff_end:
            where_clauses.append("trade_date <= ?")
            params.append(eff_end)
        where_sql = " AND ".join(where_clauses)

        bar_cols_info = {str(r[1]) for r in conn.execute("PRAGMA table_info(daily_bars)").fetchall()}
        has_raw_hl = "raw_high" in bar_cols_info and "raw_low" in bar_cols_info
        has_adj_open = "adj_open" in bar_cols_info
        raw_hl_sql = ", raw_high, raw_low" if has_raw_hl else ""
        adj_open_sql = ", adj_open" if has_adj_open else ""
        bars_df = pd.read_sql_query(
            f"""
            SELECT code, trade_date, raw_open, raw_close{raw_hl_sql}{adj_open_sql}, adj_high, adj_low, adj_close,
                   amount, COALESCE(is_suspended, 0) AS is_suspended
            FROM daily_bars
            WHERE {where_sql}
            ORDER BY trade_date ASC, code ASC
            """,
            conn,
            params=params,
        )
        if bars_df.empty:
            raise ValueError(f"No daily_bars found for codes={unique_codes} in {resolved}")

        # Corporate actions: trust authoritative ('provider', 'manual') records when `source` column exists
        ca_cols_info = {str(r[1]) for r in conn.execute("PRAGMA table_info(corporate_actions)").fetchall()}
        ca_source_filter = " AND source IN ('provider', 'manual')" if "source" in ca_cols_info else ""
        ca_df = pd.read_sql_query(
            f"""
            SELECT code, ex_date,
                   COALESCE(cash_dividend_per_share, 0.0) AS cash_dividend_per_share,
                   COALESCE(bonus_shares_ratio, 0.0) AS bonus_shares_ratio
            FROM corporate_actions
            WHERE code IN ({placeholders}){ca_source_filter}
            ORDER BY ex_date ASC
            """,
            conn,
            params=list(unique_codes),
        )

        # Merge permanent daily_etf_premium archive with latest intraday_snapshots (graceful fallback on older schemas)
        existing_tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "daily_etf_premium" in existing_tables and "intraday_snapshots" in existing_tables:
            prem_cols_info = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(daily_etf_premium)").fetchall()
            }
            prem_src_sql = "COALESCE(source, 'intraday_rollup')" if "source" in prem_cols_info else "'intraday_rollup'"
            prem_df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, premium_rate, source, quote_time
                FROM (
                    SELECT code, trade_date, premium_rate, source, quote_time,
                           ROW_NUMBER() OVER (PARTITION BY code, trade_date ORDER BY quote_time DESC, priority DESC) AS rn
                    FROM (
                        SELECT code, trade_date, premium_rate, {prem_src_sql} AS source,
                               COALESCE(quote_time, '') AS quote_time, 2 AS priority
                        FROM daily_etf_premium
                        WHERE code IN ({placeholders}) AND premium_rate IS NOT NULL
                        UNION ALL
                        SELECT code, trade_date, premium_rate, 'intraday_snapshot' AS source,
                               COALESCE(quote_time, '') AS quote_time, 1 AS priority
                        FROM intraday_snapshots
                        WHERE code IN ({placeholders}) AND premium_rate IS NOT NULL
                    )
                )
                WHERE rn = 1
                """,
                conn,
                params=[*unique_codes, *unique_codes],
            )
        elif "daily_etf_premium" in existing_tables:
            prem_cols_info = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(daily_etf_premium)").fetchall()
            }
            prem_src_sql = "COALESCE(source, 'intraday_rollup')" if "source" in prem_cols_info else "'intraday_rollup'"
            prem_qt_sql = "COALESCE(quote_time, '')" if "quote_time" in prem_cols_info else "''"
            prem_df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, premium_rate, {prem_src_sql} AS source, {prem_qt_sql} AS quote_time
                FROM daily_etf_premium
                WHERE code IN ({placeholders}) AND premium_rate IS NOT NULL
                """,
                conn,
                params=list(unique_codes),
            )
        else:
            prem_df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, premium_rate, 'intraday_snapshot' AS source, quote_time
                FROM (
                    SELECT code, trade_date, premium_rate, COALESCE(quote_time, '') AS quote_time,
                           ROW_NUMBER() OVER (PARTITION BY code, trade_date ORDER BY quote_time DESC, created_at DESC) AS rn
                    FROM intraday_snapshots
                    WHERE code IN ({placeholders}) AND premium_rate IS NOT NULL
                )
                WHERE rn = 1
                """,
                conn,
                params=list(unique_codes),
            )

        if "daily_etf_shares" in existing_tables:
            shares_df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, share_change_pct
                FROM daily_etf_shares
                WHERE code IN ({placeholders}) AND share_change_pct IS NOT NULL
                ORDER BY trade_date ASC, code ASC
                """,
                conn,
                params=list(unique_codes),
            )
        else:
            shares_df = pd.DataFrame()

        if "daily_etf_iv" in existing_tables:
            iv_cols_info = {
                str(r[1]) for r in conn.execute("PRAGMA table_info(daily_etf_iv)").fetchall()
            }
            iv_src_sql = "COALESCE(source, 'akshare_qvix')" if "source" in iv_cols_info else "'akshare_qvix'"
            iv_query_codes = list(dict.fromkeys([*unique_codes, "SH510300", "SH510050"]))
            iv_ph = ",".join("?" for _ in iv_query_codes)
            iv_df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, iv_close, {iv_src_sql} AS source
                FROM daily_etf_iv
                WHERE code IN ({iv_ph}) AND iv_close IS NOT NULL
                ORDER BY trade_date ASC, code ASC
                """,
                conn,
                params=iv_query_codes,
            )
        else:
            iv_df = pd.DataFrame()
    finally:
        conn.close()

    def _pivot(col: str, fill_value: float | None = None) -> pd.DataFrame:
        piv = bars_df.pivot(index="trade_date", columns="code", values=col)
        piv = piv.reindex(columns=unique_codes).sort_index()
        if fill_value is not None:
            piv = piv.fillna(fill_value)
        return piv.astype(float)

    adj_close = _pivot("adj_close")
    adj_high = _pivot("adj_high")
    adj_low = _pivot("adj_low")
    adj_open = _pivot("adj_open") if has_adj_open and "adj_open" in bars_df.columns else None
    raw_open = _pivot("raw_open")
    raw_close = _pivot("raw_close")
    raw_high = _pivot("raw_high") if has_raw_hl and "raw_high" in bars_df.columns else None
    raw_low = _pivot("raw_low") if has_raw_hl and "raw_low" in bars_df.columns else None
    amount = _pivot("amount", fill_value=0.0)
    is_suspended = _pivot("is_suspended", fill_value=0.0).astype(int)

    # Fallback: if adj_high/adj_low/adj_open are missing on some rows, approximate safely with adj_close
    adj_high = adj_high.combine_first(adj_close)
    adj_low = adj_low.combine_first(adj_close)
    if adj_open is not None:
        adj_open = adj_open.combine_first(adj_close)

    corporate_actions: dict[str, dict[str, CorporateActionEvent]] = {}
    for row in ca_df.itertuples(index=False):
        ev = CorporateActionEvent(
            code=str(row.code),
            ex_date=str(row.ex_date),
            cash_dividend_per_share=float(row.cash_dividend_per_share or 0.0),
            bonus_shares_ratio=float(row.bonus_shares_ratio or 0.0),
        )
        corporate_actions.setdefault(ev.code, {})[ev.ex_date] = ev

    if not prem_df.empty:
        if pit_lag_nav_backfill and "source" in prem_df.columns:
            # Post-close official NAV backfill rows carry source='nav_backfill' and quote_time <= '00:00:00'
            # (live intraday / 15:00 IOPV captures remain 0-lag and take precedence over shifted backfill)
            qt_ser = (
                prem_df["quote_time"].fillna("").astype(str)
                if "quote_time" in prem_df.columns
                else pd.Series("", index=prem_df.index)
            )
            backfill_mask = (prem_df["source"].astype(str) == "nav_backfill") & (qt_ser <= "00:00:00")
            live_df = prem_df[~backfill_mask]
            backfill_df = prem_df[backfill_mask]

            if not live_df.empty:
                live_piv = (
                    live_df.pivot(index="trade_date", columns="code", values="premium_rate")
                    .reindex(index=adj_close.index, columns=unique_codes)
                    .astype(float)
                )
            else:
                live_piv = pd.DataFrame(
                    np.nan, index=adj_close.index, columns=unique_codes, dtype=float
                )

            if not backfill_df.empty:
                bf_piv = (
                    backfill_df.pivot(index="trade_date", columns="code", values="premium_rate")
                    .reindex(index=adj_close.index, columns=unique_codes)
                    .astype(float)
                )
                for col in bf_piv.columns:
                    lag_n = (
                        max(0, int(qdii_nav_lag_days))
                        if col in DEFAULT_QDII_PREMIUM_CODES
                        else max(0, int(domestic_nav_lag_days))
                    )
                    if lag_n > 0:
                        bf_piv[col] = bf_piv[col].shift(lag_n)
                premium_rates = live_piv.combine_first(bf_piv)
            else:
                premium_rates = live_piv
        else:
            premium_rates = (
                prem_df.pivot(index="trade_date", columns="code", values="premium_rate")
                .reindex(index=adj_close.index, columns=unique_codes)
                .astype(float)
            )
    else:
        premium_rates = pd.DataFrame(
            np.nan, index=adj_close.index, columns=unique_codes, dtype=float
        )

    if not shares_df.empty:
        etf_share_change_pct = (
            shares_df.pivot(index="trade_date", columns="code", values="share_change_pct")
            .reindex(index=adj_close.index, columns=unique_codes)
            .astype(float)
        )
    else:
        etf_share_change_pct = pd.DataFrame(
            np.nan, index=adj_close.index, columns=unique_codes, dtype=float
        )

    if not iv_df.empty:
        target_dates_np = adj_close.index.astype(str).to_numpy(dtype=str)
        aligned_iv: dict[str, np.ndarray] = {}
        for code_key, grp in iv_df.groupby("code", sort=False):
            c_str = str(code_key)
            g = grp.sort_values("trade_date")
            src_set = set(g["source"].astype(str).tolist()) if "source" in g.columns else set()
            is_us_tz = (c_str in DEFAULT_US_TIMEZONE_IV_CODES) or ("cboe_iv_csv" in src_set)
            aligned_iv[c_str] = _align_iv_series_causal(
                g["trade_date"].astype(str).to_numpy(dtype=str),
                g["iv_close"].to_numpy(dtype=np.float64),
                target_dates_np,
                strict_lt=is_us_tz,
            )

        # Domestic dividend ETF proxy: inherit contemporaneous A-share broad iVIX (300ETF preferred, else 50ETF)
        if "SH510880" in unique_codes and "SH510880" not in aligned_iv:
            iv300 = aligned_iv.get("SH510300")
            iv50 = aligned_iv.get("SH510050")
            if iv300 is not None and iv50 is not None:
                aligned_iv["SH510880"] = np.where(np.isfinite(iv300), iv300, iv50)
            elif iv300 is not None:
                aligned_iv["SH510880"] = iv300.copy()
            elif iv50 is not None:
                aligned_iv["SH510880"] = iv50.copy()

        etf_iv_close = pd.DataFrame(
            {
                c: aligned_iv.get(c, np.full(len(target_dates_np), np.nan, dtype=np.float64))
                for c in unique_codes
            },
            index=adj_close.index,
            dtype=float,
        )
    else:
        etf_iv_close = pd.DataFrame(
            np.nan, index=adj_close.index, columns=unique_codes, dtype=float
        )

    return MarketDataBundle(
        adj_close=adj_close,
        adj_high=adj_high,
        adj_low=adj_low,
        raw_open=raw_open,
        raw_close=raw_close,
        amount=amount,
        is_suspended=is_suspended,
        corporate_actions=corporate_actions,
        premium_rates=premium_rates,
        raw_high=raw_high,
        raw_low=raw_low,
        adj_open=adj_open,
        etf_share_change_pct=etf_share_change_pct,
        etf_iv_close=etf_iv_close,
    )


def splice_index_history(
    bundle: MarketDataBundle,
    db_path: str | Path,
    splice_map: dict[str, str],
    annual_fee_drag: float = 0.005,
    synthetic_cash_codes: dict[str, float] | None = None,
) -> MarketDataBundle:
    """口径 B：上市前使用底层指数（或固定收益代理）向后拼接补齐历史，仅用于长周期压力测试。

    约束：严格不修改 ETF 上市日及之后的任何真实行情；仅在首个有效 ETF 交易日之前，
    按指数日收益率扣除年化 annual_fee_drag (默认 0.5%/年) 向后倒推价格。
    """
    adj_close = bundle.adj_close.copy()
    adj_high = bundle.adj_high.copy()
    adj_low = bundle.adj_low.copy()
    adj_open = bundle.adj_open.copy() if bundle.adj_open is not None else bundle.adj_close.copy()
    raw_open = bundle.raw_open.copy()
    raw_close = bundle.raw_close.copy()
    amount = bundle.amount.copy()
    is_suspended = bundle.is_suspended.copy()

    daily_drag = annual_fee_drag / 252.0
    proxy_codes = sorted(set(splice_map.values()))

    proxy_close: dict[str, pd.Series] = {}
    if proxy_codes:
        resolved = Path(db_path)
        uri = f"file:{resolved.resolve()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            ph = ",".join("?" for _ in proxy_codes)
            df = pd.read_sql_query(
                f"""
                SELECT code, trade_date, adj_close
                FROM daily_bars
                WHERE code IN ({ph})
                ORDER BY trade_date ASC
                """,
                conn,
                params=proxy_codes,
            )
        finally:
            conn.close()
        if not df.empty:
            piv = df.pivot(index="trade_date", columns="code", values="adj_close").reindex(
                adj_close.index
            )
            for pc in proxy_codes:
                if pc in piv.columns:
                    proxy_close[pc] = piv[pc].astype(float)

    for etf_code, proxy_code in splice_map.items():
        if etf_code not in adj_close.columns or proxy_code not in proxy_close:
            continue
        ser = adj_close[etf_code]
        first_valid = ser.first_valid_index()
        if first_valid is None:
            continue
        first_pos = adj_close.index.get_loc(first_valid)
        if not isinstance(first_pos, int) or first_pos <= 0:
            continue

        p_ser = proxy_close[proxy_code]
        p_rets = p_ser.pct_change()
        cur_ac = float(adj_close[etf_code].iat[first_pos])
        cur_rc = float(raw_close[etf_code].iat[first_pos])
        for i in range(first_pos - 1, -1, -1):
            r_next = p_rets.iat[i + 1]
            if pd.isna(r_next) or not np.isfinite(r_next):
                break
            denom = 1.0 + (float(r_next) - daily_drag)
            if denom <= 0.05:
                break
            cur_ac = cur_ac / denom
            cur_rc = cur_rc / denom
            adj_close.iat[i, adj_close.columns.get_loc(etf_code)] = cur_ac
            adj_high.iat[i, adj_high.columns.get_loc(etf_code)] = cur_ac
            adj_low.iat[i, adj_low.columns.get_loc(etf_code)] = cur_ac
            adj_open.iat[i, adj_open.columns.get_loc(etf_code)] = cur_ac
            raw_open.iat[i, raw_open.columns.get_loc(etf_code)] = cur_rc
            raw_close.iat[i, raw_close.columns.get_loc(etf_code)] = cur_rc
            amount.iat[i, amount.columns.get_loc(etf_code)] = 1e8
            is_suspended.iat[i, is_suspended.columns.get_loc(etf_code)] = 0

    for etf_code, ann_yield in (synthetic_cash_codes or {}).items():
        if etf_code not in adj_close.columns:
            continue
        ser = adj_close[etf_code]
        first_valid = ser.first_valid_index()
        if first_valid is None:
            continue
        first_pos = adj_close.index.get_loc(first_valid)
        if not isinstance(first_pos, int) or first_pos <= 0:
            continue
        daily_y = float(ann_yield) / 252.0
        cur_ac = float(adj_close[etf_code].iat[first_pos])
        cur_rc = float(raw_close[etf_code].iat[first_pos])
        for i in range(first_pos - 1, -1, -1):
            cur_ac = cur_ac / (1.0 + daily_y)
            cur_rc = cur_rc / (1.0 + daily_y)
            adj_close.iat[i, adj_close.columns.get_loc(etf_code)] = cur_ac
            adj_high.iat[i, adj_high.columns.get_loc(etf_code)] = cur_ac
            adj_low.iat[i, adj_low.columns.get_loc(etf_code)] = cur_ac
            adj_open.iat[i, adj_open.columns.get_loc(etf_code)] = cur_ac
            raw_open.iat[i, raw_open.columns.get_loc(etf_code)] = cur_rc
            raw_close.iat[i, raw_close.columns.get_loc(etf_code)] = cur_rc
            amount.iat[i, amount.columns.get_loc(etf_code)] = 5e8
            is_suspended.iat[i, is_suspended.columns.get_loc(etf_code)] = 0

    return MarketDataBundle(
        adj_close=adj_close,
        adj_high=adj_high,
        adj_low=adj_low,
        raw_open=raw_open,
        raw_close=raw_close,
        amount=amount,
        is_suspended=is_suspended,
        corporate_actions=bundle.corporate_actions,
        premium_rates=bundle.premium_rates,
        raw_high=bundle.raw_high,
        raw_low=bundle.raw_low,
        adj_open=adj_open,
        etf_share_change_pct=bundle.etf_share_change_pct,
        etf_iv_close=bundle.etf_iv_close,
    )


DEFAULT_SPLICE_MAP: dict[str, str] = {
    "SH512100": "SH000852",  # 中证1000ETF <- 中证1000指数
    "SH511260": "SH511010",  # 十年国债ETF <- 国债ETF
}


def collect_all_pool_codes(cfg: object) -> list[str]:
    """Collect all unique ETF/index codes referenced across core, satellite, and named pools."""
    codes = list(cfg.all_required_codes())  # type: ignore[attr-defined]
    for plist in cfg.pools.values():  # type: ignore[attr-defined]
        codes.extend(plist)
    codes.extend(
        [
            cfg.core.cn_hs300_code,  # type: ignore[attr-defined]
            cfg.core.cn_dividend_code,  # type: ignore[attr-defined]
            cfg.core.overseas_code,  # type: ignore[attr-defined]
            cfg.core.overseas_extra_code,  # type: ignore[attr-defined]
            cfg.core.gold_code,  # type: ignore[attr-defined]
            cfg.core.bond_code,  # type: ignore[attr-defined]
            cfg.satellite.bond_etf_code,  # type: ignore[attr-defined]
        ]
    )
    return list(dict.fromkeys(c for c in codes if c))
