"""Small helpers that shape data for the HTML pages."""

from __future__ import annotations

from datetime import datetime, timezone


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def when(value: str | None) -> str:
    """'15 Nov 14:05' in UTC, or a middle dot when there is no value."""
    moment = _parse(value)
    if not moment:
        return "·"
    return moment.astimezone(timezone.utc).strftime("%d %b %H:%M").lstrip("0")


def ago(value: str | None, now: datetime | None = None) -> str:
    moment = _parse(value)
    if not moment:
        return ""
    seconds = int(((now or datetime.now(timezone.utc)) - moment).total_seconds())
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} min ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} h ago"
    return f"{hours // 24} d ago"


def duration(start: str | None, end: str | None) -> str:
    first, last = _parse(start), _parse(end)
    if not first or not last:
        return "·"
    minutes = max(int((last - first).total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min"
    hours, rest = divmod(minutes, 60)
    return f"{hours} h {rest} min" if rest else f"{hours} h"


def occurrence_strip(events: list[dict], first_seen: str, last_seen: str, buckets: int = 32) -> list[int]:
    """How many matched lines fell into each slice of the incident's lifetime."""
    start, end = _parse(first_seen), _parse(last_seen)
    counts = [0] * buckets
    if not start or not end:
        return counts
    span = max((end - start).total_seconds(), 1)
    for event in events:
        if event.get("kind") != "incident":
            continue
        moment = _parse(event.get("created_at"))
        if not moment:
            continue
        index = int((moment - start).total_seconds() / span * (buckets - 1))
        counts[min(max(index, 0), buckets - 1)] += 1
    return counts
