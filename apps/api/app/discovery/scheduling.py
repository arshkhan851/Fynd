"""Pure frequency and due-time calculations for discovery scheduling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final

FREQUENCY_INTERVALS: Final = MappingProxyType(
    {
        "hourly": timedelta(hours=1),
        "daily": timedelta(hours=24),
        "weekly": timedelta(days=7),
        "monthly": timedelta(days=30),
    }
)


def frequency_interval(frequency: str) -> timedelta:
    """Return the fixed elapsed-UTC interval for a registry frequency."""
    if not isinstance(frequency, str) or frequency not in FREQUENCY_INTERVALS:
        raise ValueError(f"unsupported scheduling frequency: {frequency!r}")
    return FREQUENCY_INTERVALS[frequency]


def _as_utc(value: datetime, *, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value.astimezone(UTC)


def next_due_at(
    frequency: str, *, last_attempt_at: datetime | None
) -> datetime | None:
    """Return the UTC due instant, or ``None`` if no attempt has occurred."""
    interval = frequency_interval(frequency)
    if last_attempt_at is None:
        return None
    return _as_utc(last_attempt_at, name="last_attempt_at") + interval


def is_due(
    frequency: str, *, last_attempt_at: datetime | None, now: datetime
) -> bool:
    """Return whether ``now`` has reached the interval after the last attempt.

    A source without a previous attempt is due. Failed and interrupted attempts
    are frequency-gated the same way as successful attempts. Authorization
    denials before claim acquisition are not attempts and should not be recorded
    as ``last_attempt_at`` by the caller.
    """
    current = _as_utc(now, name="now")
    due_at = next_due_at(frequency, last_attempt_at=last_attempt_at)
    return due_at is None or current >= due_at
