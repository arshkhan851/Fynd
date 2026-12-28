"""Authenticated lifecycle endpoints. No public exposure of request snapshots."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    get_coordinated_current_user,
    get_current_user,
    require_admin,
    require_coordinated_admin,
)
from app.auth.models import User
from app.competition_changes import service
from app.competition_changes.schemas import (
    ApprovalDecision,
    OwnerChangeRequest,
    parse_change_request,
)
from app.competition_mutations import CanonicalMutationError, guard_canonical_entry
from app.database import get_coordinated_db, get_db
from app.models import (
    Competition,
    CompetitionChangeEvent,
    CompetitionChangeRequest,
    OrganizerSubmission,
)

router = APIRouter(tags=["competition-changes"])
DB = Annotated[Session, Depends(get_db)]
Owner = Annotated[User, Depends(get_current_user)]
Admin = Annotated[User, Depends(require_admin)]
CoordinatedDB = Annotated[Session, Depends(get_coordinated_db)]
CoordinatedOwner = Annotated[User, Depends(get_coordinated_current_user)]
CoordinatedAdmin = Annotated[User, Depends(require_coordinated_admin)]


def response(db, row):
    competition = db.get(Competition, row.competition_id)
    events = db.scalars(
        select(CompetitionChangeEvent)
        .where(CompetitionChangeEvent.request_id == row.id)
        .order_by(CompetitionChangeEvent.created_at, CompetitionChangeEvent.id)
    ).all()
    return jsonable_encoder(
        dict(
            id=row.id,
            competition_id=row.competition_id,
            action=row.action,
            status=row.status,
            base_revision=row.base_revision,
            current_revision=competition.revision,
            stale=row.base_revision != competition.revision
            and row.status in {"pending", "under_review"},
            base_values=row.base_values,
            current_values=service.snapshot(db, competition),
            changes=row.changes,
            reason=row.reason,
            events=[
                dict(
                    status=e.new_status,
                    reason=e.reason,
                    created_at=e.created_at,
                    before_revision=e.before_revision,
                    after_revision=e.after_revision,
                )
                for e in events
            ],
        )
    )


def translate(exc):
    if isinstance(exc, service.ChangeForbidden):
        return HTTPException(403, str(exc))
    if isinstance(exc, (service.ChangeConflict, CanonicalMutationError)):
        return HTTPException(409, str(exc))
    return HTTPException(
        422, "Invalid change request" if isinstance(exc, ValidationError) else str(exc)
    )


@router.get("/competition-changes/managed")
def managed(db: DB, user: Owner, offset: Annotated[int, Query(ge=0)] = 0):
    ids = select(OrganizerSubmission.approved_competition_id).where(
        service.management_filter(user), OrganizerSubmission.status == "approved"
    )
    rows = db.scalars(
        select(Competition)
        .where(Competition.id.in_(ids))
        .order_by(Competition.id)
        .offset(offset)
        .limit(50)
    ).all()
    return [dict(id=c.id, revision=c.revision, values=service.snapshot(db, c)) for c in rows]


async def _read_owner_change_request(request: Request) -> OwnerChangeRequest:
    """Stream and validate the bounded payload before acquiring the global gate."""
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 65536:
            raise HTTPException(413, "Change request is too large")
    try:
        return parse_change_request(bytes(raw), owner=True)
    except ValueError as exc:
        raise translate(exc) from None


@router.post("/competitions/{competition_id}/change-requests", status_code=201)
def create(
    competition_id: int,
    payload: Annotated[OwnerChangeRequest, Depends(_read_owner_change_request)],
    db: CoordinatedDB,
    user: CoordinatedOwner,
):
    guard_canonical_entry(db)
    try:
        row = service.create_request(db, competition_id, user, payload)
        result = response(db, row)
        db.commit()
        return result
    except ValueError as exc:
        db.rollback()
        raise translate(exc) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Change request unavailable") from None


@router.get("/competition-changes/me")
def mine(db: DB, user: Owner, offset: Annotated[int, Query(ge=0)] = 0):
    ids = select(OrganizerSubmission.approved_competition_id).where(
        service.management_filter(user), OrganizerSubmission.status == "approved"
    )
    rows = db.scalars(
        select(CompetitionChangeRequest)
        .where(
            CompetitionChangeRequest.requester_user_id == user.id,
            CompetitionChangeRequest.competition_id.in_(ids),
        )
        .order_by(CompetitionChangeRequest.created_at.desc(), CompetitionChangeRequest.id)
        .offset(offset)
        .limit(50)
    ).all()
    return [response(db, r) for r in rows]


@router.get("/admin/competition-changes")
def queue(db: DB, admin: Admin, offset: Annotated[int, Query(ge=0)] = 0):
    rows = db.scalars(
        select(CompetitionChangeRequest)
        .order_by(CompetitionChangeRequest.created_at.desc(), CompetitionChangeRequest.id)
        .offset(offset)
        .limit(50)
    ).all()
    return [response(db, r) for r in rows]


def decision(db, request_id, user, action, payload):
    guard_canonical_entry(db)
    try:
        row = service.decide(
            db,
            request_id,
            user,
            action,
            expected_revision=payload.expected_revision,
            reason=payload.reason,
        )
        result = response(db, row)
        db.commit()
        return result
    except ValueError as exc:
        db.rollback()
        raise translate(exc) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Decision could not be completed") from None


@router.post("/admin/competition-changes/{request_id}/{action}")
def admin_decision(
    request_id: UUID,
    action: str,
    payload: ApprovalDecision,
    db: CoordinatedDB,
    admin: CoordinatedAdmin,
):
    if action not in {"start-review", "approve", "reject"}:
        raise HTTPException(404, "Unknown action")
    return decision(db, request_id, admin, action, payload)


@router.post("/competition-changes/{request_id}/withdraw")
def withdraw(
    request_id: UUID,
    payload: ApprovalDecision,
    db: CoordinatedDB,
    user: CoordinatedOwner,
):
    return decision(db, request_id, user, "withdraw", payload)
