"""Automated strategy bias audits: LookaheadAudit & WarmupSensitivityAudit.

Inspired by Freqtrade's `LookaheadAnalysis` and `RecursiveAnalysis`, works generically
across `astock_quant` factor/signal functions and `etf_quant` indicator functions.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field


class LookaheadViolation(BaseModel):
    check_date: str
    symbol: str
    column: str
    full_value: float | None = None
    cut_value: float | None = None
    abs_diff: float = 0.0


class LookaheadAuditReport(BaseModel):
    passed: bool = True
    checked_dates: list[str] = Field(default_factory=list)
    total_comparisons: int = 0
    violating_columns: list[str] = Field(default_factory=list)
    violations: list[LookaheadViolation] = Field(default_factory=list)


class WarmupDriftEntry(BaseModel):
    indicator: str
    warmup_days: int
    baseline_days: int
    value: float | None = None
    baseline_value: float | None = None
    rel_diff: float = 0.0
    converged: bool = True


class WarmupSensitivityReport(BaseModel):
    eval_date: str
    baseline_warmup_days: int
    rtol_warn: float = 1e-3
    all_converged: bool = True
    entries: list[WarmupDriftEntry] = Field(default_factory=list)


def _normalize_output_map(res: Any) -> dict[str, pd.DataFrame]:
    if isinstance(res, pd.DataFrame):
        return {"__panel__": res}
    if isinstance(res, dict):
        return {str(k): v for k, v in res.items() if isinstance(v, pd.DataFrame)}
    raise TypeError(f"compute_fn 必须返回 DataFrame 或 dict[str, DataFrame]，实际返回 {type(res).__name__}")


def _extract_row_at_date(df: pd.DataFrame, target_date: str) -> pd.Series | None:
    if df is None or df.empty:
        return None
    if "trade_date" in df.columns:
        matched = df.loc[df["trade_date"].astype(str) == target_date]
        if matched.empty:
            return None
        return matched.iloc[-1]
    idx_str = df.index.astype(str)
    if target_date in set(idx_str):
        row = df.loc[idx_str == target_date]
        return row.iloc[-1] if isinstance(row, pd.DataFrame) else row
    return None


def _to_finite_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def run_lookahead_audit(
    bars_by_code: dict[str, pd.DataFrame],
    compute_fn: Callable[[dict[str, pd.DataFrame]], dict[str, pd.DataFrame] | pd.DataFrame],
    check_dates: list[str],
    *,
    atol: float = 1e-9,
    columns: list[str] | None = None,
) -> LookaheadAuditReport:
    """Detect lookahead bias by comparing full-history outputs against strictly truncated inputs.

    For each `check_date`, all input bar DataFrames are truncated to `trade_date <= check_date`
    before re-running `compute_fn`. Any numeric column mismatch exceeding `atol` (or NaN mismatch)
    is reported with its exact column name and date.
    """
    full_map = _normalize_output_map(compute_fn(bars_by_code))
    violations: list[LookaheadViolation] = []
    violating_cols: set[str] = set()
    total_comparisons = 0

    for td in check_dates:
        td_str = str(td).strip()
        cut_input: dict[str, pd.DataFrame] = {}
        for code, df in bars_by_code.items():
            if df is None or df.empty:
                cut_input[code] = df.copy() if df is not None else pd.DataFrame()
            elif "trade_date" in df.columns:
                cut_input[code] = df.loc[df["trade_date"].astype(str) <= td_str].copy()
            else:
                cut_input[code] = df.loc[df.index.astype(str) <= td_str].copy()

        cut_map = _normalize_output_map(compute_fn(cut_input))
        for sym, full_df in full_map.items():
            cut_df = cut_map.get(sym)
            if cut_df is None:
                continue
            full_row = _extract_row_at_date(full_df, td_str)
            cut_row = _extract_row_at_date(cut_df, td_str)
            if full_row is None and cut_row is None:
                continue
            if full_row is None or cut_row is None:
                violating_cols.add("__row_presence__")
                violations.append(
                    LookaheadViolation(
                        check_date=td_str,
                        symbol=sym,
                        column="__row_presence__",
                        abs_diff=float("inf"),
                    )
                )
                continue

            eval_cols = columns if columns is not None else [
                c for c in full_row.index if c != "trade_date" and c in cut_row.index
            ]
            for col in eval_cols:
                fv = _to_finite_float(full_row[col])
                cv = _to_finite_float(cut_row[col])
                total_comparisons += 1
                if fv is None and cv is None:
                    continue
                if fv is None or cv is None:
                    violating_cols.add(str(col))
                    violations.append(
                        LookaheadViolation(
                            check_date=td_str,
                            symbol=sym,
                            column=str(col),
                            full_value=fv,
                            cut_value=cv,
                            abs_diff=float("inf"),
                        )
                    )
                    continue
                diff = abs(fv - cv)
                if diff > atol:
                    violating_cols.add(str(col))
                    violations.append(
                        LookaheadViolation(
                            check_date=td_str,
                            symbol=sym,
                            column=str(col),
                            full_value=fv,
                            cut_value=cv,
                            abs_diff=diff,
                        )
                    )

    return LookaheadAuditReport(
        passed=(len(violations) == 0),
        checked_dates=[str(d) for d in check_dates],
        total_comparisons=total_comparisons,
        violating_columns=sorted(violating_cols),
        violations=violations,
    )


def run_warmup_sensitivity_audit(
    bars_df: pd.DataFrame,
    compute_indicator_fn: Callable[[pd.DataFrame], pd.DataFrame],
    eval_date: str,
    *,
    warmup_windows: tuple[int, ...] = (60, 120, 250, 500),
    rtol_warn: float = 1e-3,
    columns: list[str] | None = None,
) -> WarmupSensitivityReport:
    """Measure recursive-indicator drift across different historical warmup lengths."""
    if bars_df.empty:
        return WarmupSensitivityReport(
            eval_date=str(eval_date),
            baseline_warmup_days=max(warmup_windows) if warmup_windows else 0,
            rtol_warn=rtol_warn,
            all_converged=True,
        )

    td_str = str(eval_date).strip()
    work = bars_df.copy()
    if "trade_date" in work.columns:
        work = work.loc[work["trade_date"].astype(str) <= td_str].sort_values("trade_date")
    else:
        work = work.loc[work.index.astype(str) <= td_str].sort_index()

    sorted_windows = sorted({max(1, int(w)) for w in warmup_windows})
    baseline_w = sorted_windows[-1]
    base_slice = work.tail(baseline_w).copy()
    base_out = compute_indicator_fn(base_slice)
    base_row = _extract_row_at_date(base_out, td_str)
    if base_row is None:
        return WarmupSensitivityReport(
            eval_date=td_str,
            baseline_warmup_days=baseline_w,
            rtol_warn=rtol_warn,
            all_converged=False,
        )

    eval_cols = columns if columns is not None else [
        c for c in base_row.index if c != "trade_date" and _to_finite_float(base_row[c]) is not None
    ]

    entries: list[WarmupDriftEntry] = []
    all_converged = True
    for w in sorted_windows[:-1]:
        sub_out = compute_indicator_fn(work.tail(w).copy())
        sub_row = _extract_row_at_date(sub_out, td_str)
        for col in eval_cols:
            bv = _to_finite_float(base_row[col])
            sv = _to_finite_float(sub_row[col]) if (sub_row is not None and col in sub_row.index) else None
            if bv is None:
                continue
            if sv is None:
                rel = float("inf")
                conv = False
            else:
                denom = max(abs(bv), 1e-12)
                rel = abs(sv - bv) / denom
                conv = rel <= rtol_warn
            if not conv:
                all_converged = False
            entries.append(
                WarmupDriftEntry(
                    indicator=str(col),
                    warmup_days=w,
                    baseline_days=baseline_w,
                    value=sv,
                    baseline_value=bv,
                    rel_diff=rel if math.isfinite(rel) else -1.0,
                    converged=conv,
                )
            )

    return WarmupSensitivityReport(
        eval_date=td_str,
        baseline_warmup_days=baseline_w,
        rtol_warn=rtol_warn,
        all_converged=all_converged,
        entries=entries,
    )
