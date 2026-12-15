from __future__ import annotations

from datetime import date
import math


def safe_float(value: object, default: float = 0.0) -> float:
    """Convert value to a finite float, falling back to `default` on None/NaN/Inf/error."""
    if value is None:
        return default
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def safe_bool(value: object) -> bool:
    """Convert value to bool while treating None/NaN as False."""
    if value is None:
        return False
    if isinstance(value, float) and math.isnan(value):
        return False
    return bool(value)


def parse_iso_date(raw: str | object) -> date | None:
    """Parse leading YYYY-MM-DD from string into datetime.date, or None on invalid input."""
    s = str(raw or "").strip()
    if len(s) < 10:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def round_to_tick(price: float, tick: float = 0.01, digits: int = 2) -> float:
    """Round price to nearest positive price tick with safe minimum floor."""
    eff_tick = tick if (math.isfinite(tick) and tick > 0.0) else 0.01
    return max(eff_tick, round(round(float(price) / eff_tick) * eff_tick, digits))


def pick_col(columns_or_df: object, candidates: tuple[str, ...]) -> str | None:
    """Return the first candidate column name present in a DataFrame or column sequence."""
    cols = getattr(columns_or_df, "columns", columns_or_df)
    col_set = set(cols)
    for c in candidates:
        if c in col_set:
            return c
    return None
