from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("A timezone is required")
    return parsed.astimezone(timezone.utc)


def parse_date_range(interval: str | None) -> tuple[datetime | None, datetime | None]:
    if interval is None:
        return None, None
    if not interval.startswith("[") or not interval.endswith("]"):
        raise ValueError("Expected a date range in the form [start,end]")
    bounds = interval[1:-1].split(",")
    if len(bounds) != 2 or not any(bounds):
        raise ValueError("Expected at least one date range bound")
    start = _timestamp(bounds[0]) if bounds[0] else None
    end = _timestamp(bounds[1]) if bounds[1] else None
    if start and end and start > end:
        raise ValueError("Start date must not be after end date")
    return start, end


def filter_date_range(
    items: list[dict[str, Any]], field: str, interval: str | None
) -> list[dict[str, Any]]:
    start, end = parse_date_range(interval)
    if interval is None:
        return items
    result = []
    for item in items:
        value = item.get(field)
        if not isinstance(value, str):
            continue
        timestamp = _timestamp(value)
        if (start is None or timestamp >= start) and (end is None or timestamp <= end):
            result.append(item)
    return result
