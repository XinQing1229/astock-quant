from __future__ import annotations

from astock_quant.models import AssetType

# A-share empirical U-shaped cumulative intraday volume fraction curves (09:30-11:30 & 13:00-15:00).
# Lunch break 11:30-13:00 remains flat.
_STOCK_VOLUME_CURVE_POINTS: list[tuple[int, float]] = [
    (9 * 3600 + 30 * 60, 0.00),   # 09:30
    (10 * 3600 + 0 * 60, 0.22),   # 10:00
    (10 * 3600 + 30 * 60, 0.36),  # 10:30
    (11 * 3600 + 0 * 60, 0.46),   # 11:00
    (11 * 3600 + 30 * 60, 0.55),  # 11:30
    (13 * 3600 + 0 * 60, 0.55),   # 13:00 (lunch break flat)
    (13 * 3600 + 30 * 60, 0.64),  # 13:30
    (14 * 3600 + 0 * 60, 0.73),   # 14:00
    (14 * 3600 + 30 * 60, 0.83),  # 14:30
    (14 * 3600 + 45 * 60, 0.90),  # 14:45
    (15 * 3600 + 0 * 60, 1.00),   # 15:00
]

# ETFs trade heavier into the close and lighter at the morning open than individual stocks.
_ETF_VOLUME_CURVE_POINTS: list[tuple[int, float]] = [
    (9 * 3600 + 30 * 60, 0.00),   # 09:30
    (10 * 3600 + 0 * 60, 0.19),   # 10:00
    (10 * 3600 + 30 * 60, 0.32),  # 10:30
    (11 * 3600 + 0 * 60, 0.42),   # 11:00
    (11 * 3600 + 30 * 60, 0.50),  # 11:30
    (13 * 3600 + 0 * 60, 0.50),   # 13:00 (lunch break flat)
    (13 * 3600 + 30 * 60, 0.60),  # 13:30
    (14 * 3600 + 0 * 60, 0.69),   # 14:00
    (14 * 3600 + 30 * 60, 0.79),  # 14:30
    (14 * 3600 + 45 * 60, 0.87),  # 14:45
    (15 * 3600 + 0 * 60, 1.00),   # 15:00
]

_VOLUME_CURVE_POINTS = _STOCK_VOLUME_CURVE_POINTS

_OPEN_SEC = 9 * 3600 + 30 * 60
_PRECLOSE_SEC = 14 * 3600 + 30 * 60
_CLOSE_SEC = 15 * 3600 + 0 * 60
_MAX_VOLUME_SCALE = 5.0


def _parse_time_to_seconds(quote_time: str) -> int | None:
    s = (quote_time or "").strip()
    if not s:
        return None
    parts = s.split(":")
    try:
        if len(parts) == 2:
            hh, mm, ss = int(parts[0]), int(parts[1]), 0
        elif len(parts) == 3:
            hh, mm, ss = int(parts[0]), int(parts[1]), int(parts[2])
        else:
            return None
    except ValueError:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    return hh * 3600 + mm * 60 + ss


def default_volume_curve(asset_type: AssetType | None = None) -> list[tuple[int, float]]:
    if asset_type == AssetType.ETF:
        return list(_ETF_VOLUME_CURVE_POINTS)
    return list(_STOCK_VOLUME_CURVE_POINTS)


def _interpolate_curve_fraction(sec: int, curve_points: list[tuple[int, float]]) -> float:
    cum_frac = 1.0
    for idx in range(len(curve_points) - 1):
        t0, f0 = curve_points[idx]
        t1, f1 = curve_points[idx + 1]
        if t0 <= sec <= t1:
            if t1 == t0:
                cum_frac = f1
            else:
                ratio = (sec - t0) / (t1 - t0)
                cum_frac = f0 + (f1 - f0) * ratio
            break
    return cum_frac


def estimate_intraday_volume_scale(
    quote_time: str,
    asset_type: AssetType | None = None,
    custom_curve: list[tuple[int, float]] | None = None,
) -> tuple[float, bool]:
    """Estimate full-day volume scaling factor from asset-specific U-shaped intraday curves.

    Returns:
        (scale_factor, is_intraday_preview):
        - scale_factor: multiplier in [1.0, 5.0] to project intraday cumulative volume to full day.
        - is_intraday_preview: True if 09:30:00 <= quote_time < 14:30:00, else False.
    """
    sec = _parse_time_to_seconds(quote_time)
    if sec is None or sec < _OPEN_SEC or sec >= _CLOSE_SEC:
        return 1.0, False

    is_intraday_preview = _OPEN_SEC <= sec < _PRECLOSE_SEC
    points = custom_curve if custom_curve else default_volume_curve(asset_type)
    cum_frac = _interpolate_curve_fraction(sec, points)

    if cum_frac <= 0.0:
        return _MAX_VOLUME_SCALE, is_intraday_preview

    scale = min(_MAX_VOLUME_SCALE, max(1.0, 1.0 / cum_frac))
    return round(scale, 4), is_intraday_preview
