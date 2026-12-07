"""Timestamp formatting at the X HTTP boundary."""

from __future__ import annotations

from datetime import datetime, timezone

from vessel.types import aware


def event_time(identity: str) -> datetime:
    """Decode the UTC timestamp carried by an X event snowflake."""
    return datetime.fromtimestamp(((int(identity) >> 22) + 1288834974657) / 1000, timezone.utc)


def query_time(value: datetime | str) -> str:
    """Convert an aware timestamp to UTC, flooring to a whole second for X."""
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    return aware(parsed).astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
