"""Revision-checked, auditable duplicate candidate decisions."""

from datetime import UTC, datetime

from sqlalchemy import or_, select

from app.competition_coordination import enroll_session, require_coordination
from app.competition_mutations import (
    CanonicalMutationError,
    canonical_write_pair,
    guard_canonical_entry,
)
from app.models import (
    Competition,
    CompetitionOrganizer,
    CompetitionSource,
    DuplicateCandidate,
    DuplicateDecisionEvent,
    FieldEvidence,
    Organizer,
    SourcePublisher,
)


class DuplicateConflict(ValueError):
    """A candidate decision is stale or cannot be applied safely."""


def pending_candidates(db, *, limit=50, offset=0):
    candidates = db.scalars(
        select(DuplicateCandidate)
        .where(DuplicateCandidate.review_state == "pending")
        .order_by(
            DuplicateCandidate.score.desc(),
            DuplicateCandidate.created_at,
            DuplicateCandidate.competition_a_id,
        )
        .offset(offset)
        .limit(limit + 1)
    ).all()
    page, has_more = candidates[:limit], len(candidates) > limit
    competition_ids = {item.competition_a_id for item in page} | {
        item.competition_b_id for item in page
    }
    competitions = {
        item.id: item
        for item in db.scalars(select(Competition).where(Competition.id.in_(competition_ids))).all()
    }
    return {
        "items": [
            {
                "competition_a_id": item.competition_a_id,
                "competition_b_id": item.competition_b_id,
                "title_a": competitions[item.competition_a_id].title,
                "title_b": competitions[item.competition_b_id].title,
                "score": item.score,
                "review_state": item.review_state,
                "revision_a": competitions[item.competition_a_id].revision,
                "revision_b": competitions[item.competition_b_id].revision,
            }
            for item in page
            if item.competition_a_id in competitions and item.competition_b_id in competitions
        ],
        "has_more": has_more,
    }


def candidate_detail(db, *, a_id, b_id):
    candidate = db.get(DuplicateCandidate, (a_id, b_id))
    if candidate is None:
        raise DuplicateConflict("duplicate candidate was not found")
    competitions = db.scalars(
        select(Competition).where(Competition.id.in_((a_id, b_id))).order_by(Competition.id)
    ).all()
    if len(competitions) != 2:
        raise DuplicateConflict("one or both competitions were not found")
    result = {}
    for competition in competitions:
        source_rows = db.execute(
            select(CompetitionSource, SourcePublisher.name)
            .outerjoin(SourcePublisher, SourcePublisher.id == CompetitionSource.publisher_id)
            .where(CompetitionSource.competition_id == competition.id)
            .order_by(CompetitionSource.id)
        ).all()
        sources = []
        for source, publisher_name in source_rows:
            evidence = db.scalars(
                select(FieldEvidence)
                .where(
                    FieldEvidence.competition_id == competition.id,
                    FieldEvidence.source_id == source.id,
                )
                .order_by(FieldEvidence.field_name, FieldEvidence.observed_at, FieldEvidence.id)
            ).all()
            sources.append(
                {
                    "id": source.id,
                    "source_kind": source.source_kind,
                    "source_url": source.source_url,
                    "publisher": publisher_name,
                    "registry_source_id": source.registry_source_id,
                    "check_status": source.check_status,
                    "evidence": [
                        {
                            "id": item.id,
                            "field_name": item.field_name,
                            "field_key": item.field_key,
                            "observed_value": item.observed_value,
                            "excerpt": item.evidence_excerpt,
                            "observed_at": item.observed_at,
                            "review_state": item.review_state,
                            "confidence": item.confidence,
                        }
                        for item in evidence
                    ],
                }
            )
        organizers = db.scalars(
            select(Organizer.name)
            .join(CompetitionOrganizer, CompetitionOrganizer.organizer_id == Organizer.id)
            .where(CompetitionOrganizer.competition_id == competition.id)
            .order_by(Organizer.name)
        ).all()
        result[competition.id] = {
            "id": competition.id,
            "title": competition.title,
            "revision": competition.revision,
            "publication_state": competition.publication_state,
            "duplicate_of_id": competition.duplicate_of_id,
            "official_url": competition.official_url,
            "registration_url": competition.registration_url,
            "registration_deadline_on": competition.registration_deadline_on,
            "registration_deadline_at": competition.registration_deadline_at,
            "event_starts_on": competition.event_starts_on,
            "event_starts_at": competition.event_starts_at,
            "event_ends_on": competition.event_ends_on,
            "event_ends_at": competition.event_ends_at,
            "organizers": organizers,
            "sources": sources,
        }
    history = db.scalars(
        select(DuplicateDecisionEvent)
        .where(
            DuplicateDecisionEvent.candidate_a_id == a_id,
            DuplicateDecisionEvent.candidate_b_id == b_id,
        )
        .order_by(DuplicateDecisionEvent.created_at, DuplicateDecisionEvent.id)
    ).all()
    return {
        "candidate": {
            "competition_a_id": a_id,
            "competition_b_id": b_id,
            "score": candidate.score,
            "matching_signals": candidate.matching_signals,
            "algorithm_version": candidate.algorithm_version,
            "review_state": candidate.review_state,
            "created_at": candidate.created_at,
        },
        "competitions": [result[a_id], result[b_id]],
        "history": [
            {
                "id": item.id,
                "administrator_id": item.administrator_id,
                "action": item.action,
                "reason": item.reason,
                "created_at": item.created_at,
                "resulting_a_revision": item.resulting_a_revision,
                "resulting_b_revision": item.resulting_b_revision,
                "can_reverse": (
                    item.action in {"confirmed_same", "consolidated"}
                    and result[a_id]["revision"] == item.resulting_a_revision
                    and result[b_id]["revision"] == item.resulting_b_revision
                    and any(value["duplicate_of_id"] is not None for value in result.values())
                ),
            }
            for item in history
        ],
    }


