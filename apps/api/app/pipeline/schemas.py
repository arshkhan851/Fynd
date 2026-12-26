from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Status = Literal[
    "considering", "preparing", "registered", "participating", "completed", "not_pursuing"
]


class CreateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    competition_id: int = Field(gt=0, le=9223372036854775807)
    status: Status = "considering"


class UpdateEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=0, strict=True)
    status: Status | None = None
    note: str | None = Field(default=None, max_length=4000)
    archived: bool | None = None


class CompetitionSummary(BaseModel):
    id: int
    title: str
    registration_deadline_on: date | None = None
    registration_deadline_at: datetime | None = None
    event_starts_on: date | None = None
    event_starts_at: datetime | None = None
    event_ends_on: date | None = None
    event_ends_at: datetime | None = None
    organizer_names: list[str] = Field(default_factory=list)


class EntryResponse(BaseModel):
    id: UUID
    competition_id: int | None
    status: Status
    revision: int
    note: str | None
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
    competition: CompetitionSummary | None = None


class EntryPage(BaseModel):
    items: list[EntryResponse]
    total: int
    limit: int
    offset: int


class EventResponse(BaseModel):
    id: UUID
    revision: int
    changes: dict
    created_at: datetime


class HistoryPage(BaseModel):
    items: list[EventResponse]
    limit: int
    offset: int
