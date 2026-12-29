"""Next fire time of a five-field cron schedule, in the server's local time."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Dict, Optional, Set

_MONTH_NAMES = {n: i for i, n in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
_DAY_NAMES = {n: i for i, n in enumerate("sun mon tue wed thu fri sat".split())}
# Long enough to reach the next 29 February from any date.
_SEARCH_DAYS = 366 * 8


def _parse_field(value: str, lo: int, hi: int, names: Dict[str, int]) -> Optional[Set[int]]:
    values: Set[int] = set()
    for part in value.lower().split(","):
        base, slash, step_text = part.partition("/")
        try:
            step = int(step_text) if slash else 1
            if base == "*":
                start, end = lo, hi
            else:
                first, dash, last = base.partition("-")
                if slash and not dash:
                    return None
                start = names[first] if first in names else int(first)
                end = (names[last] if last in names else int(last)) if dash else start
        except ValueError:
            return None
        if step < 1 or start < lo or end > hi or start > end:
            return None
        values.update(range(start, end + 1, step))
    return values


def next_run(schedule: Dict[str, str], now: Optional[datetime] = None) -> Optional[datetime]:
    """Return the next matching minute after ``now`` (naive local), or None.

    None means the fields cannot be parsed or can never match (30 February).
    """
    minutes = _parse_field(schedule["minute"], 0, 59, {})
    hours = _parse_field(schedule["hour"], 0, 23, {})
    days = _parse_field(schedule["day"], 1, 31, {})
    months = _parse_field(schedule["month"], 1, 12, _MONTH_NAMES)
    weekdays = _parse_field(schedule["weekday"], 0, 7, _DAY_NAMES)
    if None in (minutes, hours, days, months, weekdays):
        return None
    weekdays = {d % 7 for d in weekdays}
    # cron ORs day-of-month with day-of-week only when neither starts with "*".
    either_day = not schedule["day"].startswith("*") and not schedule["weekday"].startswith("*")

    start = (now or datetime.now()).replace(second=0, microsecond=0) + timedelta(minutes=1)
    for offset in range(_SEARCH_DAYS):
        day = start.date() + timedelta(days=offset)
        if day.month not in months:
            continue
        in_days = day.day in days
        in_weekdays = day.isoweekday() % 7 in weekdays
        if not ((in_days or in_weekdays) if either_day else (in_days and in_weekdays)):
            continue
        for hour in sorted(hours):
            for minute in sorted(minutes):
                candidate = datetime(day.year, day.month, day.day, hour, minute)
                if candidate >= start:
                    return candidate
    return None
