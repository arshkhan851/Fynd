"""Authenticated saved-opportunity endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, selectinload

from app.auth.dependencies import get_current_user
from app.auth.models import User
from app.competition_trust import trust
from app.competition_visibility import available_details, public_competition_visibility_predicate
from app.database import get_db
from app.models import Competition, SavedCompetition
from app.saved_opportunities.schemas import (
    SavedOpportunityItem,
    SavedOpportunityListResponse,
    SavedOpportunityMutationResponse,
)

router = APIRouter(prefix="/saved-opportunities", tags=["saved-opportunities"])


def _raise_database_unavailable(db: Session) -> None:
    try:
        db.rollback()
    except SQLAlchemyError:
        pass
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"status": "unavailable"},
    ) from None


@router.get("", response_model=SavedOpportunityListResponse)
def list_saved_opportunities(
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    competition_id: Annotated[list[int] | None, Query(max_length=50)] = None,
) -> SavedOpportunityListResponse:
    if competition_id is not None and (
        len(competition_id) > 50
        or any(item < 1 for item in competition_id)
        or len(set(competition_id)) != len(competition_id)
    ):
        raise HTTPException(
            status_code=422,
            detail="competition_id values must be distinct positive IDs",
        )

    filters = [SavedCompetition.user_id == current_user.id]
    if competition_id is not None:
        filters.append(SavedCompetition.competition_id.in_(competition_id))
    try:
        total = (
            db.scalar(
                select(func.count())
                .select_from(SavedCompetition)
                .join(Competition, Competition.id == SavedCompetition.competition_id)
                .where(*filters)
            )
            or 0
        )
        rows = db.execute(
            select(SavedCompetition, Competition)
            .join(Competition, Competition.id == SavedCompetition.competition_id)
            .where(*filters)
            .options(selectinload(Competition.sources))
            .order_by(SavedCompetition.created_at.desc(), Competition.id.desc())
            .limit(limit)
            .offset(offset)
        ).all()
    except SQLAlchemyError:
        _raise_database_unavailable(db)
    return SavedOpportunityListResponse(
        items=[
            SavedOpportunityItem(
                **trust(competition, competition.sources),
                competition_id=competition.id,
                title=competition.title
                if available_details(competition)
                else "Unavailable opportunity",
                format=competition.format if available_details(competition) else None,
                event_starts_on=competition.event_starts_on
                if available_details(competition)
                else None,
                event_starts_at=competition.event_starts_at
                if available_details(competition)
                else None,
                registration_deadline_on=competition.registration_deadline_on
                if available_details(competition)
                else None,
                registration_deadline_at=competition.registration_deadline_at
                if available_details(competition)
                else None,
                saved_at=saved.created_at,
            )
            for saved, competition in rows
        ],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.put(
    "/{competition_id}",
    response_model=SavedOpportunityMutationResponse,
    status_code=status.HTTP_200_OK,
)
def save_opportunity(
    competition_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> SavedOpportunityMutationResponse:
    try:
        competition = db.scalar(
            select(Competition)
            .where(
                Competition.id == competition_id,
                public_competition_visibility_predicate(),
            )
            .with_for_update(read=True)
        )
        if competition is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Competition not found"
            )

        statement = (
            insert(SavedCompetition)
            .values(user_id=current_user.id, competition_id=competition_id)
            .on_conflict_do_nothing(
                index_elements=[SavedCompetition.user_id, SavedCompetition.competition_id]
            )
        )
        db.execute(statement)
        db.commit()
    except SQLAlchemyError:
        _raise_database_unavailable(db)
    return SavedOpportunityMutationResponse(competition_id=competition_id, saved=True)


@router.delete("/{competition_id}", response_model=SavedOpportunityMutationResponse)
def remove_saved_opportunity(
    competition_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    db: Annotated[Session, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> SavedOpportunityMutationResponse:
    try:
        db.execute(
            SavedCompetition.__table__.delete().where(
                SavedCompetition.user_id == current_user.id,
                SavedCompetition.competition_id == competition_id,
            )
        )
        db.commit()
    except SQLAlchemyError:
        _raise_database_unavailable(db)
    return SavedOpportunityMutationResponse(competition_id=competition_id, saved=False)
