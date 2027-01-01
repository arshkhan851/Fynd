"""Offline tests for policy templates, epoch UTC boundaries, and SQLSTATE classifier."""

from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import IntegrityError, OperationalError

from app.competition_coordination import CoordinationError, Failure
from app.duplicate_detection import core, epochs, errors, policy


def test_external_id_template_matching_and_ambiguity():
    rule = policy.IdRule(
        "evt-id",
        policy.Template(
            (
                "evt-",
                policy.Capture("year", "digits"),
                "-",
                policy.Capture("occurrence_id", "token"),
            )
        ),
    )
    assert policy.match_external_id("evt-2026-alpha_1", (rule,)) == (
        "evt-id",
        (("year", "2026"), ("occurrence_id", "alpha_1")),
    )
    assert policy.match_external_id("series-2026", (rule,)) is None
    with pytest.raises(core.DetectionInputError):
        policy.match_external_id("evt-2026-a", (rule, policy.IdRule("dup", rule.template)))


def test_official_url_enforces_exact_host_not_subdomain():
    rule = policy.OfficialRule(
        "evt-url",
        "events.example.org",
        policy.Template(("/hackathons/", policy.Capture("occurrence_id", "token"))),
    )
    excluded = frozenset({"/hackathons", "/series"})
    matched = policy.match_official_url(
        "https://events.example.org/hackathons/ai-2026?utm_source=x",
        (rule,),
        excluded_paths=excluded,
    )
    assert matched == (
        "evt-url",
        "https://events.example.org/hackathons/ai-2026",
        (("occurrence_id", "ai-2026"),),
    )
    # Subdomains MUST NOT inherit suffix permission from discovery/urls.py._host_allowed.
    assert (
        policy.match_official_url(
            "https://sub.events.example.org/hackathons/ai-2026",
            (rule,),
            excluded_paths=excluded,
        )
        is None
    )
    assert (
        policy.match_official_url(
            "https://events.example.org/series",
            (rule,),
            excluded_paths=excluded,
        )
        is None
    )


def test_epoch_sentinel_keys_and_utc_boundaries():
    assert epochs.GLOBAL_REGISTRY_KEY == ("registry", "global", "__registry__")
    assert epochs.source_sentinel_key("registry", "kaggle") == ("registry", "kaggle", "__source__")
    assert epochs.source_sentinel_key("approved_submission", "42") == (
        "approved_submission",
        "42",
        "__source__",
    )
    with pytest.raises(ValueError):
        epochs.source_sentinel_key("canonical_change", "abc")

    # audit.next_audit_due is exclusive (00:00Z on due date)
    # grant.expires_on is inclusive when granted (00:00Z next day)
    # contact_url_checked_on is 90-day inclusive window (00:00Z day 91)
    assert epochs.compute_registry_valid_until(
        next_audit_due=date(2027, 2, 10),
        grant_status="granted",
        grant_expires_on=date(2027, 2, 5),
        contact_url_checked_on=date(2026, 12, 1),
    ) == datetime(2027, 2, 6, 0, 0, 0, tzinfo=UTC)

    assert epochs.compute_registry_valid_until(
        next_audit_due=date(2027, 2, 3),
        grant_status="granted",
        grant_expires_on=date(2027, 2, 5),
        contact_url_checked_on=date(2026, 12, 1),
    ) == datetime(2027, 2, 3, 0, 0, 0, tzinfo=UTC)

    assert epochs.compute_registry_valid_until(
        next_audit_due=None,
        grant_status="none",
        grant_expires_on=date(2027, 1, 1),
        contact_url_checked_on=date(2027, 1, 1),
    ) == datetime(2027, 4, 2, 0, 0, 0, tzinfo=UTC)


def test_sqlstate_classifier_fails_closed_for_fatal_errors():
    def fake_integrity(sqlstate, constraint):
        orig = SimpleNamespace(sqlstate=sqlstate, diag=SimpleNamespace(constraint_name=constraint))
        return IntegrityError("stmt", {}, orig)

    assert errors.is_recoverable_candidate_error(
        fake_integrity("23514", "ck_duplicate_candidates_score_range")
    )
    assert not errors.is_recoverable_candidate_error(
        fake_integrity("23505", "some_unlisted_constraint")
    )
    assert not errors.is_recoverable_candidate_error(fake_integrity("40P01", None))
    assert not errors.is_recoverable_candidate_error(fake_integrity("40001", None))
    assert not errors.is_recoverable_candidate_error(fake_integrity("25P02", None))
    assert not errors.is_recoverable_candidate_error(fake_integrity("55P03", None))
    assert not errors.is_recoverable_candidate_error(fake_integrity("57014", None))
    assert not errors.is_recoverable_candidate_error(
        OperationalError("stmt", {}, SimpleNamespace(sqlstate="08006"))
    )
    assert not errors.is_recoverable_candidate_error(CoordinationError(Failure.TIMEOUT))
    assert (
        errors.fatal_failure_category(fake_integrity("40P01", None)) == Failure.DEADLOCK
    )
    assert (
        errors.fatal_failure_category(fake_integrity("55P03", None)) == Failure.TIMEOUT
    )
    assert (
        errors.fatal_failure_category(
            OperationalError("stmt", {}, SimpleNamespace(sqlstate="08006"))
        )
        == Failure.INVALID_CONNECTION
    )
