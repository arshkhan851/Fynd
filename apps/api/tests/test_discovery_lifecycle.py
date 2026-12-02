from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.discovery.lifecycle import assess_lifecycle, assess_reverification


def _competition(**values):
    fields = {
        name: None
        for name in (
            "registration_opens_at", "registration_opens_on",
            "registration_deadline_at", "registration_deadline_on",
            "event_starts_at", "event_starts_on", "event_ends_at", "event_ends_on",
        )
    }
    return SimpleNamespace(**(fields | {"event_timezone": None} | values))


NOW = datetime(2027, 6, 10, 12, tzinfo=UTC)


@pytest.mark.parametrize(
    "facts, expected",
    [
        ({}, "unknown"),
        ({"event_starts_on": date(2027, 6, 11), "event_timezone": "UTC"}, "upcoming"),
        ({"registration_opens_at": datetime(2027, 6, 9, tzinfo=UTC),
          "registration_deadline_at": datetime(2027, 6, 11, tzinfo=UTC)}, "registration_open"),
        (
            {"registration_deadline_at": datetime(2027, 6, 10, 11, tzinfo=UTC)},
            "registration_closed",
        ),
        ({"event_starts_at": datetime(2027, 6, 10, 11, tzinfo=UTC),
          "event_ends_at": datetime(2027, 6, 11, tzinfo=UTC)}, "event_in_progress"),
        ({"event_ends_at": datetime(2027, 6, 10, 11, tzinfo=UTC)}, "completed"),
        ({"event_starts_at": datetime(2027, 6, 10, 11, tzinfo=UTC)}, "unknown"),
        ({"event_starts_on": date(2027, 6, 10), "event_timezone": "UTC"}, "unknown"),
    ],
)
def test_lifecycle_uses_only_supported_canonical_dates(facts, expected):
    assert assess_lifecycle(_competition(**facts), now=NOW).status == expected


def test_date_only_end_is_not_assumed_complete_during_that_day():
    competition = _competition(
        event_starts_on=date(2027, 6, 9), event_ends_on=date(2027, 6, 10),
        event_timezone="UTC",
    )
    assert assess_lifecycle(competition, now=NOW).status == "unknown"
    assert assess_lifecycle(competition, now=NOW + timedelta(days=1)).status == "completed"


def test_date_only_end_uses_event_local_day_across_utc_boundary():
    competition = _competition(
        event_ends_on=date(2027, 6, 10), event_timezone="America/Los_Angeles"
    )
    # UTC has moved to June 11, but June 10 has not ended in Los Angeles.
    before_local_midnight = datetime(2027, 6, 11, 2, tzinfo=UTC)
    after_local_midnight = datetime(2027, 6, 11, 8, tzinfo=UTC)
    assert assess_lifecycle(competition, now=before_local_midnight).status == "unknown"
    assert assess_lifecycle(competition, now=after_local_midnight).status == "completed"


@pytest.mark.parametrize("timezone", [None, "Invalid/Timezone"])
def test_date_only_end_without_valid_timezone_is_unknown(timezone):
    competition = _competition(event_ends_on=date(2027, 6, 9), event_timezone=timezone)
    assert assess_lifecycle(competition, now=NOW).status == "unknown"


def test_explicit_timestamp_can_be_classified_without_event_timezone():
    competition = _competition(event_ends_at=datetime(2027, 6, 10, 11, tzinfo=UTC))
    assert assess_lifecycle(competition, now=NOW).status == "completed"


def test_unknown_registration_open_time_does_not_claim_open_registration():
    competition = _competition(registration_deadline_on=date(2027, 6, 11))
    assert assess_lifecycle(competition, now=NOW).status == "unknown"


@pytest.mark.parametrize(
    "status, checked, expected",
    [
        ("unchecked", None, True),
        ("unchecked", NOW, True),
        ("reachable", NOW - timedelta(days=8), True),
        ("reachable", NOW - timedelta(days=1), False),
        ("changed", NOW, True),
        ("unavailable", NOW, True),
        ("stale", NOW, True),
    ],
)
def test_source_reverification_is_advisory(status, checked, expected):
    source = SimpleNamespace(check_status=status, last_checked_at=checked)
    assert assess_reverification(source, now=NOW, max_age=timedelta(days=7)).needed is expected


def test_invalid_assessment_inputs_fail_closed():
    source = SimpleNamespace(check_status="reachable", last_checked_at=NOW + timedelta(days=1))
    with pytest.raises(ValueError, match="future"):
        assess_reverification(source, now=NOW, max_age=timedelta(days=7))
    with pytest.raises(ValueError, match="timezone"):
        assess_lifecycle(_competition(), now=NOW.replace(tzinfo=None))


@pytest.mark.parametrize("status", ["unchecked", "changed", "unavailable", "stale"])
@pytest.mark.parametrize("checked, error", [
    (NOW + timedelta(days=1), "future"),
    (NOW.replace(tzinfo=None), "timezone"),
])
def test_invalid_source_timestamp_rejected_regardless_of_status(status, checked, error):
    source = SimpleNamespace(check_status=status, last_checked_at=checked)
    with pytest.raises(ValueError, match=error):
        assess_reverification(source, now=NOW, max_age=timedelta(days=7))