def _reason(value):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 2000:
        raise ValueError("a decision reason of 1-2000 characters is required")
    return value.strip()


def _event(
    *,
    a_id,
    b_id,
    admin_id,
    action,
    reason,
    expected_a,
    expected_b,
    resulting_a,
    resulting_b,
    consolidation_event_id=None,
):
    return DuplicateDecisionEvent(
        candidate_a_id=a_id,
        candidate_b_id=b_id,
        competition_a_id=a_id,
        competition_b_id=b_id,
        administrator_id=admin_id,
        action=action,
        reason=reason,
        expected_a_revision=expected_a,
        expected_b_revision=expected_b,
        resulting_a_revision=resulting_a,
        resulting_b_revision=resulting_b,
        consolidation_event_id=consolidation_event_id,
    )


def _candidate_for_update(db, a_id, b_id):
    candidate = db.scalar(
        select(DuplicateCandidate)
        .where(
            DuplicateCandidate.competition_a_id == a_id,
            DuplicateCandidate.competition_b_id == b_id,
        )
        .with_for_update()
    )
    if candidate is None or candidate.review_state != "pending":
        raise DuplicateConflict("candidate was already decided or is unavailable")
    return candidate


def _has_overlapping_same_decision(db, a_id, b_id):
    return (
        db.scalar(
            select(DuplicateCandidate)
            .where(
                DuplicateCandidate.review_state.in_(("pending", "confirmed_same")),
                or_(
                    DuplicateCandidate.competition_a_id.in_((a_id, b_id)),
                    DuplicateCandidate.competition_b_id.in_((a_id, b_id)),
                ),
                ~(
                    (DuplicateCandidate.competition_a_id == a_id)
                    & (DuplicateCandidate.competition_b_id == b_id)
                ),
            )
            .limit(1)
        )
        is not None
    )


def decide(
    db,
    *,
    a_id,
    b_id,
    admin,
    action,
    reason,
    expected_a,
    expected_b,
    canonical_id=None,
):
    """Decide a candidate, optionally consolidating the noncanonical record.

    Every decision locks the two competitions in ascending ID order and bumps
    both revisions exactly once. The candidate update and append-only event are
    flushed inside the same canonical savepoint.
    """
    if type(a_id) is not int or type(b_id) is not int or a_id <= 0 or a_id >= b_id:
        raise DuplicateConflict("duplicate candidate pair is malformed")
    if action not in {"confirmed_same", "confirmed_distinct", "consolidated"}:
        raise ValueError("unsupported duplicate decision")
    clean_reason = _reason(reason)
    guard_canonical_entry(db)
    if not db.in_transaction():
        enroll_session(db)
    else:
        require_coordination(db)
    from app.competition_changes.service import actor as validate_actor

    actor = validate_actor(db, admin, admin=True)
    redirects = {}
    if action in {"confirmed_same", "consolidated"}:
        if type(canonical_id) is not int or canonical_id not in {a_id, b_id}:
            raise DuplicateConflict("select one member of this candidate pair as canonical")
        if _has_overlapping_same_decision(db, a_id, b_id):
            raise DuplicateConflict(
                "overlapping duplicate candidates require manual resolution first"
            )
        redirects[b_id if canonical_id == a_id else a_id] = canonical_id

    try:
        with canonical_write_pair(
            db,
            (a_id, b_id),
            expected_revisions={a_id: expected_a, b_id: expected_b},
            operation=(
                "consolidate"
                if action in {"confirmed_same", "consolidated"}
                else "confirm_distinct"
            ),
            redirect_updates=redirects,
        ) as scope:
            pair = _candidate_for_update(db, a_id, b_id)
            competitions = scope["competitions"]
            original_redirects = scope["original_redirects"]
            if any(original_redirects[value] is not None for value in (a_id, b_id)):
                raise DuplicateConflict(
                    "consolidated records cannot participate in another decision"
                )
            if action in {"confirmed_same", "consolidated"} and _has_overlapping_same_decision(
                db, a_id, b_id
            ):
                raise DuplicateConflict(
                    "overlapping duplicate candidates require manual resolution first"
                )
            if action in {"confirmed_same", "consolidated"}:
                source_id = next(iter(redirects))
                canonical_competition = competitions[canonical_id]
                source_competition = competitions[source_id]
                if (
                    source_competition.publication_state == "published"
                    and canonical_competition.publication_state != "published"
                ):
                    raise DuplicateConflict(
                        "select the published competition as canonical to preserve visibility"
                    )
            resulting_state = "confirmed_same" if action == "consolidated" else action
            pair.review_state = resulting_state
            pair.reviewed_at = datetime.now(UTC)
            pair.review_note = clean_reason
            event = _event(
                a_id=a_id,
                b_id=b_id,
                admin_id=actor.id,
                action=action,
                reason=clean_reason,
                expected_a=expected_a,
                expected_b=expected_b,
                resulting_a=expected_a + 1,
                resulting_b=expected_b + 1,
            )
            db.add(event)
    except CanonicalMutationError as exc:
        raise DuplicateConflict(str(exc)) from exc
    return event


