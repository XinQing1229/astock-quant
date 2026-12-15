"""Pre-open static trading info snapshot (`PreOpenInfo`) for 09:15-09:30 & catch-up guards.

Inspired by `jqdatasdk.get_preopen_infos`, builds a lightweight per-symbol baseline
before continuous auction opens so `pretrade_gate` and `etf_catchup_runner` can detect
ex-dividend gaps (even before EOD `corporate_actions` is synced), pre-open suspensions,
adjusted limit-up/down prices, and ETF reference IOPV/premium rates.
"""

from __future__ import annotations

import math
import threading
from typing import Mapping

import pandas as pd
from pydantic import BaseModel

from astock_quant.data.symbol import calc_limit_prices, default_limit_pct, normalize_code
from astock_quant.models import CorporateAction, RealtimeQuote, WatchlistItem

_DEFAULT_EX_DIV_GAP_THRESHOLD = 0.015


class PreOpenInfo(BaseModel):
    code: str
    trade_date: str
    is_suspended: bool = False
    is_ex_dividend: bool = False
    adj_factor: float = 1.0
    prev_close: float = 0.0
    high_limit: float = 0.0
    low_limit: float = 0.0
    ref_iopv: float | None = None
    ref_premium_rate: float | None = None


def build_preopen_info(
    item: WatchlistItem,
    trade_date: str,
    *,
    last_bar: Mapping[str, object] | pd.Series | None = None,
    quote: RealtimeQuote | None = None,
    ex_action: CorporateAction | None = None,
    ex_div_gap_threshold: float = _DEFAULT_EX_DIV_GAP_THRESHOLD,
) -> PreOpenInfo:
    """Build a single-symbol pre-open static snapshot from history tail, live pre-open quote, and CA."""
    norm_code = normalize_code(item.code)
    td_str = str(trade_date).strip()

    last_raw_close = 0.0
    last_adj_close = 0.0
    last_adj_factor = 1.0
    if last_bar is not None:
        try:
            last_raw_close = float(last_bar.get("raw_close", 0.0) or 0.0)
        except (TypeError, ValueError):
            last_raw_close = 0.0
        try:
            last_adj_close = float(last_bar.get("adj_close", 0.0) or 0.0)
        except (TypeError, ValueError):
            last_adj_close = 0.0
        try:
            af = float(last_bar.get("adj_factor", 1.0) or 1.0)
            if math.isfinite(af) and af > 0.0:
                last_adj_factor = af
        except (TypeError, ValueError):
            last_adj_factor = 1.0

    quote_prev_close = float(getattr(quote, "prev_close", 0.0) or 0.0) if quote is not None else 0.0
    prev_close = quote_prev_close if quote_prev_close > 0.0 else last_raw_close

    is_ex_div = ex_action is not None
    adj_factor = last_adj_factor
    if (
        last_raw_close > 0.0
        and quote_prev_close > 0.0
        and abs(quote_prev_close - last_raw_close) / last_raw_close > ex_div_gap_threshold
    ):
        is_ex_div = True
        if last_adj_close > 0.0:
            candidate = last_adj_close / quote_prev_close
            if math.isfinite(candidate) and candidate > 0.0:
                adj_factor = candidate
    elif is_ex_div and ex_action is not None and last_raw_close > 0.0:
        cash_div = max(0.0, float(getattr(ex_action, "cash_dividend_per_share", 0.0) or 0.0))
        bonus = max(0.0, float(getattr(ex_action, "bonus_shares_ratio", 0.0) or 0.0))
        denom = 1.0 + bonus
        if denom > 0.0 and quote_prev_close <= 0.0:
            theo_prev = max(0.0, (last_raw_close - cash_div) / denom)
            if theo_prev > 0.0:
                prev_close = round(theo_prev, 4)
                if last_adj_close > 0.0:
                    adj_factor = last_adj_close / prev_close

    limit_pct = float(item.limit_pct) if float(getattr(item, "limit_pct", 0.0) or 0.0) > 0.0 else default_limit_pct(norm_code, item.asset_type, item.name)
    if prev_close > 0.0:
        high_limit, low_limit = calc_limit_prices(prev_close, limit_pct, asset_type=item.asset_type)
    else:
        high_limit, low_limit = 0.0, 0.0

    is_suspended = bool(getattr(quote, "is_suspended", False)) if quote is not None else False
    ref_iopv = getattr(quote, "iopv", None) if quote is not None else None
    ref_premium = getattr(quote, "premium_rate", None) if quote is not None else None

    return PreOpenInfo(
        code=norm_code,
        trade_date=td_str,
        is_suspended=is_suspended,
        is_ex_dividend=is_ex_div,
        adj_factor=adj_factor,
        prev_close=prev_close,
        high_limit=high_limit,
        low_limit=low_limit,
        ref_iopv=float(ref_iopv) if ref_iopv is not None else None,
        ref_premium_rate=float(ref_premium) if ref_premium is not None else None,
    )


class PreOpenSnapshotStore:
    """Thread-safe in-memory daily cache of `PreOpenInfo` keyed by `(trade_date, code)`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshots: dict[str, dict[str, PreOpenInfo]] = {}

    def put_batch(self, trade_date: str, infos: list[PreOpenInfo]) -> int:
        td = str(trade_date).strip()
        with self._lock:
            bucket = self._snapshots.setdefault(td, {})
            for info in infos:
                bucket[normalize_code(info.code)] = info
            return len(infos)

    def get(self, trade_date: str, code: str) -> PreOpenInfo | None:
        td = str(trade_date).strip()
        norm = normalize_code(code)
        with self._lock:
            return self._snapshots.get(td, {}).get(norm)

    def get_all(self, trade_date: str) -> dict[str, PreOpenInfo]:
        td = str(trade_date).strip()
        with self._lock:
            return dict(self._snapshots.get(td, {}))

    def clear(self, trade_date: str | None = None) -> None:
        with self._lock:
            if trade_date is None:
                self._snapshots.clear()
            else:
                self._snapshots.pop(str(trade_date).strip(), None)
