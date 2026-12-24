from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.models import User
from app.database import get_db
from app.models import ParticipationEvent, ParticipationRecord
from app.pipeline import service
from app.pipeline.schemas import (
    CreateEntry,
    EntryPage,
    EntryResponse,
    HistoryPage,
    Status,
    UpdateEntry,
)

router = APIRouter(prefix="/me/pipeline", tags=["pipeline"])
UserDep = Annotated[User, Depends(get_current_user)]


def pipeline_db(db: Annotated[Session, Depends(get_db)], response: Response):
    response.headers["Cache-Control"] = "no-store"
    try:
        yield db
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Pipeline unavailable") from None


DB = Annotated[Session, Depends(pipeline_db)]


def serialize(record):
    # Canonical details are deliberately absent, including from retained history.
    return {
        key: getattr(record, key)
        for key in (
            "id",
            "competition_id",
            "status",
            "revision",
            "note",
            "archived_at",
            "created_at",
            "updated_at",
        )
    }


@router.post("", status_code=201, response_model=EntryResponse)
def create(payload: CreateEntry, db: DB, user: UserDep):
    return serialize(service.create(db, user.id, payload))


@router.get("", response_model=EntryPage)
def listing(
    db: DB,
    user: UserDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    status: Status | None = None,
    archived: bool = False,
):
    filters = [
        ParticipationRecord.user_id == user.id,
        ParticipationRecord.archived_at.is_not(None)
        if archived
        else ParticipationRecord.archived_at.is_(None),
    ]
    if status:
        filters.append(ParticipationRecord.status == status)
    total = db.scalar(select(func.count()).select_from(ParticipationRecord).where(*filters))
    rows = db.scalars(
        select(ParticipationRecord)
        .where(*filters)
        .order_by(ParticipationRecord.updated_at.desc(), ParticipationRecord.id.desc())
        .limit(limit)
        .offset(offset)
    ).all()
    return {
        "items": [serialize(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/{record_id}", response_model=EntryResponse)
def detail(record_id: UUID, db: DB, user: UserDep):
    return serialize(service.owned(db, user.id, record_id))


@router.patch("/{record_id}", response_model=EntryResponse)
def update(record_id: UUID, payload: UpdateEntry, db: DB, user: UserDep):
    return serialize(service.update(db, user.id, record_id, payload))


@router.get("/{record_id}/history", response_model=HistoryPage)
def history(
    record_id: UUID,
    db: DB,
    user: UserDep,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    service.owned(db, user.id, record_id)
    rows = db.scalars(
        select(ParticipationEvent)
        .where(ParticipationEvent.record_id == record_id)
        .order_by(ParticipationEvent.revision, ParticipationEvent.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return {
        "items": [
            {key: getattr(row, key) for key in ("id", "revision", "changes", "created_at")}
            for row in rows
        ],
        "limit": limit,
        "offset": offset,
    }


@router.delete("/{record_id}", status_code=204)
def delete(record_id: UUID, db: DB, user: UserDep, expected_revision: Annotated[int, Query(ge=0)]):
    record = service.owned(db, user.id, record_id, lock=True)
    if record.revision != expected_revision:
        raise HTTPException(409, "Stale pipeline revision")
    db.delete(record)
    service.commit(db)
    return Response(status_code=204)
