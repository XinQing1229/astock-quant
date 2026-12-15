from __future__ import annotations

import pandas as pd

from astock_quant.models import DailyBar


def _is_consistent_cross_source_rescale(
    cached_tail: pd.DataFrame,
    fetched_bars: list[DailyBar],
) -> bool:
    """Return True when fetched_bars comes from a different source with a constant adj_factor scale offset."""
    if cached_tail.empty or not fetched_bars or "source" not in cached_tail.columns:
        return False
    cached_sources = {
        str(s).strip().lower()
        for s in cached_tail["source"].tolist()
        if pd.notna(s) and str(s).strip()
    }
    fetched_sources = {
        str(b.source).strip().lower()
        for b in fetched_bars
        if b.source and str(b.source).strip()
    }
    if not cached_sources or not fetched_sources or cached_sources == fetched_sources:
        return False

    cached_rows = {
        str(row["trade_date"]): (float(row["raw_close"]), float(row["adj_factor"]))
        for row in cached_tail.to_dict(orient="records")
    }
    ratios: list[float] = []
    for bar in fetched_bars:
        pair = cached_rows.get(bar.trade_date)
        if pair is None:
            continue
        c_rc, c_af = pair
        if c_rc <= 0.0 or c_af <= 0.0 or bar.raw_close <= 0.0 or bar.adj_factor <= 0.0:
            return False
        if c_af > 1.01 and abs(bar.adj_factor - 1.0) < 1e-6:
            return False
        if abs(bar.raw_close - c_rc) / c_rc > 0.01:
            return False
        ratios.append(bar.adj_factor / c_af)

    if len(ratios) < 2:
        return False
    min_r, max_r = min(ratios), max(ratios)
    if min_r <= 0.0 or (max_r / min_r) > 1.01:
        return False

    fetched_afs = [
        float(b.adj_factor)
        for b in sorted(fetched_bars, key=lambda b: b.trade_date)
        if b.adj_factor > 0.0
    ]
    if not fetched_afs or (min(fetched_afs) / max(fetched_afs)) < 0.80:
        return False
    return True


def _has_pathological_adj_drop(
    cached_tail: pd.DataFrame,
    fetched_bars: list[DailyBar],
    known_ca_dates: set[str] | None = None,
    *,
    allow_cross_source_rescale: bool = True,
) -> bool:
    """Detect dirty adj_factor collapse (>50% drop or reset to 1.0 after >1.01) without CA (D0-4)."""
    if cached_tail.empty or not fetched_bars:
        return False
    if allow_cross_source_rescale and _is_consistent_cross_source_rescale(cached_tail, fetched_bars):
        return False
    ca_dates = known_ca_dates or set()
    last_cached = cached_tail.iloc[-1]
    last_cached_dt = str(last_cached["trade_date"])
    last_cached_af = float(last_cached["adj_factor"])
    cached_map = dict(zip(cached_tail["trade_date"].astype(str), cached_tail["adj_factor"].astype(float)))

    for bar in sorted(fetched_bars, key=lambda b: b.trade_date):
        ref_af = cached_map.get(bar.trade_date)
        if ref_af is None and bar.trade_date > last_cached_dt:
            ref_af = last_cached_af
        if ref_af is None or ref_af <= 0.0:
            continue
        if ref_af > 1.01 and abs(bar.adj_factor - 1.0) < 1e-6:
            return True
        if (bar.adj_factor / ref_af) < 0.50 and bar.trade_date not in ca_dates:
            return True
    return False


def _has_adjustment_drift(
    cached_tail: pd.DataFrame,
    fetched_bars: list[DailyBar],
    drift_threshold: float = 0.001,
) -> bool:
    """Compare overlapping tail bars (up to last 5) to detect ex-dividend/split or source drift > 0.1%."""
    if cached_tail.empty or not fetched_bars:
        return False

    fetched_map = {b.trade_date: b for b in fetched_bars}
    for row in cached_tail.to_dict(orient="records"):
        td = str(row["trade_date"])
        fresh = fetched_map.get(td)
        if fresh is None:
            continue

        old_af = float(row["adj_factor"])
        old_rc = float(row["raw_close"])
        old_ac = float(row["adj_close"])

        if old_af > 0 and abs(fresh.adj_factor - old_af) / old_af > drift_threshold:
            return True
        if old_rc > 0 and abs(fresh.raw_close - old_rc) / old_rc > drift_threshold:
            return True
        if old_ac > 0 and abs(fresh.adj_close - old_ac) / old_ac > drift_threshold:
            return True
    return False
