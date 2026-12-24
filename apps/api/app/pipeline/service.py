from datetime import UTC, datetime
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.competition_visibility import public_competition_visibility_predicate
from app.models import Competition, ParticipationEvent, ParticipationRecord


def owned(db, user_id, record_id, *, lock=False):
    query = select(ParticipationRecord).where(
        ParticipationRecord.id == record_id, ParticipationRecord.user_id == user_id
    )
    record = db.scalar(query.with_for_update() if lock else query)
    if record is None:
        raise HTTPException(404, "Pipeline entry not found")
    return record


def commit(db):
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Pipeline conflict; refresh and try again") from None
    except SQLAlchemyError:
        db.rollback()
        raise HTTPException(503, "Pipeline unavailable") from None


def create(db, user_id, payload):
    competition = db.scalar(
        select(Competition)
        .where(Competition.id == payload.competition_id, public_competition_visibility_predicate())
        .with_for_update(read=True)
    )
    if competition is None:
        raise HTTPException(404, "Competition not found")
    record = ParticipationRecord(
        id=uuid4(),
        user_id=user_id,
        competition_id=competition.id,
        status=payload.status,
        revision=0,
    )
    db.add(record)
    # Flush parent before inserting the FK-dependent event; both remain in one transaction.
    try:
        db.flush()
        db.add(
            ParticipationEvent(
                record_id=record.id,
                revision=0,
                changes={"status": {"before": None, "after": payload.status}},
            )
        )
        commit(db)
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "An active pipeline entry already exists") from None
    return record


def update(db, user_id, record_id, payload):
    record = owned(db, user_id, record_id, lock=True)
    if record.revision != payload.expected_revision:
        raise HTTPException(409, "Stale pipeline revision")
    changes = {}
    for field in ("status", "note", "archived"):
        if field not in payload.model_fields_set:
            continue
        value = getattr(payload, field)
        if field != "note" and value is None:
            raise HTTPException(422, "Status and archived cannot be null")
        previous = bool(record.archived_at) if field == "archived" else getattr(record, field)
        if previous != value:
            changes[field] = {"before": previous, "after": value}
    if not changes:
        return record
    for field, change in changes.items():
        if field == "archived":
            record.archived_at = datetime.now(UTC) if change["after"] else None
        else:
            setattr(record, field, change["after"])
    record.revision += 1
    record.updated_at = datetime.now(UTC)
    db.add(ParticipationEvent(record_id=record.id, revision=record.revision, changes=changes))
    commit(db)
    return record
