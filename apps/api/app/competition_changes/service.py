"""Reviewed lifecycle changes. Callers own commit/rollback; competition locks come first."""

from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import or_, select

from app.auth.models import User
from app.competition_changes.schemas import AdminChangeRequest, OwnerChangeRequest
from app.competition_coordination import enroll_session, require_coordination
from app.competition_mutations import canonical_write, guard_canonical_entry, write_canonical_fields
from app.models import (
    Category,
    Competition,
    CompetitionCategory,
    CompetitionChangeEvent,
    CompetitionChangeRequest,
    CompetitionSource,
    EvidenceReviewEvent,
    FieldEvidence,
    OrganizerProfileMember,
    OrganizerSubmission,
)
from app.review.service import _validate_date_evidence
from app.submissions.consent import (
    CURRENT_CONSENT_DECLARATION_TEXT,
    CURRENT_CONSENT_DECLARATION_VERSION,
)


class ChangeConflict(ValueError):
    pass


class ChangeForbidden(ValueError):
    pass


def management_filter(user):
    return or_(
        OrganizerSubmission.submitter_user_id == user.id,
        OrganizerSubmission.organizer_profile_id.in_(
            select(OrganizerProfileMember.organizer_profile_id).where(
                OrganizerProfileMember.user_id == user.id,
                OrganizerProfileMember.role.in_(("owner", "manager")),
            )
        ),
    )


def owner_submission(db, competition_id, user):
    row = db.scalar(
        select(OrganizerSubmission)
        .where(
            OrganizerSubmission.approved_competition_id == competition_id,
            OrganizerSubmission.status == "approved",
            management_filter(user),
        )
        .order_by(OrganizerSubmission.id)
        .limit(1)
    )
    if row is None:
        raise ChangeForbidden("Competition management access required")
    return row


def actor(db, user, *, admin=False):
    current = db.scalar(select(User).where(User.id == user.id, User.is_active.is_(True)))
    if current is None or (admin and not current.is_admin):
        raise ChangeForbidden("Active administrator required" if admin else "Sign in required")
    return current


FIELDS = (
    "title",
    "description",
    "eligibility_summary",
    "official_url",
    "registration_url",
    "registration_deadline_on",
    "registration_deadline_at",
    "event_starts_on",
    "event_starts_at",
    "event_ends_on",
    "event_ends_at",
    "event_timezone",
    "format",
)


def snapshot(db, competition):
    values = {key: getattr(competition, key) for key in FIELDS}
    values = {k: v.isoformat() if hasattr(v, "isoformat") else v for k, v in values.items()}
    links = db.scalars(
        select(CompetitionCategory)
        .where(CompetitionCategory.competition_id == competition.id)
        .order_by(CompetitionCategory.category_id)
    ).all()
    values["categories"] = {
        "ids": [x.category_id for x in links],
        "primary_id": next((x.category_id for x in links if x.is_primary), None),
    }
    values["publication_state"] = competition.publication_state
    return values


def validate_transition(state, action):
    allowed = {
        "correct": {"published", "cancelled", "removed"},
        "cancel": {"published"},
        "remove": {"published", "cancelled"},
        "restore": {"cancelled", "removed"},
    }
    if state not in allowed[action]:
        raise ChangeConflict("Action is not permitted in the current publication state")


def event(db, request, user, previous, new, reason, *, before=None, after=None):
    db.add(
        CompetitionChangeEvent(
            request_id=request.id,
            competition_id=request.competition_id,
            actor_user_id=user.id,
            actor_kind="admin" if user.is_admin else "owner",
            previous_status=previous,
            new_status=new,
            reason=reason,
            before_revision=request.base_revision if new == "applied" else None,
            after_revision=request.base_revision + 1 if new == "applied" else None,
            before_values=before,
            after_values=after,
        )
    )


