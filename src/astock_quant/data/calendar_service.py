"""Multi-process safe read-only trading calendar service backed by SQLite + bisect.

Maintains a sorted tuple of open trading dates in memory for O(log N) lookup
(`is_trade_day`, `get_previous_trade_date`, `get_next_trade_date`, `offset_trade_date`,
`get_trade_days`) while automatically invalidating on cross-process SQLite writes via
`PRAGMA data_version` and table fingerprint checks.
"""

from __future__ import annotations

import bisect
import threading
from typing import TYPE_CHECKING

from astock_quant.core.query_semantics import validate_window_args

if TYPE_CHECKING:
    from astock_quant.storage.db import QuantDB


class TradingCalendarService:
    """Thread-safe & multi-process safe trading calendar service using bisect."""

    def __init__(self, db: QuantDB) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._dates: tuple[str, ...] = ()
        self._date_set: frozenset[str] = frozenset()
        self._fingerprint: tuple[int, str, int] | None = None

    def _read_fingerprint(self) -> tuple[int, str, int]:
        fn = getattr(self._db, "get_trading_calendar_fingerprint", None)
        if fn is not None:
            return fn()
        latest = self._db.get_latest_trading_date() or ""
        dates = self._db.list_trading_dates()
        return (len(dates), latest, 0)

    def _ensure_fresh(self) -> tuple[tuple[str, ...], frozenset[str]]:
        fp = self._read_fingerprint()
        with self._lock:
            if self._fingerprint == fp:
                return self._dates, self._date_set
            loaded = tuple(self._db.list_trading_dates())
            self._dates = loaded
            self._date_set = frozenset(loaded)
            self._fingerprint = fp
            return self._dates, self._date_set

    def refresh(self) -> int:
        """Force reload trading calendar from SQLite and return open trading day count."""
        fp = self._read_fingerprint()
        loaded = tuple(self._db.list_trading_dates())
        with self._lock:
            self._dates = loaded
            self._date_set = frozenset(loaded)
            self._fingerprint = fp
            return len(self._dates)

    def is_trade_day(self, d: str) -> bool:
        dates, date_set = self._ensure_fresh()
        if not dates:
            return False
        return str(d).strip() in date_set

    def get_latest_trade_date(self) -> str | None:
        dates, _ = self._ensure_fresh()
        return dates[-1] if dates else None

    def get_previous_trade_date(self, d: str, *, inclusive: bool = True) -> str | None:
        dates, _ = self._ensure_fresh()
        if not dates:
            return None
        target = str(d).strip()
        idx = bisect.bisect_right(dates, target) - 1 if inclusive else bisect.bisect_left(dates, target) - 1
        return dates[idx] if 0 <= idx < len(dates) else None

    def get_next_trade_date(self, d: str, *, inclusive: bool = False) -> str | None:
        dates, _ = self._ensure_fresh()
        if not dates:
            return None
        target = str(d).strip()
        idx = bisect.bisect_left(dates, target) if inclusive else bisect.bisect_right(dates, target)
        return dates[idx] if 0 <= idx < len(dates) else None

    def offset_trade_date(self, d: str, n: int) -> str | None:
        """Shift `d` forward (`n > 0`) or backward (`n < 0`) by `|n|` trading days.

        - If `n == 0`: returns `d` if it is a trade day, else the nearest previous trade day.
        - If `n > 0`: returns the n-th trading day strictly after `d` (clamping to None if out of range).
        - If `n < 0`: returns the |n|-th trading day strictly before `d` (clamping to None if out of range).
        """
        dates, _ = self._ensure_fresh()
        if not dates:
            return None
        target = str(d).strip()
        step = int(n)
        if step == 0:
            return self.get_previous_trade_date(target, inclusive=True)
        if step > 0:
            pos = bisect.bisect_right(dates, target) + step - 1
            return dates[pos] if 0 <= pos < len(dates) else None
        pos = bisect.bisect_left(dates, target) + step
        return dates[pos] if 0 <= pos < len(dates) else None

    def get_trade_days(
        self,
        *,
        start_date: str | None = None,
        end_date: str | None = None,
        count: int | None = None,
    ) -> list[str]:
        """Return open trading dates in ascending order with strict `start_date`/`count` exclusion."""
        norm_start, norm_end, norm_count = validate_window_args(
            start_date=start_date,
            end_date=end_date,
            count=count,
        )
        dates, _ = self._ensure_fresh()
        if not dates:
            return []

        hi = bisect.bisect_right(dates, norm_end) if norm_end is not None else len(dates)
        if norm_count is not None:
            lo = max(0, hi - norm_count)
            return list(dates[lo:hi])

        lo = bisect.bisect_left(dates, norm_start) if norm_start is not None else 0
        if lo >= hi:
            return []
        return list(dates[lo:hi])
