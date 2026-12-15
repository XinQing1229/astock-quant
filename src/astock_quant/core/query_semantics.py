"""Stateless read-only bar & fundamental query semantics shared across modules.

Pure functions with zero database or service state so both `astock_quant` and the
isolated `etf_quant` package can enforce identical causal truncation (`as_of_date`),
mutually exclusive window arguments (`start_date` vs `count`), paused-bar semantics,
and optional point-in-time forward-adjusted (`fq_ref_date`) views without coupling
`etf_quant` to `astock_quant.data`.
"""

from __future__ import annotations

import math
from typing import Literal

import numpy as np
import pandas as pd

FillPausedMode = Literal["raw", "ffill", "nan"]

_PRICE_COLS = (
    "raw_open",
    "raw_high",
    "raw_low",
    "raw_close",
    "adj_open",
    "adj_high",
    "adj_low",
    "adj_close",
)
_ADJ_PRICE_COLS = ("adj_open", "adj_high", "adj_low", "adj_close")
_VOLUME_COLS = ("volume", "amount", "turnover_rate")


def validate_window_args(
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    count: int | None = None,
    as_of_date: str | None = None,
) -> tuple[str | None, str | None, int | None]:
    """Validate mutually exclusive `start_date`/`count` and resolve causal upper bound.

    Returns `(norm_start, eff_end, norm_count)` where `eff_end` never exceeds `as_of_date`.
    """
    s = str(start_date).strip() if start_date else None
    e = str(end_date).strip() if end_date else None
    a = str(as_of_date).strip() if as_of_date else None

    if s is not None and count is not None:
        raise ValueError("start_date 与 count 参数互斥，不可同时传入")

    norm_count: int | None = None
    if count is not None:
        norm_count = int(count)
        if norm_count <= 0:
            raise ValueError(f"count 必须为正整数，当前为 {count}")

    if e is not None and a is not None:
        eff_end: str | None = min(e, a)
    else:
        eff_end = a if a is not None else e

    if s is not None and eff_end is not None and s > eff_end:
        raise ValueError(f"start_date ({s}) 不能晚于有效截止日 ({eff_end})")

    return s, eff_end, norm_count


def validate_fundamental_date_args(
    *,
    watch_date: str | None = None,
    report_date: str | None = None,
) -> Literal["watch_date", "report_date"]:
    """Validate strict mutual exclusion between PIT `watch_date` and `report_date`."""
    has_watch = bool(watch_date and str(watch_date).strip())
    has_report = bool(report_date and str(report_date).strip())
    if has_watch and has_report:
        raise ValueError("watch_date 与 report_date 严格互斥，不可同时传入")
    if not has_watch and not has_report:
        raise ValueError("必须提供 watch_date 或 report_date 之一")
    return "watch_date" if has_watch else "report_date"


def _detect_paused_mask(df: pd.DataFrame) -> pd.Series:
    if df.empty:
        return pd.Series(dtype=bool, index=df.index)
    if "is_suspended" in df.columns:
        mask = df["is_suspended"].fillna(False).astype(bool)
    else:
        mask = pd.Series(False, index=df.index, dtype=bool)
    if {"volume", "raw_high", "raw_low"}.issubset(df.columns):
        vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        high = pd.to_numeric(df["raw_high"], errors="coerce")
        low = pd.to_numeric(df["raw_low"], errors="coerce")
        inferred = (vol <= 0.0) & (high == low)
        mask = mask | inferred.fillna(False)
    return mask


def apply_fq_ref_date_view(df: pd.DataFrame, fq_ref_date: str) -> pd.DataFrame:
    """Return a read-only copy scaled to forward-adjusted prices anchored at `fq_ref_date`.

    Underlying storage keeps immutable backward-adjusted prices (`adj_price = raw_price * adj_factor`).
    Dividing `adj_*` by the latest valid `adj_factor` on or before `fq_ref_date` yields a
    point-in-time forward-adjusted view without mutating stored bars.
    """
    if df.empty or "adj_factor" not in df.columns or "trade_date" not in df.columns:
        return df.copy(deep=True)

    out = df.copy(deep=True)
    ref_str = str(fq_ref_date).strip()
    eligible = out.loc[out["trade_date"].astype(str) <= ref_str, "adj_factor"]
    eligible = pd.to_numeric(eligible, errors="coerce").dropna()
    eligible = eligible[eligible > 0.0]
    if eligible.empty:
        return out

    ref_factor = float(eligible.iloc[-1])
    if not (math.isfinite(ref_factor) and ref_factor > 0.0):
        return out

    inv = 1.0 / ref_factor
    for col in _ADJ_PRICE_COLS:
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce") * inv
    return out


def apply_bar_query_semantics(
    df: pd.DataFrame,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
    count: int | None = None,
    as_of_date: str | None = None,
    skip_paused: bool = False,
    fill_paused: FillPausedMode = "raw",
    fq_ref_date: str | None = None,
) -> pd.DataFrame:
    """Apply causal truncation, paused-bar semantics, tail count, and optional `fq_ref_date` view."""
    if fill_paused not in ("raw", "ffill", "nan"):
        raise ValueError(f"不支持的 fill_paused 模式: {fill_paused!r}")

    norm_start, eff_end, norm_count = validate_window_args(
        start_date=start_date,
        end_date=end_date,
        count=count,
        as_of_date=as_of_date,
    )

    if df is None or df.empty:
        return pd.DataFrame(columns=df.columns) if df is not None else pd.DataFrame()

    out = df.copy(deep=True)
    if "trade_date" in out.columns:
        td = out["trade_date"].astype(str)
        if norm_start is not None:
            out = out.loc[td >= norm_start]
            td = out["trade_date"].astype(str)
        if eff_end is not None:
            out = out.loc[td <= eff_end]
        out = out.sort_values("trade_date", ascending=True)

    if out.empty:
        return out.reset_index(drop=True)

    paused_mask = _detect_paused_mask(out)
    if skip_paused:
        out = out.loc[~paused_mask].copy()
    elif fill_paused == "nan" and paused_mask.any():
        for col in (*_PRICE_COLS, *_VOLUME_COLS):
            if col in out.columns:
                out.loc[paused_mask, col] = np.nan
    elif fill_paused == "ffill" and paused_mask.any():
        for col in _PRICE_COLS:
            if col in out.columns:
                out.loc[paused_mask, col] = np.nan
                out[col] = out[col].ffill()
        for col in _VOLUME_COLS:
            if col in out.columns:
                out.loc[paused_mask, col] = 0.0

    if norm_count is not None and len(out) > norm_count:
        out = out.tail(norm_count).copy()

    if fq_ref_date:
        out = apply_fq_ref_date_view(out, fq_ref_date)

    return out.reset_index(drop=True)
