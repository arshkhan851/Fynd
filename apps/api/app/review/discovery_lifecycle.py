"""Admin discovery review using canonical writes and the existing change audit."""

from typing import Literal
from uuid import uuid4

from pydantic import model_validator
from sqlalchemy import select

from app.competition_changes import service as changes
from app.competition_changes.schemas import ApprovalDecision, Changes
from app.competition_coordination import enroll_session, require_coordination
from app.competition_mutations import canonical_write, guard_canonical_entry
from app.models import CompetitionChangeEvent, CompetitionChangeRequest, CompetitionSource


class DiscoveryDecision(ApprovalDecision):
    action: Literal["approve", "reject", "correct"]
    changes: Changes = Changes()

    @model_validator(mode="after")
    def content(self):
        has_changes = bool(self.changes.fields) or self.changes.categories is not None
        if (self.action == "correct") != has_changes:
            raise ValueError("Only corrections require field or category changes")
        return self


def apply(db, competition_id, user, payload):
    guard_canonical_entry(db)
    if not db.in_transaction():
        enroll_session(db)
    else:
        require_coordination(db)
    changes.actor(db, user, admin=True)
    with canonical_write(
        db, competition_id, expected_revision=payload.expected_revision, lifecycle_action="correct"
    ) as competition:
        if competition.publication_state != "unpublished":
            raise changes.ChangeConflict("Use published listing lifecycle requests for this record")
        if (
            db.scalar(
                select(CompetitionSource.id)
                .where(CompetitionSource.competition_id == competition_id)
                .limit(1)
            )
            is None
        ):
            raise changes.ChangeForbidden("Discovery source records required")
        last = db.scalar(
            select(CompetitionChangeEvent)
            .join(
                CompetitionChangeRequest,
                CompetitionChangeRequest.id == CompetitionChangeEvent.request_id,
            )
            .where(
                CompetitionChangeEvent.competition_id == competition_id,
                CompetitionChangeRequest.action == "review",
                CompetitionChangeEvent.new_status == "applied",
            )
            .order_by(CompetitionChangeEvent.after_revision.desc())
            .limit(1)
        )
        if payload.action != "correct" and last and last.after_revision == competition.revision:
            raise changes.ChangeConflict("This revision already has a discovery decision")
        before = changes.snapshot(db, competition)
        request = CompetitionChangeRequest(
            id=uuid4(),
            competition_id=competition_id,
            requester_user_id=user.id,
            requester_kind="admin",
            originating_submission_id=None,
            consent_snapshot=None,
            schema_version=1,
            action="correct" if payload.action == "correct" else "review",
            status="pending",
            base_revision=competition.revision,
            base_values=before,
            changes=payload.changes.model_dump(mode="json", exclude_unset=True)
            if payload.action == "correct"
            else {"decision": payload.action},
            reason=payload.reason,
        )
        db.add(request)
        db.flush()
        changes.event(db, request, user, None, "pending", payload.reason)
        changes.event(db, request, user, "pending", "under_review", payload.reason)
        if payload.action == "correct":
            changes._apply_content(db, competition, request, user)
        request.status = "applied"
        changes.event(
            db,
            request,
            user,
            "under_review",
            "applied",
            payload.reason,
            before=before,
            after=changes.snapshot(db, competition),
        )
        db.flush()
    return request


def history(db, competition_id):
    rows = db.execute(
        select(CompetitionChangeEvent, CompetitionChangeRequest)
        .join(
            CompetitionChangeRequest,
            CompetitionChangeRequest.id == CompetitionChangeEvent.request_id,
        )
        .where(CompetitionChangeEvent.competition_id == competition_id)
        .order_by(CompetitionChangeEvent.created_at, CompetitionChangeEvent.id)
    ).all()
    return [
        dict(
            id=e.id,
            actor=e.actor_user_id,
            timestamp=e.created_at,
            status=e.new_status,
            action=r.action,
            decision=r.changes.get("decision"),
            reason=e.reason,
            before=e.before_values,
            after=e.after_values,
            after_revision=e.after_revision,
        )
        for e, r in rows
    ]
