"""Strict offline v1 change contracts. Actor identity is never accepted from payloads."""

import json
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.discovery.extraction import _validate_value

Revision = Annotated[int, Field(ge=0, lt=2**63 - 1)]
PositiveId = Annotated[int, Field(gt=0, lt=2**63)]
Text = Annotated[str, Field(min_length=1, max_length=2000)]
FieldName = Literal[
    "title",
    "description",
    "eligibility_summary",
    "official_url",
    "registration_url",
    "registration_deadline",
    "event_starts",
    "event_ends",
    "event_timezone",
    "format",
]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class DateValue(StrictModel):
    on: str | None = None
    at: str | None = None

    @model_validator(mode="after")
    def precision(self) -> Self:
        if len(self.model_fields_set) != 1 or (self.on is None and self.at is None):
            raise ValueError("provide exactly one non-null on or at date value")
        return self


class SetField(StrictModel):
    op: Literal["set"]
    field: FieldName
    value: Annotated[str, Field(min_length=1, max_length=10000)] | DateValue

    @model_validator(mode="after")
    def valid_value(self) -> Self:
        raw = (
            self.value.model_dump(exclude_unset=True)
            if isinstance(self.value, DateValue)
            else self.value
        )
        _validate_value(self.field, raw, "owner supplied change")
        return self


class ClearField(StrictModel):
    op: Literal["clear"]
    # Required submission fields may not be cleared. Absence of an operation is unchanged.
    field: Literal["eligibility_summary", "event_timezone"]


class Categories(StrictModel):
    ids: Annotated[list[PositiveId], Field(max_length=100)]
    primary_id: PositiveId | None

    @model_validator(mode="after")
    def valid_set(self) -> Self:
        if len(self.ids) != len(set(self.ids)):
            raise ValueError("duplicate category IDs")
        if (self.ids and self.primary_id not in self.ids) or (
            not self.ids and self.primary_id is not None
        ):
            raise ValueError("primary category must belong to the final category set")
        return self


class Changes(StrictModel):
    fields: Annotated[
        list[Annotated[SetField | ClearField, Field(discriminator="op")]], Field(max_length=10)
    ] = Field(default_factory=list)
    categories: Categories | None = None

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len({item.field for item in self.fields}) != len(self.fields):
            raise ValueError("a field may occur only once")
        if "categories" in self.model_fields_set and self.categories is None:
            raise ValueError("omit unchanged categories; use an empty ID list to clear")
        return self


class Consent(StrictModel):
    declaration_version: Annotated[str, Field(min_length=1, max_length=100)]
    declaration_text: Annotated[str, Field(min_length=1, max_length=10000)]


class ChangeRequest(StrictModel):
    schema_version: Literal[1]
    action: Literal["correct", "cancel", "remove", "restore"]
    base_revision: Revision
    reason: Text
    changes: Changes = Field(default_factory=Changes)

    @field_validator("schema_version", mode="before")
    @classmethod
    def exact_version(cls, value):
        if type(value) is not int or value != 1:
            raise ValueError("unsupported schema version")
        return value

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("reason must not be blank")
        return value

    @model_validator(mode="after")
    def action_payload(self) -> Self:
        changed = bool(self.changes.fields) or self.changes.categories is not None
        if self.action == "correct" and not changed:
            raise ValueError("correction must propose a change")
        if self.action in {"cancel", "remove"} and changed:
            raise ValueError("cancellation/removal cannot change content")
        if len(json.dumps(self.model_dump(), ensure_ascii=False).encode("utf-8")) > 65536:
            raise ValueError("change request exceeds 65536 bytes")
        return self


class OwnerChangeRequest(ChangeRequest):
    consent: Consent | None = None

    @model_validator(mode="after")
    def require_consent(self) -> Self:
        if self.action in {"correct", "restore"} and self.consent is None:
            raise ValueError("owner content changes/restoration require consent")
        return self


class AdminChangeRequest(ChangeRequest):
    """No organizer identity or consent field is accepted for an admin request."""


class ApprovalDecision(StrictModel):
    expected_revision: Revision
    reason: Text

    @field_validator("reason")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("decision reason must not be blank")
        return value


def parse_change_request(data: bytes, *, owner: bool) -> ChangeRequest:
    """Bound raw JSON before parsing, reject duplicate keys and non-standard constants."""
    if not isinstance(data, bytes) or len(data) > 65536:
        raise ValueError("request must be bytes within the 65536-byte limit")

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def constant(_value):
        raise ValueError("non-finite JSON value")

    try:
        payload = json.loads(
            data.decode("utf-8"), object_pairs_hook=unique, parse_constant=constant
        )
    except (UnicodeError, RecursionError) as exc:
        raise ValueError("invalid JSON encoding or nesting") from exc
    return (OwnerChangeRequest if owner else AdminChangeRequest).model_validate(payload)
