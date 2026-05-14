"""
Client-side hour-level filtering to work around IRIS API's day-only date params.
Logic ported from iris-tools: iris_cases_dashboard.php + src/cases.php.
"""

import re
from datetime import date, datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from dateutil.parser import parse as dateutil_parse


def parse_user_datetime(value: str, tz: ZoneInfo) -> datetime:
    """Parse ISO datetime or YYYY-MM-DD, localize to user's timezone."""
    value = value.strip()
    # Try full datetime formats first
    for fmt in (
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=tz)
        except ValueError:
            pass
    # Date-only → start of day in user timezone
    try:
        d = date.fromisoformat(value)
        return datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=tz)
    except ValueError:
        pass
    raise ValueError(f"Cannot parse datetime: {value!r}")


def api_date_range(start: datetime, end: datetime) -> tuple[str, str]:
    """
    Expand a local datetime range to full UTC day strings for the IRIS API.
    The API accepts YYYY-MM-DD only; we expand so no edge-hour cases are missed.
    """
    start_utc = start.astimezone(timezone.utc)
    end_utc = end.astimezone(timezone.utc)
    return start_utc.date().isoformat(), end_utc.date().isoformat()


def case_epoch_range(case: dict) -> tuple[float, float]:
    """
    Extract the open-time epoch range for a case.
    Mirrors map_case_row() in iris-tools src/cases.php.
    Returns (start_epoch, end_epoch); date-only fields span the full UTC day.
    """
    # Full datetime fields (highest precision)
    for field in ("initial_date", "case_open_date", "creation_date", "opened_at"):
        val = case.get(field)
        if val:
            dt = _parse_api_datetime(val)
            if dt is not None:
                ts = dt.timestamp()
                return ts, ts

    # Date-or-datetime fallback fields
    for field in ("open_date", "date"):
        val = case.get(field)
        if not val:
            continue
        val = str(val).strip()
        if re.match(r"^\d{4}-\d{2}-\d{2}$", val):
            d = date.fromisoformat(val)
            start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp()
            return start, start + 86399.0
        dt = _parse_api_datetime(val)
        if dt is not None:
            ts = dt.timestamp()
            return ts, ts

    # No date info: include in results (don't silently drop undated cases)
    return 0.0, float("inf")


def filter_cases_by_epoch(
    cases: list[dict],
    start: datetime,
    end: datetime,
) -> list[dict]:
    """Filter cases by overlap with [start, end] (hour-precise)."""
    start_epoch = start.astimezone(timezone.utc).timestamp()
    end_epoch = end.astimezone(timezone.utc).timestamp()
    result = []
    for case in cases:
        case_start, case_end = case_epoch_range(case)
        if case_end >= start_epoch and case_start <= end_epoch:
            result.append(case)
    return result


def _parse_api_datetime(val: str) -> Optional[datetime]:
    try:
        dt = dateutil_parse(str(val).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None
