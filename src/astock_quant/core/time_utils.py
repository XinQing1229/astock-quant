from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    CN_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # pragma: no cover - fallback on stripped environments
    CN_TZ = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """Return current timezone-aware datetime in Asia/Shanghai (UTC+8)."""
    return datetime.now(CN_TZ)


def today_cn() -> date:
    """Return current calendar date in Asia/Shanghai (UTC+8)."""
    return now_cn().date()


def today_cn_str() -> str:
    """Return current YYYY-MM-DD string in Asia/Shanghai (UTC+8)."""
    return today_cn().isoformat()


def now_cn_iso() -> str:
    """Return current YYYY-MM-DD HH:MM:SS string in Asia/Shanghai (UTC+8)."""
    return now_cn().strftime("%Y-%m-%d %H:%M:%S")


def to_cn_datetime(dt: datetime) -> datetime:
    """Convert a naive or aware datetime into Asia/Shanghai timezone."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CN_TZ)
    return dt.astimezone(CN_TZ)
