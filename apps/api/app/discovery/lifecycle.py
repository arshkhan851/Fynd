"""Read-only lifecycle and source recheck assessments from persisted facts.

These results are advisory. They never update canonical fields, authorize a source,
schedule a fetch, or assert that an unchecked source remains accurate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.models import Competition, CompetitionSource

LifecycleStatus = Literal[
    "unknown", "upcoming", "registration_open", "registration_closed",
    "event_in_progress", "completed",
]


@dataclass(frozen=True, slots=True)
class LifecycleAssessment:
    status: LifecycleStatus
    reason: str


@dataclass(frozen=True, slots=True)
class ReverificationAssessment:
    needed: bool
    reason: str


def _utc_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("assessment time must include a timezone")
    return now.astimezone(UTC)


def _reached(
    instant: datetime | None, day: date | None, now: datetime, local_day: date | None
) -> bool | None:
    if instant is not None:
        if instant.tzinfo is None or instant.utcoffset() is None:
            raise ValueError("event datetime must include a timezone")
        return now >= instant.astimezone(UTC)
    if day is not None:
        # On the boundary day, the actual time is unknown.
        if local_day is None or local_day == day:
            return None
        return local_day > day
    return None


def assess_lifecycle(competition: Competition, *, now: datetime) -> LifecycleAssessment:
    """Derive only states supported by canonical dates, with conservative boundaries."""
    current = _utc_now(now)
    try:
        timezone = ZoneInfo(competition.event_timezone) if competition.event_timezone else None
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        timezone = None
    local_day = current.astimezone(timezone).date() if timezone is not None else None
    ended = _reached(competition.event_ends_at, competition.event_ends_on, current, local_day)
    if ended:
        return LifecycleAssessment("completed", "event end has passed")
    if competition.event_ends_on is not None and ended is None:
        return LifecycleAssessment("unknown", "event end time or timezone is unknown")
    started = _reached(
        competition.event_starts_at, competition.event_starts_on, current, local_day
    )
    if started and (competition.event_ends_at is not None or competition.event_ends_on is not None):
        return LifecycleAssessment("event_in_progress", "event start passed; end is known")
    if started:
        return LifecycleAssessment("unknown", "event started but end is unknown")
    if competition.event_starts_on is not None and started is None:
        return LifecycleAssessment("unknown", "event start time is unknown today")

    deadline = _reached(
        competition.registration_deadline_at, competition.registration_deadline_on, current,
        local_day,
    )
    if deadline:
        return LifecycleAssessment("registration_closed", "registration deadline passed")
    opened = _reached(
        competition.registration_opens_at, competition.registration_opens_on, current, local_day
    )
    if opened and deadline is False:
        return LifecycleAssessment("registration_open", "registration window is known")
    if started is False:
        return LifecycleAssessment("upcoming", "event start is in the future")
    return LifecycleAssessment("unknown", "insufficient canonical dates")


def assess_reverification(
    source: CompetitionSource, *, now: datetime, max_age: timedelta
) -> ReverificationAssessment:
    """Flag sources for human or authorized recheck; never execute a request."""
    current = _utc_now(now)
    if max_age <= timedelta(0):
        raise ValueError("max_age must be positive")
    checked = source.last_checked_at
    if checked is not None:
        if checked.tzinfo is None or checked.utcoffset() is None:
            raise ValueError("source check timestamp must include a timezone")
        checked = checked.astimezone(UTC)
        if checked > current:
            raise ValueError("source check timestamp is in the future")
    if source.check_status in {"unchecked", "unavailable", "changed", "stale"}:
        return ReverificationAssessment(True, f"source status is {source.check_status}")
    if source.check_status != "reachable":
        raise ValueError("unknown source check status")
    if checked is None:
        return ReverificationAssessment(True, "source has never been checked")
    if current - checked >= max_age:
        return ReverificationAssessment(True, "source check is older than the allowed age")
    return ReverificationAssessment(False, "source check is recent")
