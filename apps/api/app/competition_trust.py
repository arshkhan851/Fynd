"""Public facts, never a claim that an import verified a competition."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class CompetitionTrust(BaseModel):
    publication_state: Literal["unpublished", "published", "cancelled", "removed"]
    availability: Literal["published", "cancelled", "unavailable"]
    deadline_precision: Literal["timestamp", "date", "unknown"]
    event_timezone: str | None
    verification_status: Literal["unknown", "needs_review", "source_checked"]
    last_verified_at: datetime | None


def trust(competition, sources=()):
    state = competition.publication_state
    visible = state in {"published", "cancelled"} and competition.title is not None
    dates = [s.last_verified_at for s in sources]
    needs_review = any(s.check_status in {"unavailable", "changed", "stale"} for s in sources)
    checked = bool(dates) and all(dates) and all(s.check_status == "reachable" for s in sources)
    return dict(
        publication_state=state,
        availability=state if visible else "unavailable",
        deadline_precision=(
            "timestamp"
            if competition.registration_deadline_at
            else "date"
            if competition.registration_deadline_on
            else "unknown"
        )
        if visible
        else "unknown",
        event_timezone=competition.event_timezone if visible else None,
        verification_status=(
            "needs_review" if needs_review else "source_checked" if checked else "unknown"
        )
        if visible
        else "unknown",
        last_verified_at=min(dates) if checked and visible else None,
    )
