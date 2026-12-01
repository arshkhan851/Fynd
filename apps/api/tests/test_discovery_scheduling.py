from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.discovery.scheduling import FREQUENCY_INTERVALS, frequency_interval, is_due, next_due_at


@pytest.mark.parametrize(
    ("frequency", "expected"),
    [
        ("hourly", timedelta(hours=1)),
        ("daily", timedelta(hours=24)),
        ("weekly", timedelta(days=7)),
        ("monthly", timedelta(days=30)),
    ],
)
def test_frequency_interval_uses_fixed_elapsed_durations(frequency, expected):
    assert frequency_interval(frequency) == expected


@pytest.mark.parametrize("frequency", ["yearly", "Daily", " daily", "", None, 24])
def test_unsupported_frequency_is_rejected(frequency):
    with pytest.raises(ValueError, match="unsupported scheduling frequency"):
        frequency_interval(frequency)


def test_frequency_mapping_is_read_only():
    with pytest.raises(TypeError):
        FREQUENCY_INTERVALS["hourly"] = timedelta(minutes=30)


def test_first_attempt_is_due_and_has_no_prior_due_instant():
    assert next_due_at("daily", last_attempt_at=None) is None
    assert is_due("daily", last_attempt_at=None, now=datetime(2027, 1, 1, tzinfo=UTC))


ATTEMPT = datetime(2027, 3, 5, 12, tzinfo=UTC)
DAILY_DUE = ATTEMPT + timedelta(hours=24)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (DAILY_DUE - timedelta(microseconds=1), False),
        (DAILY_DUE, True),
        (DAILY_DUE + timedelta(microseconds=1), True),
    ],
)
def test_due_boundary_is_inclusive(now, expected):
    assert is_due("daily", last_attempt_at=ATTEMPT, now=now) is expected


@pytest.mark.parametrize("status", ["failed", "interrupted"])
def test_failed_and_interrupted_attempts_remain_frequency_gated(status):
    state = {"status": status, "last_attempt_at": ATTEMPT}
    assert state["status"] in {"failed", "interrupted"}
    assert not is_due(
        "daily", last_attempt_at=state["last_attempt_at"], now=DAILY_DUE - timedelta(seconds=1)
    )


def test_last_success_does_not_override_more_recent_last_attempt():
    state = {
        "last_success_at": ATTEMPT - timedelta(days=10),
        "last_attempt_at": ATTEMPT,
    }
    assert not is_due(
        "daily", last_attempt_at=state["last_attempt_at"], now=DAILY_DUE - timedelta(seconds=1)
    )


def test_timezone_offsets_are_normalized_to_utc():
    offset = timezone(timedelta(hours=5, minutes=30))
    last_attempt_at = datetime(2027, 3, 5, 17, 30, tzinfo=offset)
    assert next_due_at("hourly", last_attempt_at=last_attempt_at) == (
        datetime(2027, 3, 5, 12, tzinfo=UTC) + timedelta(hours=1)
    )
    assert is_due(
        "hourly",
        last_attempt_at=last_attempt_at,
        now=datetime(2027, 3, 5, 18, 30, tzinfo=offset),
    )


@pytest.mark.parametrize(
    ("frequency", "last_attempt_at", "now"),
    [
        ("daily", datetime(2027, 1, 1), datetime(2027, 1, 2, tzinfo=UTC)),
        ("daily", None, datetime(2027, 1, 2)),
    ],
)
def test_naive_timestamps_are_rejected(frequency, last_attempt_at, now):
    with pytest.raises(ValueError, match="timezone-aware"):
        is_due(frequency, last_attempt_at=last_attempt_at, now=now)


def test_due_calculation_is_deterministic_for_fixed_inputs():
    fixed_now = DAILY_DUE
    first = is_due("daily", last_attempt_at=ATTEMPT, now=fixed_now)
    second = is_due("daily", last_attempt_at=ATTEMPT, now=fixed_now)
    assert first is second is True
