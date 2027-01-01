from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    require_admin,
    require_coordinated_admin,
    require_duplicate_review_admin,
)
from app.auth.models import User
from app.competition_changes import service as change_service
from app.competition_coordination import CoordinationError
from app.database import get_coordinated_db, get_db, get_duplicate_review_db
from app.discovery.registry import RegistryError
from app.models import Competition, CompetitionSource, EvidenceReviewEvent, FieldEvidence
from app.review import discovery_lifecycle, duplicates
from app.review.discovery_lifecycle import DiscoveryDecision
from app.review.schemas import (
    DuplicateClassificationRequest,
    DuplicateConsolidationRequest,
    DuplicateDecisionRequest,
    DuplicateReversalRequest,
    EvidenceAcceptanceRequest,
    EvidenceDetailResponse,
    EvidenceMutationResponse,
    PendingEvidenceResponse,
)
from app.review.service import (
    ReviewError,
    accept_evidence,
    get_competition_detail,
    get_evidence_detail,
    list_pending_evidence,
    reject_evidence,
)

router = APIRouter(prefix="/admin/evidence", tags=["admin-evidence-review"])
duplicate_router = APIRouter(prefix="/admin/duplicates", tags=["admin-duplicate-review"])


@duplicate_router.get("")
def list_duplicate_candidates(
    db: Annotated[Session, Depends(get_duplicate_review_db)],
    _admin: Annotated[User, Depends(require_duplicate_review_admin)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    return duplicates.pending_candidates(db, limit=limit, offset=offset)


@duplicate_router.get("/{a_id}/{b_id}")
def get_duplicate_candidate(
    a_id: Annotated[int, Path(ge=1)],
    b_id: Annotated[int, Path(ge=1)],
    db: Annotated[Session, Depends(get_duplicate_review_db)],
    _admin: Annotated[User, Depends(require_duplicate_review_admin)],
):
    try:
        return duplicates.candidate_detail(db, a_id=a_id, b_id=b_id)
    except duplicates.DuplicateConflict as exc:
        raise HTTPException(404, str(exc)) from None


@duplicate_router.post("/{a_id}/{b_id}/classify")
def classify_duplicate_candidate(
    a_id: Annotated[int, Path(ge=1)],
    b_id: Annotated[int, Path(ge=1)],
    payload: DuplicateClassificationRequest,
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
):
    try:
        event = duplicates.classify(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            action=payload.action,
            reason=payload.reason,
            expected_a=payload.expected_a_revision,
            expected_b=payload.expected_b_revision,
            expected_review_revision=payload.expected_review_revision,
            expected_classification_event_id=payload.expected_classification_event_id,
            assessment_digest=payload.assessment_digest,
        )
        db.commit()
        return {
            "status": "recorded",
            "event_id": event.id,
            "action": event.action,
            "pair_review_revision": event.pair_review_revision,
        }
    except CoordinationError as exc:
        db.rollback()
        raise HTTPException(503, exc.category.value) from None
    except duplicates.DuplicateConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except change_service.ChangeForbidden:
        db.rollback()
        raise HTTPException(403, "Active administrator access is required") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Duplicate classification could not be recorded") from None


@duplicate_router.post("/{a_id}/{b_id}/consolidate")
def consolidate_duplicate_candidate(
    a_id: Annotated[int, Path(ge=1)],
    b_id: Annotated[int, Path(ge=1)],
    payload: DuplicateConsolidationRequest,
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
):
    try:
        event = duplicates.consolidate(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            survivor_id=payload.survivor_competition_id,
            reason=payload.reason,
            expected_a=payload.expected_a_revision,
            expected_b=payload.expected_b_revision,
            expected_review_revision=payload.expected_review_revision,
            classification_event_id=payload.classification_event_id,
            impact_token=payload.impact_token,
        )
        db.commit()
        return {
            "status": "recorded",
            "event_id": event.id,
            "action": event.action,
            "pair_review_revision": event.pair_review_revision,
        }
    except CoordinationError as exc:
        db.rollback()
        raise HTTPException(503, exc.category.value) from None
    except duplicates.DuplicateConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except change_service.ChangeForbidden:
        db.rollback()
        raise HTTPException(403, "Active administrator access is required") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Duplicate consolidation could not be recorded") from None


@duplicate_router.post("/{a_id}/{b_id}/decision")
def decide_duplicate_candidate(
    a_id: Annotated[int, Path(ge=1)],
    b_id: Annotated[int, Path(ge=1)],
    payload: DuplicateDecisionRequest,
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
):
    try:
        event = duplicates.decide(
            db,
            a_id=a_id,
            b_id=b_id,
            admin=admin,
            action=payload.action,
            reason=payload.reason,
            expected_a=payload.expected_a_revision,
            expected_b=payload.expected_b_revision,
            canonical_id=payload.canonical_competition_id,
        )
        db.commit()
        return {"status": "recorded", "event_id": event.id, "action": event.action}
    except CoordinationError as exc:
        db.rollback()
        raise HTTPException(503, exc.category.value) from None
    except duplicates.DuplicateConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except change_service.ChangeForbidden:
        db.rollback()
        raise HTTPException(403, "Active administrator access is required") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Duplicate decision could not be recorded") from None


@duplicate_router.post("/events/{event_id}/reverse")
def reverse_duplicate_consolidation(
    event_id: Annotated[str, Path()],
    payload: DuplicateReversalRequest,
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
):
    from uuid import UUID

    try:
        parsed_event_id = UUID(event_id)
    except ValueError:
        raise HTTPException(422, "event_id must be a UUID") from None
    try:
        event = duplicates.reverse(
            db,
            event_id=parsed_event_id,
            admin=admin,
            reason=payload.reason,
            expected_a=payload.expected_a_revision,
            expected_b=payload.expected_b_revision,
            expected_review_revision=payload.expected_review_revision,
            impact_token=payload.impact_token,
        )
        db.commit()
        return {
            "status": "recorded",
            "event_id": event.id,
            "action": event.action,
            "pair_review_revision": event.pair_review_revision,
        }
    except CoordinationError as exc:
        db.rollback()
        raise HTTPException(503, exc.category.value) from None
    except duplicates.DuplicateConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except change_service.ChangeForbidden:
        db.rollback()
        raise HTTPException(403, "Active administrator access is required") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Duplicate reversal could not be recorded") from None


@router.post("/competitions/{competition_id}/decision")
def decide_discovery(
    competition_id: Annotated[int, Path(ge=1)],
    payload: "DiscoveryDecision",
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
):
    try:
        discovery_lifecycle.apply(db, competition_id, admin, payload)
        db.commit()
        return {"status": "recorded"}
    except (ReviewError, change_service.ChangeConflict) as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    except change_service.ChangeForbidden:
        db.rollback()
        raise HTTPException(403, "Administrator and discovery source access required") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from None
    except Exception:
        db.rollback()
        raise HTTPException(503, "Decision could not be recorded") from None


@router.get("/competitions/{competition_id}/history")
def discovery_history(
    competition_id: Annotated[int, Path(ge=1)],
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[User, Depends(require_admin)],
):
    evidence_events = db.execute(
        select(EvidenceReviewEvent, FieldEvidence)
        .join(FieldEvidence, FieldEvidence.id == EvidenceReviewEvent.evidence_id)
        .where(FieldEvidence.competition_id == competition_id)
        .order_by(EvidenceReviewEvent.created_at, EvidenceReviewEvent.id)
    ).all()
    return {
        "changes": discovery_lifecycle.history(db, competition_id),
        "evidence": [
            dict(
                id=e.id,
                actor=e.reviewer_user_id,
                timestamp=e.created_at,
                action=e.action,
                field=f.field_name,
                previous=e.previous_state,
                resulting=e.new_state,
            )
            for e, f in evidence_events
        ],
    }


@router.get("/competitions")
def discovery_queue(
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[User, Depends(require_admin)],
    offset: Annotated[int, Query(ge=0)] = 0,
):
    rows = db.scalars(
        select(Competition)
        .where(Competition.id.in_(select(CompetitionSource.competition_id)))
        .order_by(Competition.id.desc())
        .offset(offset)
        .limit(26)
    ).all()
    return {
        "items": [
            {
                "id": c.id,
                "title": c.title,
                "revision": c.revision,
                "publication_state": c.publication_state,
            }
            for c in rows[:25]
        ],
        "has_more": len(rows) > 25,
    }


@router.get("/competitions/{competition_id}")
def discovery_detail(
    competition_id: Annotated[int, Path(ge=1)],
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[User, Depends(require_admin)],
):
    try:
        return get_competition_detail(db, competition_id)
    except ReviewError as exc:
        raise _review_error(exc) from exc


def _review_error(exc: ReviewError) -> HTTPException:
    message = str(exc)
    if "was not found" in message or "no longer exists" in message:
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=message)
    if "is already" in message or "revision" in message:
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=message)
    if isinstance(exc.__cause__, RegistryError):
        if "not registered" in message.lower() or "internal_review refused:" in message.lower():
            return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=message)
        return HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Evidence review authorization registry is unavailable",
        )
    if any(
        marker in message.lower()
        for marker in (
            "not registered",
            "refused",
            "permission",
            "trusted registry identity",
            "not allowed for internal review",
            "reviewer",
        )
    ):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=message)
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=message)