def reverse(db, *, event_id, admin, reason, expected_a, expected_b):
    """Reverse a consolidation only while both records remain at its revisions."""
    clean_reason = _reason(reason)
    guard_canonical_entry(db)
    if not db.in_transaction():
        enroll_session(db)
    else:
        require_coordination(db)
    from app.competition_changes.service import actor as validate_actor

    actor = validate_actor(db, admin, admin=True)
    event = db.get(DuplicateDecisionEvent, event_id)
    if event is None or event.action not in {"confirmed_same", "consolidated"}:
        raise DuplicateConflict("consolidation event unavailable")
    a_id, b_id = event.competition_a_id, event.competition_b_id
    if (expected_a, expected_b) != (
        event.resulting_a_revision,
        event.resulting_b_revision,
    ):
        raise DuplicateConflict("consolidation has subsequent competition changes")
    # This is the only legal reversal update. The scope locks both rows and the
    # prior redirect is rechecked after locking before the reversal is accepted.
    before = db.scalars(
        select(Competition).where(Competition.id.in_((a_id, b_id))).order_by(Competition.id)
    ).all()
    if len(before) != 2:
        raise DuplicateConflict("consolidated competition pair is unavailable")
    source_ids = [row.id for row in before if row.duplicate_of_id in (a_id, b_id)]
    if len(source_ids) != 1:
        raise DuplicateConflict("current redirect does not match the consolidation")
    source_id = source_ids[0]
    try:
        with canonical_write_pair(
            db,
            (a_id, b_id),
            expected_revisions={a_id: expected_a, b_id: expected_b},
            operation="reverse",
            redirect_updates={source_id: None},
        ) as scope:
            locked_event = db.scalar(
                select(DuplicateDecisionEvent)
                .where(DuplicateDecisionEvent.id == event.id)
                .with_for_update()
            )
            if locked_event is None or locked_event.action not in {
                "confirmed_same",
                "consolidated",
            }:
                raise DuplicateConflict("consolidation event unavailable")
            if (expected_a, expected_b) != (
                locked_event.resulting_a_revision,
                locked_event.resulting_b_revision,
            ):
                raise DuplicateConflict("consolidation has subsequent competition changes")
            reversal_exists = db.scalar(
                select(DuplicateDecisionEvent.id)
                .where(
                    DuplicateDecisionEvent.action == "reversed",
                    DuplicateDecisionEvent.consolidation_event_id == locked_event.id,
                )
                .limit(1)
            )
            if reversal_exists is not None:
                raise DuplicateConflict("consolidation was already reversed")
            competitions = scope["competitions"]
            prior = scope["original_redirects"]
            target_id = prior[source_id]
            if target_id not in (a_id, b_id) or target_id == source_id:
                raise DuplicateConflict("redirect is not a reversible pair consolidation")
            if competitions[target_id].duplicate_of_id is not None:
                raise DuplicateConflict("canonical target has since been consolidated")
            dependent = db.scalar(
                select(Competition.id).where(Competition.duplicate_of_id == source_id).limit(1)
            )
            if dependent is not None:
                raise DuplicateConflict("later dependent redirects make reversal unsafe")
            other_decision = db.scalar(
                select(DuplicateCandidate)
                .where(
                    DuplicateCandidate.review_state == "confirmed_same",
                    or_(
                        DuplicateCandidate.competition_a_id == source_id,
                        DuplicateCandidate.competition_b_id == source_id,
                        DuplicateCandidate.competition_a_id == target_id,
                        DuplicateCandidate.competition_b_id == target_id,
                    ),
                    ~(
                        (DuplicateCandidate.competition_a_id == a_id)
                        & (DuplicateCandidate.competition_b_id == b_id)
                    ),
                )
                .limit(1)
            )
            if other_decision is not None:
                raise DuplicateConflict("later duplicate decisions make reversal unsafe")
            reversal = _event(
                a_id=a_id,
                b_id=b_id,
                admin_id=actor.id,
                action="reversed",
                reason=clean_reason,
                expected_a=expected_a,
                expected_b=expected_b,
                resulting_a=expected_a + 1,
                resulting_b=expected_b + 1,
                consolidation_event_id=locked_event.id,
            )
            db.add(reversal)
    except CanonicalMutationError as exc:
        raise DuplicateConflict(str(exc)) from exc
    return reversal
