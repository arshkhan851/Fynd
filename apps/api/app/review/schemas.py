from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator


class PendingEvidenceItem(BaseModel):
    evidence_id: int
    competition_id: int
    canonical_title: str | None
    field_name: str
    field_key: str
    category_name: str | None
    category_slug: str | None
    observed_value: dict[str, Any]
    evidence_excerpt: str | None
    observed_at: datetime
    source_url: str | None
    publisher: str | None


class PendingEvidenceResponse(BaseModel):
    items: list[PendingEvidenceItem]
    limit: int
    field: str | None


class EvidenceReviewEventResponse(BaseModel):
    id: UUID
    reviewer_user_id: UUID
    action: Literal["accepted", "rejected", "superseded"]
    previous_state: Literal["candidate", "selected"]
    new_state: Literal["selected", "rejected", "superseded"]
    created_at: datetime


class EvidenceDetailItem(BaseModel):
    id: int
    field_name: str
    field_key: str
    category_name: str | None
    category_slug: str | None
    observed_value: dict[str, Any]
    evidence_excerpt: str | None
    confidence: Decimal | None
    observed_at: datetime
    review_state: Literal["candidate", "selected", "rejected", "superseded"]
    reviewed_at: datetime | None


class EvidenceDetailResponse(BaseModel):
    evidence: EvidenceDetailItem
    competition: dict[str, Any]
    source: dict[str, Any]
    review_events: list[EvidenceReviewEventResponse]


class EvidenceMutationResponse(BaseModel):
    evidence_id: int
    competition_id: int
    field_name: str
    field_key: str
    review_state: Literal["selected", "rejected"]
    reviewed_at: datetime | None


class EvidenceAcceptanceRequest(BaseModel):
    expected_revision: int = Field(strict=True, ge=0, lt=2**63 - 1)


class DuplicateDecisionRequest(BaseModel):
    action: Literal["confirmed_same", "confirmed_distinct"]
    reason: str = Field(min_length=1, max_length=2000)
    expected_a_revision: int = Field(strict=True, ge=0, lt=2**63 - 1)
    expected_b_revision: int = Field(strict=True, ge=0, lt=2**63 - 1)
    canonical_competition_id: int | None = Field(default=None, strict=True, ge=1)

    @model_validator(mode="after")
    def require_canonical_for_same(self):
        if self.action == "confirmed_same" and self.canonical_competition_id is None:
            raise ValueError("canonical_competition_id is required when confirming same")
        if self.action == "confirmed_distinct" and self.canonical_competition_id is not None:
            raise ValueError("canonical_competition_id is only valid when confirming same")
        return self


class DuplicateReversalRequest(BaseModel):
    reason: str = Field(min_length=1, max_length=2000)
    expected_a_revision: int = Field(strict=True, ge=0, lt=2**63 - 1)
    expected_b_revision: int = Field(strict=True, ge=0, lt=2**63 - 1)
