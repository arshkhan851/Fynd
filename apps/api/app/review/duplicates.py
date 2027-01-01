"""Revision-checked, auditable duplicate classification, consolidation, and reversal."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.competition_coordination import CoordinationError, enroll_session, require_coordination
from app.competition_mutations import (
    CanonicalMutationError,
    canonical_write_pair,
    guard_canonical_entry,
)
from app.duplicate_detection.assessment import (
    ASSESSMENT_SCHEMA_VERSION,
    PolicyContext,
    build_pair_assessment,
    compute_consolidation_impact,
    compute_reversal_impact,
    derive_lifecycle_status,
    evaluate_classification_validity,
    load_policy_context,
    project_competition_title,
    redact_matching_signals,
)
from app.models import (
    Competition,
    DuplicateCandidate,
    DuplicateDecisionEvent,
)

REVIEWABLE_STATES = (
    "pending",
    "classified_same",
    "classified_distinct",
    "consolidated",
    "reversed",
    "confirmed_same",
    "confirmed_distinct",
)


class DuplicateConflict(ValueError):
    """A candidate action is stale, unauthorized, or cannot be applied safely."""


def _reason(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > 2000:
        raise ValueError("a decision reason of 1-2000 characters is required")
    return value.strip()


def _validate_pair(a_id: int, b_id: int) -> None:
    if type(a_id) is not int or type(b_id) is not int or a_id <= 0 or a_id >= b_id:
        raise DuplicateConflict("duplicate candidate pair is malformed")


def _parse_iso_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def _coordinate(db: Session):
    guard_canonical_entry(db)
    if not db.in_transaction():
        return enroll_session(db)
    return require_coordination(db)


def _queue_title(projected: str | dict | None) -> tuple[str | None, bool, str | None]:
    if projected is None:
        return None, False, None
    if isinstance(projected, str):
        return projected, False, None
    return None, True, str(projected.get("reason") or "current_authorization_denied")


def pending_candidates(
    db: Session,
    *,
    limit: int = 50,
    offset: int = 0,
    policy: PolicyContext | None = None,
) -> dict:
    """Return reviewable pairs with authorization-filtered titles."""
    candidates = db.scalars(
        select(DuplicateCandidate)
        .where(DuplicateCandidate.review_state.in_(REVIEWABLE_STATES))
        .order_by(
            DuplicateCandidate.score.desc(),
            DuplicateCandidate.created_at.asc(),
            DuplicateCandidate.competition_a_id.asc(),
            DuplicateCandidate.competition_b_id.asc(),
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
    ctx = policy or load_policy_context(eval_time=datetime.now(UTC)) if competitions else None
    projected_titles = {
        comp_id: _queue_title(project_competition_title(db, ctx, comp))
        for comp_id, comp in competitions.items()
    }
    items = []
    for item in page:
        if item.competition_a_id not in competitions or item.competition_b_id not in competitions:
            continue
        title_a, title_a_redacted, title_a_reason = projected_titles[item.competition_a_id]
        title_b, title_b_redacted, title_b_reason = projected_titles[item.competition_b_id]
        items.append(
            {
                "competition_a_id": item.competition_a_id,
                "competition_b_id": item.competition_b_id,
                "title_a": title_a,
                "title_a_redacted": title_a_redacted,
                "title_a_reason": title_a_reason,
                "title_b": title_b,
                "title_b_redacted": title_b_redacted,
                "title_b_reason": title_b_reason,
                "score": item.score,
                "review_state": item.review_state,
                "review_revision": item.review_revision,
                "revision_a": competitions[item.competition_a_id].revision,
                "revision_b": competitions[item.competition_b_id].revision,
                "current_classification_event_id": (
                    str(item.current_classification_event_id)
                    if item.current_classification_event_id is not None
                    else None
                ),
                "active_consolidation_event_id": (
                    str(item.active_consolidation_event_id)
                    if item.active_consolidation_event_id is not None
                    else None
                ),
                "algorithm_version": item.algorithm_version,
            }
        )
    return {
        "items": items,
        "has_more": has_more,
    }


def candidate_detail(
    db: Session,
    *,
    a_id: int,
    b_id: int,
    policy: PolicyContext | None = None,
) -> dict:
    """Return authorization-aware, deeply redacted candidate detail and action tokens."""
    _validate_pair(a_id, b_id)
    candidate = db.get(DuplicateCandidate, (a_id, b_id))
    if candidate is None:
        raise DuplicateConflict("duplicate candidate was not found")
    competitions = db.scalars(
        select(Competition).where(Competition.id.in_((a_id, b_id))).order_by(Competition.id)
    ).all()
    if len(competitions) != 2:
        raise DuplicateConflict("one or both competitions were not found")
    comp_a, comp_b = competitions
    ctx = policy or load_policy_context(eval_time=datetime.now(UTC))
    assessment = build_pair_assessment(db, a_id=a_id, b_id=b_id, policy=ctx)

    history = db.scalars(
        select(DuplicateDecisionEvent)
        .where(
            DuplicateDecisionEvent.candidate_a_id == a_id,
            DuplicateDecisionEvent.candidate_b_id == b_id,
        )
        .order_by(DuplicateDecisionEvent.created_at, DuplicateDecisionEvent.id)
    ).all()
    reversed_ids = {
        item.consolidation_event_id
        for item in history
        if item.action == "reversed" and item.consolidation_event_id is not None
    }
    current_classification = (
        db.get(DuplicateDecisionEvent, candidate.current_classification_event_id)
        if candidate.current_classification_event_id is not None
        else None
    )
    class_valid, stale_reasons = evaluate_classification_validity(
        db,
        candidate=candidate,
        event=current_classification,
        comp_a=comp_a,
        comp_b=comp_b,
        policy=ctx,
    )
    latest_event = history[-1] if history else None
    lifecycle_status = derive_lifecycle_status(
        candidate=candidate,
        current_classification=current_classification,
        classification_valid=class_valid,
        latest_event=latest_event,
    )

    all_authorized = not ctx.unavailable and all(
        not ev.get("redacted", True)
        for comp_proj in assessment["competitions"]
        for src in comp_proj["sources"]
        for ev in src["evidence"]
    )
    redacted_signals = redact_matching_signals(candidate, all_evidence_authorized=all_authorized)

    consolidation_impacts: dict[str, dict] = {}
    if (
        candidate.active_consolidation_event_id is None
        and current_classification is not None
        and current_classification.action == "classified_same"
        and class_valid
        and assessment["assessment_complete"]
        and comp_a.duplicate_of_id is None
        and comp_b.duplicate_of_id is None
    ):
        for survivor_id, source_id in ((a_id, b_id), (b_id, a_id)):
            impact = compute_consolidation_impact(
                db,
                candidate=candidate,
                classification_event_id=current_classification.id,
                source_id=source_id,
                survivor_id=survivor_id,
                assessment_digest=assessment["assessment_digest"],
                comp_a=comp_a,
                comp_b=comp_b,
            )
            consolidation_impacts[str(survivor_id)] = {
                "token": impact["token"],
                "publication_safe": impact["snapshot"]["publication_safe"],
                "complete": impact["snapshot"]["complete"],
                "overlapping_pairs_count": len(impact["snapshot"]["overlapping_pairs"]),
            }

    history_payload = []
    for item in history:
        is_legacy = item.event_schema_version is None
        is_unreversed_consol = (
            item.action in {"confirmed_same", "consolidated"} and item.id not in reversed_ids
        )
        can_reverse = False
        reversal_impact_token = None
        if is_unreversed_consol:
            source_id = None
            survivor_id = None
            if (
                not is_legacy
                and isinstance(item.redirect_transition, dict)
                and candidate.active_consolidation_event_id == item.id
            ):
                s_id = item.redirect_transition.get("source_id")
                t_id = item.redirect_transition.get("survivor_id")
                if {s_id, t_id} == {a_id, b_id}:
                    source_id, survivor_id = s_id, t_id
                    c_map = {comp_a.id: comp_a, comp_b.id: comp_b}
                    can_reverse = (
                        c_map[source_id].duplicate_of_id == survivor_id
                        and c_map[survivor_id].duplicate_of_id is None
                    )
            elif is_legacy:
                if comp_a.duplicate_of_id == b_id and comp_b.duplicate_of_id is None:
                    source_id, survivor_id = a_id, b_id
                elif comp_b.duplicate_of_id == a_id and comp_a.duplicate_of_id is None:
                    source_id, survivor_id = b_id, a_id
                can_reverse = (
                    source_id is not None
                    and comp_a.revision == item.resulting_a_revision
                    and comp_b.revision == item.resulting_b_revision
                )
            if can_reverse and source_id is not None and survivor_id is not None:
                rev_impact = compute_reversal_impact(
                    db,
                    candidate=candidate,
                    consolidation_event=item,
                    source_id=source_id,
                    survivor_id=survivor_id,
                    comp_a=comp_a,
                    comp_b=comp_b,
                )
                reversal_impact_token = rev_impact["token"]
        history_payload.append(
            {
                "id": str(item.id),
                "administrator_id": str(item.administrator_id),
                "action": item.action,
                "event_schema_version": item.event_schema_version,
                "pair_review_revision": item.pair_review_revision,
                "reason": item.reason,
                "created_at": item.created_at,
                "resulting_a_revision": item.resulting_a_revision,
                "resulting_b_revision": item.resulting_b_revision,
                "classification_event_id": (
                    str(item.classification_event_id)
                    if item.classification_event_id is not None
                    else None
                ),
                "consolidation_event_id": (
                    str(item.consolidation_event_id)
                    if item.consolidation_event_id is not None
                    else None
                ),
                "redirect_transition": item.redirect_transition,
                "can_reverse": can_reverse,
                "reversal_impact_token": reversal_impact_token,
            }
        )

    return {
        "candidate": {
            "competition_a_id": a_id,
            "competition_b_id": b_id,
            "score": candidate.score,
            "matching_signals": redacted_signals,
            "algorithm_version": candidate.algorithm_version,
            "review_state": candidate.review_state,
            "review_revision": candidate.review_revision,
            "lifecycle_status": lifecycle_status,
            "current_classification_event_id": (
                str(candidate.current_classification_event_id)
                if candidate.current_classification_event_id is not None
                else None
            ),
            "active_consolidation_event_id": (
                str(candidate.active_consolidation_event_id)
                if candidate.active_consolidation_event_id is not None
                else None
            ),
            "classification_valid": class_valid,
            "stale_reasons": stale_reasons,
            "created_at": candidate.created_at,
        },
        "assessment": {
            "schema_version": assessment["schema_version"],
            "algorithm_version": assessment["algorithm_version"],
            "evaluated_at": assessment["evaluated_at"],
            "valid_until": assessment["valid_until"],
            "assessment_complete": assessment["assessment_complete"],
            "incomplete_reasons": assessment["incomplete_reasons"],
            "assessment_digest": assessment["assessment_digest"],
            "authorization_unavailable": assessment["authorization_unavailable"],
        },
        "consolidation_impacts": consolidation_impacts,
        "competitions": assessment["competitions"],
        "history": history_payload,
    }


def _lock_pair(db: Session, a_id: int, b_id: int) -> tuple[Competition, Competition]:
    rows = db.scalars(
        select(Competition)
        .where(Competition.id.in_((a_id, b_id)))
        .order_by(Competition.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    if len(rows) != 2:
        raise DuplicateConflict("one or both competitions were not found")
    return rows[0], rows[1]


def _lock_candidate(db: Session, a_id: int, b_id: int) -> DuplicateCandidate:
    candidate = db.scalar(
        select(DuplicateCandidate)
        .where(
            DuplicateCandidate.competition_a_id == a_id,
            DuplicateCandidate.competition_b_id == b_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if candidate is None:
        raise DuplicateConflict("duplicate candidate was not found")
    return candidate


def classify(
    db: Session,
    *,
    a_id: int,
    b_id: int,
    admin,
    action: str,
    reason: str,
    expected_a: int,
    expected_b: int,
    expected_review_revision: int,
    expected_classification_event_id: UUID | None,
    assessment_digest: str,
    policy: PolicyContext | None = None,
) -> DuplicateDecisionEvent:
    """Record explicit same/distinct classification WITHOUT redirecting or editing revisions."""
    _validate_pair(a_id, b_id)
    if action not in {"classified_same", "classified_distinct"}:
        raise ValueError("unsupported classification action")
    clean_reason = _reason(reason)
    if not isinstance(assessment_digest, str) or not assessment_digest.startswith("dup-assess-v1:"):
        raise DuplicateConflict("valid server-issued assessment_digest is required")
    coord = _coordinate(db)
    from app.competition_changes.service import actor as validate_actor

    actor = validate_actor(db, admin, admin=True)
    with db.begin_nested():
        comp_a, comp_b = _lock_pair(db, a_id, b_id)
        pair = _lock_candidate(db, a_id, b_id)
        if comp_a.revision != expected_a or comp_b.revision != expected_b:
            raise DuplicateConflict("competition revisions are stale; refresh before retrying")
        if pair.review_revision != expected_review_revision:
            raise DuplicateConflict("candidate review version is stale; refresh before retrying")
        if pair.current_classification_event_id != expected_classification_event_id:
            raise DuplicateConflict("classification pointer changed; refresh before retrying")
        if pair.active_consolidation_event_id is not None:
            raise DuplicateConflict("reverse the active consolidation before reclassifying")
        if comp_a.duplicate_of_id is not None or comp_b.duplicate_of_id is not None:
            raise DuplicateConflict("redirected endpoints cannot receive ordinary classification")

        ctx = policy or load_policy_context(eval_time=datetime.now(UTC))
        assessment = build_pair_assessment(db, a_id=a_id, b_id=b_id, policy=ctx)
        if not assessment["assessment_complete"]:
            raise DuplicateConflict(
                "assessment is incomplete: " + ", ".join(assessment["incomplete_reasons"])
            )
        if assessment["assessment_digest"] != assessment_digest:
            raise DuplicateConflict("assessment changed since review; refresh before deciding")
        valid_until_dt = _parse_iso_utc(assessment["valid_until"])
        if valid_until_dt is not None:
            coord.require_authorization_until(valid_until_dt)

        pair.review_revision = pair.review_revision + 1
        next_review_rev = pair.review_revision
        snapshot = {
            "schema_version": ASSESSMENT_SCHEMA_VERSION,
            "assessment_digest": assessment["assessment_digest"],
            "assessment_revisions": assessment["assessment_revisions"],
            "redirects": [comp_a.duplicate_of_id, comp_b.duplicate_of_id],
            "epoch_vector": assessment["epoch_vector"],
            "valid_until": assessment["valid_until"],
            "evaluated_at": assessment["evaluated_at"],
            "competitions": assessment["competitions"],
        }
        event = DuplicateDecisionEvent(
            candidate_a_id=a_id,
            candidate_b_id=b_id,
            competition_a_id=a_id,
            competition_b_id=b_id,
            administrator_id=actor.id,
            action=action,
            reason=clean_reason,
            expected_a_revision=expected_a,
            expected_b_revision=expected_b,
            resulting_a_revision=expected_a,
            resulting_b_revision=expected_b,
            event_schema_version=1,
            pair_review_revision=next_review_rev,
            assessment_snapshot=snapshot,
            evaluated_at=ctx.eval_time,
        )
        db.add(event)
        db.flush()
        pair.current_classification_event_id = event.id
        pair.review_state = action
        pair.reviewed_at = ctx.eval_time
        pair.review_note = clean_reason
        db.flush()
    return event


def consolidate(
    db: Session,
    *,
    a_id: int,
    b_id: int,
    admin,
    survivor_id: int,
    reason: str,
    expected_a: int,
    expected_b: int,
    expected_review_revision: int,
    classification_event_id: UUID,
    impact_token: str,
    policy: PolicyContext | None = None,
) -> DuplicateDecisionEvent:
    """Explicitly consolidate one pair using a valid ``classified_same`` and impact token."""
    _validate_pair(a_id, b_id)
    if type(survivor_id) is not int or survivor_id not in {a_id, b_id}:
        raise DuplicateConflict("select one member of this candidate pair as survivor")
    clean_reason = _reason(reason)
    if not isinstance(impact_token, str) or not impact_token.startswith("dup-impact-v1:"):
        raise DuplicateConflict("valid server-issued dup-impact-v1 token is required")
    source_id = b_id if survivor_id == a_id else a_id
    coord = _coordinate(db)
    from app.competition_changes.service import actor as validate_actor

    actor = validate_actor(db, admin, admin=True)
    ctx = policy or load_policy_context(eval_time=datetime.now(UTC))
    try:
        with canonical_write_pair(
            db,
            (a_id, b_id),
            expected_revisions={a_id: expected_a, b_id: expected_b},
            operation="consolidate",
            redirect_updates={source_id: survivor_id},
        ) as scope:
            competitions = scope["competitions"]
            comp_a, comp_b = competitions[a_id], competitions[b_id]
            pair = _lock_candidate(db, a_id, b_id)
            if pair.review_revision != expected_review_revision:
                raise DuplicateConflict(
                    "candidate review version is stale; refresh before retrying"
                )
            if pair.active_consolidation_event_id is not None:
                raise DuplicateConflict("candidate already has an active consolidation")
            if pair.current_classification_event_id != classification_event_id:
                raise DuplicateConflict("classification_event_id is not the latest classification")
            original_redirects = scope["original_redirects"]
            if original_redirects[a_id] is not None or original_redirects[b_id] is not None:
                raise DuplicateConflict("already redirected records cannot be consolidated")
            cls_event = db.get(DuplicateDecisionEvent, classification_event_id)
            if cls_event is None or cls_event.action != "classified_same":
                raise DuplicateConflict("consolidation requires a valid classified_same event")
            valid, reasons = evaluate_classification_validity(
                db,
                candidate=pair,
                event=cls_event,
                comp_a=comp_a,
                comp_b=comp_b,
                policy=ctx,
                redirect_overrides=original_redirects,
            )
            if not valid:
                raise DuplicateConflict(
                    "classification is no longer valid: " + ", ".join(reasons)
                )
            assessment = build_pair_assessment(
                db,
                a_id=a_id,
                b_id=b_id,
                policy=ctx,
                redirect_overrides=original_redirects,
            )
            if not assessment["assessment_complete"]:
                raise DuplicateConflict("assessment is incomplete; consolidation refused")
            valid_until_dt = _parse_iso_utc(assessment["valid_until"])
            if valid_until_dt is not None:
                coord.require_authorization_until(valid_until_dt)
            if (
                competitions[source_id].publication_state == "published"
                and competitions[survivor_id].publication_state != "published"
            ):
                raise DuplicateConflict(
                    "select the published competition as survivor to preserve visibility"
                )

            impact = compute_consolidation_impact(
                db,
                candidate=pair,
                classification_event_id=cls_event.id,
                source_id=source_id,
                survivor_id=survivor_id,
                assessment_digest=assessment["assessment_digest"],
                comp_a=comp_a,
                comp_b=comp_b,
                redirect_overrides=original_redirects,
            )
            if impact["token"] != impact_token:
                raise DuplicateConflict(
                    "impact confirmation token is stale; refresh and reconfirm"
                )
            pair.review_revision = pair.review_revision + 1
            transition = {
                "source_id": source_id,
                "survivor_id": survivor_id,
                "before_source_target": None,
                "after_source_target": survivor_id,
                "before_survivor_target": None,
                "after_survivor_target": None,
            }
            event = DuplicateDecisionEvent(
                candidate_a_id=a_id,
                candidate_b_id=b_id,
                competition_a_id=a_id,
                competition_b_id=b_id,
                administrator_id=actor.id,
                action="consolidated",
                reason=clean_reason,
                expected_a_revision=expected_a,
                expected_b_revision=expected_b,
                resulting_a_revision=expected_a + 1,
                resulting_b_revision=expected_b + 1,
                event_schema_version=1,
                pair_review_revision=pair.review_revision,
                classification_event_id=cls_event.id,
                impact_snapshot={"token": impact["token"], "impact": impact["snapshot"]},
                redirect_transition=transition,
                evaluated_at=ctx.eval_time,
            )
            db.add(event)
            db.flush()
            pair.active_consolidation_event_id = event.id
            pair.review_state = "consolidated"
            pair.reviewed_at = ctx.eval_time
            pair.review_note = clean_reason
            db.flush()
    except CoordinationError:
        raise
    except CanonicalMutationError as exc:
        raise DuplicateConflict(str(exc)) from exc
    return event


def decide(db: Session, **_kwargs):
    """Legacy combined decide is disabled; use separate classify() and consolidate()."""
    _coordinate(db)
    raise DuplicateConflict(
        "combined decision endpoint is deprecated; use classify and consolidate separately"
    )


def reverse(
    db: Session,
    *,
    event_id: UUID,
    admin,
    reason: str,
    expected_a: int,
    expected_b: int,
    expected_review_revision: int | None = None,
    impact_token: str | None = None,
) -> DuplicateDecisionEvent:
    """Reverse either a legacy consolidation (strict revision rules) or a v1 consolidation."""
    clean_reason = _reason(reason)
    _coordinate(db)
    if not isinstance(impact_token, str) or not impact_token.startswith("dup-reversal-impact-v1:"):
        raise DuplicateConflict("valid server-issued dup-reversal-impact-v1 token is required")
    from app.competition_changes.service import actor as validate_actor

    actor = validate_actor(db, admin, admin=True)
    event = db.get(DuplicateDecisionEvent, event_id)
    if event is None or event.action not in {"confirmed_same", "consolidated"}:
        raise DuplicateConflict("consolidation event unavailable")
    a_id, b_id = event.competition_a_id, event.competition_b_id
    is_legacy = event.event_schema_version is None
    if is_legacy and (expected_a, expected_b) != (
        event.resulting_a_revision,
        event.resulting_b_revision,
    ):
        raise DuplicateConflict("consolidation has subsequent competition changes")

    before = db.scalars(
        select(Competition).where(Competition.id.in_((a_id, b_id))).order_by(Competition.id)
    ).all()
    if len(before) != 2:
        raise DuplicateConflict("consolidated competition pair is unavailable")
    comp_before = {row.id: row for row in before}

    if not is_legacy:
        if not isinstance(event.redirect_transition, dict):
            raise DuplicateConflict("consolidation direction metadata is missing")
        source_id = event.redirect_transition.get("source_id")
        survivor_id = event.redirect_transition.get("survivor_id")
        if {source_id, survivor_id} != {a_id, b_id}:
            raise DuplicateConflict("consolidation direction does not match ordered pair")
        if comp_before[source_id].duplicate_of_id != survivor_id:
            raise DuplicateConflict("current redirect does not match consolidation direction")
    else:
        source_ids = [row.id for row in before if row.duplicate_of_id in (a_id, b_id)]
        if len(source_ids) != 1:
            raise DuplicateConflict("current redirect does not match the consolidation")
        source_id = source_ids[0]
        survivor_id = b_id if source_id == a_id else a_id

    eval_time = datetime.now(UTC)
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
            pair = _lock_candidate(db, a_id, b_id)
            if (
                expected_review_revision is not None
                and pair.review_revision != expected_review_revision
            ):
                raise DuplicateConflict(
                    "candidate review version is stale; refresh before retrying"
                )
            competitions = scope["competitions"]
            prior = scope["original_redirects"]
            target_id = prior[source_id]
            if target_id != survivor_id or competitions[target_id].duplicate_of_id is not None:
                raise DuplicateConflict("canonical target has since been consolidated")
            dependent = db.scalar(
                select(Competition.id).where(Competition.duplicate_of_id == source_id).limit(1)
            )
            if dependent is not None:
                raise DuplicateConflict("later dependent redirects make reversal unsafe")

            if is_legacy:
                if (expected_a, expected_b) != (
                    locked_event.resulting_a_revision,
                    locked_event.resulting_b_revision,
                ):
                    raise DuplicateConflict("consolidation has subsequent competition changes")
                other_decision = db.scalar(
                    select(DuplicateCandidate)
                    .where(
                        or_(
                            DuplicateCandidate.active_consolidation_event_id.is_not(None),
                            DuplicateCandidate.review_state == "confirmed_same",
                        ),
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
            else:
                if pair.active_consolidation_event_id != locked_event.id:
                    raise DuplicateConflict("event is not the active consolidation for this pair")

            rev_impact = compute_reversal_impact(
                db,
                candidate=pair,
                consolidation_event=locked_event,
                source_id=source_id,
                survivor_id=survivor_id,
                comp_a=competitions[a_id],
                comp_b=competitions[b_id],
                redirect_overrides=prior,
            )
            if rev_impact["token"] != impact_token:
                raise DuplicateConflict(
                    "reversal impact token is stale; refresh and reconfirm"
                )
            pair.review_revision = pair.review_revision + 1
            transition = {
                "source_id": source_id,
                "survivor_id": survivor_id,
                "before_source_target": survivor_id,
                "after_source_target": None,
                "before_survivor_target": None,
                "after_survivor_target": None,
            }
            reversal = DuplicateDecisionEvent(
                candidate_a_id=a_id,
                candidate_b_id=b_id,
                competition_a_id=a_id,
                competition_b_id=b_id,
                administrator_id=actor.id,
                action="reversed",
                reason=clean_reason,
                expected_a_revision=expected_a,
                expected_b_revision=expected_b,
                resulting_a_revision=expected_a + 1,
                resulting_b_revision=expected_b + 1,
                consolidation_event_id=locked_event.id,
                event_schema_version=1,
                pair_review_revision=pair.review_revision,
                impact_snapshot={"token": rev_impact["token"], "impact": rev_impact["snapshot"]},
                redirect_transition=transition,
                evaluated_at=eval_time,
            )
            db.add(reversal)
            db.flush()
            pair.active_consolidation_event_id = None
            pair.current_classification_event_id = None
            pair.review_state = "reversed"
            pair.reviewed_at = eval_time
            pair.review_note = clean_reason
            db.flush()
    except CoordinationError:
        raise
    except CanonicalMutationError as exc:
        raise DuplicateConflict(str(exc)) from exc
    return reversal
