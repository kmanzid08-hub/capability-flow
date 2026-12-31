import re
from datetime import date

from app.core.partial_dates import partial_date_bounds


def consultancy_role(role: str, employment_type: str | None = None) -> bool:
    """Require a consulting appointment or an explicitly consulting role."""
    if (employment_type or "").strip().casefold() in {"consulting", "consultancy", "consultant"}:
        return True
    return bool(re.search(r"\b(?:consultant|consulting|consultancy)\b", role, re.I)) and not bool(
        re.search(r"\b(?:non[- ]|not (?:a )?|former )consult", role, re.I)
    )


def recorded_period(
    start: str | None, end: str | None, current: bool, today: date,
) -> tuple[date, date] | None:
    if not start or (not end and not current):
        return None
    try:
        # Conservative bound: latest possible start, earliest possible end.
        _, left = partial_date_bounds(start)
        right = min(partial_date_bounds(end)[0], today) if end else today
    except ValueError:
        return None
    return (left, right) if left < right else None


def union_days(periods: list[tuple[date, date]]) -> int:
    """Elapsed calendar days in the union; duplicate and overlapping rows count once."""
    if not periods:
        return 0
    ordered = sorted(periods)
    left, right = ordered[0]
    total = 0
    for start, end in ordered[1:]:
        if start <= right:
            right = max(right, end)
        else:
            total += (right - left).days
            left, right = start, end
    return total + (right - left).days