def _mutation_response(evidence: FieldEvidence) -> EvidenceMutationResponse:
    return EvidenceMutationResponse(
        evidence_id=evidence.id,
        competition_id=evidence.competition_id,
        field_name=evidence.field_name,
        field_key=evidence.field_key,
        review_state=evidence.review_state,
        reviewed_at=evidence.reviewed_at,
    )


@router.get("", response_model=PendingEvidenceResponse)
def list_admin_evidence(
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[User, Depends(require_admin)],
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    field_name: Annotated[str | None, Query(alias="field")] = None,
) -> PendingEvidenceResponse:
    items = list_pending_evidence(db, limit=limit, field_name=field_name)
    return PendingEvidenceResponse(items=items, limit=limit, field=field_name)


@router.get("/{evidence_id}", response_model=EvidenceDetailResponse)
def get_admin_evidence(
    evidence_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    db: Annotated[Session, Depends(get_db)],
    _admin: Annotated[User, Depends(require_admin)],
) -> EvidenceDetailResponse:
    try:
        return EvidenceDetailResponse(**get_evidence_detail(db, evidence_id))
    except ReviewError as exc:
        raise _review_error(exc) from exc


@router.post("/{evidence_id}/accept", response_model=EvidenceMutationResponse)
def accept_admin_evidence(
    payload: EvidenceAcceptanceRequest,
    evidence_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
) -> EvidenceMutationResponse:
    try:
        evidence = accept_evidence(
            db, evidence_id, reviewer=admin, expected_revision=payload.expected_revision
        )
        response = _mutation_response(evidence)
        db.commit()
    except ReviewError as exc:
        db.rollback()
        raise _review_error(exc) from exc
    except Exception:
        db.rollback()
        raise HTTPException(503, "Evidence decision could not be recorded") from None
    return response


@router.post("/{evidence_id}/reject", response_model=EvidenceMutationResponse)
def reject_admin_evidence(
    evidence_id: Annotated[int, Path(ge=1, le=9_223_372_036_854_775_807)],
    db: Annotated[Session, Depends(get_coordinated_db)],
    admin: Annotated[User, Depends(require_coordinated_admin)],
) -> EvidenceMutationResponse:
    try:
        evidence = reject_evidence(db, evidence_id, reviewer=admin)
        response = _mutation_response(evidence)
        db.commit()
    except ReviewError as exc:
        db.rollback()
        raise _review_error(exc) from exc
    except Exception:
        db.rollback()
        raise HTTPException(503, "Evidence decision could not be recorded") from None
    return response
