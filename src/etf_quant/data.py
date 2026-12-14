"""只读 SQLite 数据装载层与 PIT 上市过滤。

本模块对 `data/quant.db` 严格保持只读访问，不修改主数据库任何表。
同时支持通过纯内存 DataFrame 构造 `MarketDataBundle`，便于单元测试与离线研究。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import sqlite3

import numpy as np
import pandas as pd


@dataclass(frozen=True)
class CorporateActionEvent:
    code: str
    ex_date: str
    cash_dividend_per_share: float = 0.0
    bonus_shares_ratio: float = 0.0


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

    def __post_init__(self) -> None:
        self.dates: list[str] = [str(d) for d in self.adj_close.index.tolist()]
        self.codes: list[str] = list(self.adj_close.columns)
        # Precompute cumulative valid bar counts per symbol for O(1) PIT listing checks
        valid_mask = self.adj_close.notna() & (self.adj_close > 0)
        self._cum_valid_bars: pd.DataFrame = valid_mask.cumsum()

    def is_eligible_pit(
        self,
        date_idx: int,
        code: str,
        min_listing_days: int = 60,
    ) -> bool:
        """严格 PIT 校验：截至 date_idx 当日，标的须已上市满 min_listing_days 且当日有效未停牌。"""
        if code not in self.adj_close.columns:
            return False
        if date_idx < 0 or date_idx >= len(self.dates):
            return False
        price = self.adj_close.iat[date_idx, self.adj_close.columns.get_loc(code)]
        if pd.isna(price) or float(price) <= 0.0:
            return False
        col_i = self.is_suspended.columns.get_loc(code)
        susp = self.is_suspended.iat[date_idx, col_i]
        if not pd.isna(susp) and int(susp) != 0:
            return False
        cum_bars = int(self._cum_valid_bars.iat[date_idx, self._cum_valid_bars.columns.get_loc(code)])
        return cum_bars >= min_listing_days

    def latest_premium_rate(self, trade_date: str, code: str) -> float | None:
        if self.premium_rates.empty or code not in self.premium_rates.columns:
            return None
        if trade_date not in self.premium_rates.index:
            return None
        val = self.premium_rates.at[trade_date, code]
        if pd.isna(val):
            return None
        return float(val)


def load_etf_data_from_sqlite(
    db_path: str | Path,
    codes: list[str],
    start_date: str | None = None,
    end_date: str | None = None,
    warmup_calendar_days: int = 420,
) -> MarketDataBundle:
    """只读加载指定 ETF 池的复权/未复权日线、除权除息与盘中 IOPV 溢价率。"""
    resolved = Path(db_path)
    if not resolved.exists():
        raise FileNotFoundError(f"SQLite database not found: {resolved}")

    unique_codes = list(dict.fromkeys(codes))
    if not unique_codes:
        raise ValueError("codes must not be empty")

    # Fetch extra warmup bars before start_date so indicators (60d/252d) are ready on day 1
    query_start: str | None = None
    if start_date:
        ts = pd.Timestamp(start_date) - pd.Timedelta(days=warmup_calendar_days)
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
        if end_date:
            where_clauses.append("trade_date <= ?")
            params.append(end_date)
        where_sql = " AND ".join(where_clauses)

        bars_df = pd.read_sql_query(
            f"""
            SELECT code, trade_date, raw_open, raw_close, adj_high, adj_low, adj_close,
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

        # Corporate actions (cash dividends & splits) for realistic raw-price share accounting
        ca_df = pd.read_sql_query(
            f"""
            SELECT code, ex_date,
                   COALESCE(cash_dividend_per_share, 0.0) AS cash_dividend_per_share,
                   COALESCE(bonus_shares_ratio, 0.0) AS bonus_shares_ratio
            FROM corporate_actions
            WHERE code IN ({placeholders})
            ORDER BY ex_date ASC
            """,
            conn,
            params=list(unique_codes),
        )

        # Latest daily intraday IOPV premium rate per (trade_date, code) if available
        prem_df = pd.read_sql_query(
            f"""
            SELECT code, trade_date, premium_rate
            FROM (
                SELECT code, trade_date, premium_rate,
                       ROW_NUMBER() OVER (PARTITION BY code, trade_date ORDER BY quote_time DESC, created_at DESC) AS rn
                FROM intraday_snapshots
                WHERE code IN ({placeholders}) AND premium_rate IS NOT NULL
            )
            WHERE rn = 1
            """,
            conn,
            params=list(unique_codes),
        )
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
    raw_open = _pivot("raw_open")
    raw_close = _pivot("raw_close")
    amount = _pivot("amount", fill_value=0.0)
    is_suspended = _pivot("is_suspended", fill_value=0.0).astype(int)

    # Fallback: if adj_high/adj_low are missing on some rows, approximate safely with adj_close
    adj_high = adj_high.combine_first(adj_close)
    adj_low = adj_low.combine_first(adj_close)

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
        premium_rates = (
            prem_df.pivot(index="trade_date", columns="code", values="premium_rate")
            .reindex(index=adj_close.index, columns=unique_codes)
            .astype(float)
        )
    else:
        premium_rates = pd.DataFrame(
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
    )