def create_request(db, competition_id, user, payload):
    guard_canonical_entry(db)
    if not db.in_transaction():
        enroll_session(db)
    else:
        require_coordination(db)
    actor(db, user)
    with db.begin_nested():
        competition = db.scalar(
            select(Competition)
            .where(Competition.id == competition_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if competition is None:
            raise ChangeForbidden("Competition management access required")
        submission = owner_submission(db, competition_id, user)
        if competition.revision != payload.base_revision:
            raise ChangeConflict("Competition revision is stale; reload and submit a new request")
        validate_transition(competition.publication_state, payload.action)
        if (
            db.scalar(
                select(CompetitionChangeRequest.id).where(
                    CompetitionChangeRequest.competition_id == competition_id,
                    CompetitionChangeRequest.status.in_(("pending", "under_review")),
                )
            )
            is not None
        ):
            raise ChangeConflict("An open change request already exists for this competition")
        consent = payload.consent
        if consent is not None and (
            consent.declaration_version != CURRENT_CONSENT_DECLARATION_VERSION
            or consent.declaration_text != CURRENT_CONSENT_DECLARATION_TEXT
        ):
            raise ValueError("Accept the current permission declaration")
        request = CompetitionChangeRequest(
            id=uuid4(),
            competition_id=competition_id,
            requester_user_id=user.id,
            requester_kind="owner",
            originating_submission_id=submission.id,
            action=payload.action,
            status="pending",
            schema_version=1,
            base_revision=payload.base_revision,
            base_values=snapshot(db, competition),
            changes=payload.changes.model_dump(mode="json", exclude_unset=True),
            reason=payload.reason,
            consent_snapshot=consent.model_dump() if consent else None,
        )
        db.add(request)
        db.flush()
        event(db, request, user, None, "pending", payload.reason)
        db.flush()
        return request


def _apply_content(db, competition, request, admin):
    require_coordination(db)
    values = dict(
            schema_version=1,
            action=request.action,
            base_revision=request.base_revision,
            reason=request.reason,
            changes=request.changes,
        )
    if request.requester_kind == "owner":
        values["consent"] = request.consent_snapshot
    payload = (OwnerChangeRequest if request.requester_kind == "owner"
               else AdminChangeRequest).model_validate(values)
    updates = {}
    for operation in payload.changes.fields:
        if operation.op == "clear":
            updates[operation.field] = None
        elif operation.field in {"registration_deadline", "event_starts", "event_ends"}:
            value, precision = _validate_date_evidence(
                operation.value.model_dump(exclude_unset=True), operation.field
            )
            updates[operation.field + "_on"] = value if precision == "on" else None
            updates[operation.field + "_at"] = value if precision == "at" else None
        else:
            updates[operation.field] = operation.value

    def resulting(key):
        return updates.get(key, getattr(competition, key))

    start_precision = (
        "on" if resulting("event_starts_on") else "at" if resulting("event_starts_at") else None
    )
    end_precision = (
        "on" if resulting("event_ends_on") else "at" if resulting("event_ends_at") else None
    )
    if start_precision and end_precision and start_precision != end_precision:
        raise ValueError("Mixed date precision requires resolution")
    for suffix in ("on", "at"):
        start, end = resulting("event_starts_" + suffix), resulting("event_ends_" + suffix)
        if start and end and end < start:
            raise ValueError("Event end precedes start")
    categories = payload.changes.categories
    if categories is not None:
        found = db.scalars(select(Category).where(Category.id.in_(categories.ids))).all()
        if {x.id for x in found} != set(categories.ids):
            raise ValueError("Unknown category")
    changed_fields = {x.field for x in payload.changes.fields}
    if categories is not None:
        changed_fields.add("category")
    selected = db.scalars(
        select(FieldEvidence)
        .where(
            FieldEvidence.competition_id == competition.id,
            FieldEvidence.field_name.in_(changed_fields),
            FieldEvidence.review_state == "selected",
        )
        .order_by(FieldEvidence.id)
        .with_for_update()
    ).all()
    for evidence in selected:
        write_canonical_fields(evidence, {"review_state": "superseded"}, session=db)
        db.add(
            EvidenceReviewEvent(
                evidence_id=evidence.id,
                reviewer_user_id=admin.id,
                action="superseded",
                previous_state="selected",
                new_state="superseded",
            )
        )
    db.flush()
    write_canonical_fields(competition, updates, session=db)
    if categories is not None:
        links = db.scalars(
            select(CompetitionCategory)
            .where(CompetitionCategory.competition_id == competition.id)
            .order_by(CompetitionCategory.category_id)
            .with_for_update()
        ).all()
        for link in links:
            write_canonical_fields(link, {}, session=db, delete=True)
        db.flush()
        for category in found:
            fields = dict(
                competition_id=competition.id,
                category_id=category.id,
                is_primary=category.id == categories.primary_id,
            )
            write_canonical_fields(CompetitionCategory(**fields), fields, session=db, insert=True)
    if changed_fields:
        # A new manual source preserves prior provenance; request/audit stores the accepted consent.
        source = CompetitionSource(competition_id=competition.id, source_kind="manual")
        db.add(source)
        db.flush()
        observations = [
            (
                x.field,
                "",
                {
                    x.field: None
                    if x.op == "clear"
                    else x.value.model_dump(exclude_unset=True)
                    if hasattr(x.value, "model_dump")
                    else x.value
                },
            )
            for x in payload.changes.fields
            if x.op != "clear"
        ]
        if categories is not None:
            observations.extend(
                ("category", x.slug, {"slug": x.slug, "is_primary": x.id == categories.primary_id})
                for x in found
            )
        for field, key, value in observations:
            evidence = FieldEvidence(
                competition_id=competition.id,
                source_id=source.id,
                field_name=field,
                field_key=key,
                observed_value=value,
                evidence_excerpt=f"Approved change request {request.id}",
                review_state="candidate",
            )
            db.add(evidence)
            db.flush()
            write_canonical_fields(
                evidence, {"review_state": "selected", "reviewed_at": datetime.now(UTC)}, session=db
            )
            db.add(
                EvidenceReviewEvent(
                    evidence_id=evidence.id,
                    reviewer_user_id=admin.id,
                    action="accepted",
                    previous_state="candidate",
                    new_state="selected",
                )
            )
            db.flush()


def decide(db, request_id, user, decision, *, expected_revision=None, reason):
    guard_canonical_entry(db)
    if not db.in_transaction():
        enroll_session(db)
    else:
        require_coordination(db)
    actor(db, user, admin=decision != "withdraw")
    if not reason.strip() or len(reason) > 2000:
        raise ValueError("A decision reason of 1–2000 characters is required")
    cid = db.scalar(
        select(CompetitionChangeRequest.competition_id).where(
            CompetitionChangeRequest.id == request_id
        )
    )
    if cid is None:
        raise ChangeForbidden("Request unavailable")
    with db.begin_nested():
        competition = db.scalar(
            select(Competition)
            .where(Competition.id == cid)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        request = db.scalar(
            select(CompetitionChangeRequest)
            .where(CompetitionChangeRequest.id == request_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if decision == "withdraw":
            owner_submission(db, cid, user)
            if request.requester_user_id != user.id:
                raise ChangeForbidden("Only the requester may withdraw this request")
        previous = request.status
        required = {
            "start-review": {"pending"},
            "reject": {"under_review"},
            "approve": {"under_review"},
            "withdraw": {"pending", "under_review"},
        }
        if previous not in required[decision]:
            raise ChangeConflict("Request has already changed; reload it")
        if decision != "approve":
            request.status = {
                "start-review": "under_review",
                "reject": "rejected",
                "withdraw": "withdrawn",
            }[decision]
            event(db, request, user, previous, request.status, reason)
        else:
            if type(expected_revision) is not int or expected_revision != request.base_revision:
                raise ChangeConflict("Decision must use the request's base revision")
            if competition.revision != expected_revision:
                raise ChangeConflict(
                    "Request is stale; withdraw/reject it and create a new request"
                )
            validate_transition(competition.publication_state, request.action)
            # Recheck ownership and consent at application time, not only at request creation.
            requester = db.get(User, request.requester_user_id)
            actor(db, requester)
            owner_submission(db, cid, requester)
            before = snapshot(db, competition)
            with canonical_write(
                db, cid, expected_revision=expected_revision, lifecycle_action=request.action
            ) as competition:
                _apply_content(db, competition, request, user)
                if request.action != "correct":
                    state = {"cancel": "cancelled", "remove": "removed", "restore": "published"}[
                        request.action
                    ]
                    write_canonical_fields(
                        competition,
                        {
                            "publication_state": state,
                            "is_published": state in {"published", "cancelled"},
                        },
                        session=db,
                    )
                request.status = "applied"
                event(
                    db,
                    request,
                    user,
                    previous,
                    "applied",
                    reason,
                    before=before,
                    after=snapshot(db, competition),
                )
        db.flush()
        return request
