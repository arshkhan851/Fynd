"""Strict, bounded JSON protocol for isolated discovery workers."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from app.discovery.extraction import ExtractionValidationError, validate_extraction_result

PROTOCOL_VERSION = 1
MAX_REQUEST_BYTES = 16_384
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_SOURCE_ID_LENGTH = 128
MAX_SOURCE_TEXT_CHARACTERS = 100_000
MAX_OBSERVATION_JSON_BYTES = 1_000_000
MAX_CANDIDATES = 50
MAX_TITLE_LENGTH = 512
MAX_URL_LENGTH = 2_048
MAX_EXTERNAL_ID_LENGTH = 256
ADAPTER_KINDS = frozenset({"authorized_html", "kaggle_official_client", "unresolved"})
OUTCOMES = frozenset({"success", "unauthorized", "not_found", "failed"})
FAILURE_CATEGORIES = frozenset(
    {
        "authorization_denied", "adapter_error", "invalid_response", "output_limit",
        "timeout",
    }
)
TRIGGERS = frozenset({"manual", "scheduled"})
EXTRACTION_FIELDS = frozenset(
    {
        "title", "description", "eligibility_summary", "format", "event_timezone",
        "official_url", "registration_url", "registration_deadline", "event_starts",
        "event_ends",
    }
)
TEXT_FIELDS = frozenset({"title", "description", "eligibility_summary", "event_timezone"})
URL_FIELDS = frozenset({"official_url", "registration_url"})
DATE_FIELDS = frozenset({"registration_deadline", "event_starts", "event_ends"})


class WorkerProtocolError(ValueError):
    """A worker request or response violates the versioned protocol."""


@dataclass(frozen=True, slots=True)
class WorkerRequest:
    protocol_version: Literal[1]
    request_id: str
    source_id: str
    trigger: Literal["manual", "scheduled"]


@dataclass(frozen=True, slots=True)
class WorkerResponse:
    protocol_version: Literal[1]
    request_id: str
    source_id: str
    adapter_kind: Literal["authorized_html", "kaggle_official_client", "unresolved"]
    outcome: Literal["success", "unauthorized", "not_found", "failed"]
    failure_category: str | None = None
    source_text: str | None = None
    observations: tuple[dict[str, object], ...] | None = None
    candidates: tuple[dict[str, str | None], ...] | None = None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise WorkerProtocolError("duplicate JSON keys are not allowed")
        result[key] = value
    return result


def _json_load(data: bytes, limit: int, label: str) -> object:
    if not isinstance(data, bytes) or len(data) > limit:
        raise WorkerProtocolError(f"{label} exceeds the protocol size limit")
    try:
        text = data.decode("utf-8", errors="strict")
        def reject_constant(_value):
            raise WorkerProtocolError("non-finite JSON numbers are not allowed")

        return json.loads(text, object_pairs_hook=_unique_object, parse_constant=reject_constant)
    except WorkerProtocolError:
        raise
    except (ValueError, RecursionError) as exc:
        raise WorkerProtocolError(f"{label} is not valid UTF-8 JSON") from exc


def _canonical_uuid(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise WorkerProtocolError(f"{field} must be a canonical UUID")
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError) as exc:
        raise WorkerProtocolError(f"{field} must be a canonical UUID") from exc
    if str(parsed) != value:
        raise WorkerProtocolError(f"{field} must be a canonical UUID")
    return value


def parse_request(data: bytes) -> WorkerRequest:
    payload = _json_load(data, MAX_REQUEST_BYTES, "request")
    keys = {"protocol_version", "request_id", "source_id", "trigger"}
    if not isinstance(payload, dict) or set(payload) != keys:
        raise WorkerProtocolError("request fields do not match protocol version 1")
    if type(payload["protocol_version"]) is not int or payload["protocol_version"] != 1:
        raise WorkerProtocolError("unsupported worker protocol version")
    request_id = _canonical_uuid(payload["request_id"], "request_id")
    source_id = payload["source_id"]
    if (
        not isinstance(source_id, str)
        or not source_id.strip()
        or len(source_id) > MAX_SOURCE_ID_LENGTH
        or any(ord(c) < 33 or ord(c) > 126 for c in source_id)
    ):
        raise WorkerProtocolError("source_id is invalid")
    trigger = payload["trigger"]
    if not isinstance(trigger, str) or trigger not in TRIGGERS:
        raise WorkerProtocolError("trigger is unsupported")
    return WorkerRequest(1, request_id, source_id, trigger)  # type: ignore[arg-type]


def _valid_observation(item: object) -> bool:
    if not isinstance(item, dict) or set(item) != {"field", "value", "evidence"}:
        return False
    field = item["field"]
    if not isinstance(field, str) or field not in EXTRACTION_FIELDS:
        return False
    if (
        not isinstance(item["evidence"], str)
        or not item["evidence"].strip()
        or len(item["evidence"]) > MAX_SOURCE_TEXT_CHARACTERS
    ):
        return False
    value = item["value"]
    if field in TEXT_FIELDS | URL_FIELDS:
        return isinstance(value, str) and bool(value.strip())
    if field == "format":
        return isinstance(value, str) and value in {"online", "offline", "hybrid"}
    if field in DATE_FIELDS:
        return (
            isinstance(value, dict)
            and len(value) == 1
            and (set(value) == {"on"} or set(value) == {"at"})
            and isinstance(next(iter(value.values())), str)
        )
    return False


def _validate_candidate_url(value: object) -> bool:
    """Check URL structure only; parent must still authorize its hostname."""
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_URL_LENGTH
        or any(ord(char) <= 32 or ord(char) == 127 for char in value)
        or "\\" in value
        or re.search(r"%(?![0-9A-Fa-f]{2})", value)
    ):
        return False
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return False
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or port == 0
        or (parts.netloc.endswith(":") and port is None)
    ):
        return False
    return True


def _validate_response_payload(
    payload: object,
    *,
    expected_request_id: str,
    expected_source_id: str,
    expected_adapter_kind: str | None,
) -> WorkerResponse:
    if not isinstance(payload, dict):
        raise WorkerProtocolError("response must be a JSON object")
    common = {
        "protocol_version", "request_id", "source_id", "adapter_kind", "outcome",
        "failure_category",
    }
    if not common.issubset(payload):
        raise WorkerProtocolError("response is missing required fields")
    adapter = payload["adapter_kind"]
    if not isinstance(adapter, str) or adapter not in ADAPTER_KINDS:
        raise WorkerProtocolError("response adapter kind is unsupported")
    if expected_adapter_kind is not None and adapter != expected_adapter_kind:
        raise WorkerProtocolError("response adapter kind does not match expected kind")
    if type(payload["protocol_version"]) is not int or payload["protocol_version"] != 1:
        raise WorkerProtocolError("unsupported worker protocol version")
    request_id = _canonical_uuid(payload["request_id"], "request_id")
    if request_id != expected_request_id:
        raise WorkerProtocolError("response request_id does not match request")
    source_id = payload["source_id"]
    if not isinstance(source_id, str) or source_id != expected_source_id:
        raise WorkerProtocolError("response source_id does not match request")
    outcome = payload["outcome"]
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise WorkerProtocolError("response outcome is unsupported")
    failure = payload["failure_category"]
    if failure is not None and (not isinstance(failure, str) or failure not in FAILURE_CATEGORIES):
        raise WorkerProtocolError("response failure category is unsupported")

    html_fields = {"source_text", "observations"}
    kaggle_fields = {"candidates"}
    result_fields = html_fields if adapter == "authorized_html" else kaggle_fields
    if adapter == "unresolved" and outcome == "success":
        raise WorkerProtocolError("unresolved adapter cannot return success")
    allowed = common | (result_fields if outcome == "success" else set())
    if set(payload) != allowed:
        raise WorkerProtocolError("response fields do not match its adapter outcome")
    if outcome == "success":
        if failure is not None:
            raise WorkerProtocolError("successful response cannot have a failure category")
        if adapter == "authorized_html":
            text = payload["source_text"]
            observations = payload["observations"]
            if (
                not isinstance(text, str)
                or not text.strip()
                or len(text) > MAX_SOURCE_TEXT_CHARACTERS
                or not isinstance(observations, list)
                or not observations
                or any(not _valid_observation(row) for row in observations)
            ):
                raise WorkerProtocolError("HTML response data is invalid")
            if any(row["evidence"] not in text for row in observations):
                raise WorkerProtocolError("HTML evidence is not grounded in source text")
            serialized = json.dumps(observations, ensure_ascii=False, separators=(",", ":"))
            if len(serialized.encode("utf-8")) > MAX_OBSERVATION_JSON_BYTES:
                raise WorkerProtocolError("HTML observations exceed the protocol size limit")
            if len({row["field"] for row in observations}) != len(observations):
                raise WorkerProtocolError("HTML response contains duplicate fields")
            try:
                validate_extraction_result(
                    json.dumps({"fields": observations}, ensure_ascii=False), text
                )
            except ExtractionValidationError as exc:
                raise WorkerProtocolError("HTML observations failed extraction validation") from exc
            return WorkerResponse(1, request_id, source_id, adapter, outcome, source_text=text,
                                  observations=tuple(observations))  # type: ignore[arg-type]
        candidates = payload["candidates"]
        if not isinstance(candidates, list) or len(candidates) > MAX_CANDIDATES:
            raise WorkerProtocolError("Kaggle candidate list is invalid")
        for candidate in candidates:
            candidate_fields = {"title", "source_url", "external_id"}
            if not isinstance(candidate, dict) or set(candidate) != candidate_fields:
                raise WorkerProtocolError("Kaggle candidate fields are invalid")
            if (
                not isinstance(candidate["title"], str)
                or not candidate["title"].strip()
                or len(candidate["title"]) > MAX_TITLE_LENGTH
                or not _validate_candidate_url(candidate["source_url"])
                or (candidate["external_id"] is not None and
                    (not isinstance(candidate["external_id"], str) or
                     len(candidate["external_id"]) > MAX_EXTERNAL_ID_LENGTH))
            ):
                raise WorkerProtocolError("Kaggle candidate value exceeds protocol bounds")
        return WorkerResponse(1, request_id, source_id, adapter, outcome,
                              candidates=tuple(candidates))  # type: ignore[arg-type]
    if failure is None:
        raise WorkerProtocolError("failed response requires a failure category")
    return WorkerResponse(1, request_id, source_id, adapter, outcome,
                          failure_category=failure)  # type: ignore[arg-type]


def parse_response(
    data: bytes,
    *,
    expected_request_id: str,
    expected_source_id: str,
    expected_adapter_kind: str | None = None,
) -> WorkerResponse:
    payload = _json_load(data, MAX_RESPONSE_BYTES, "response")
    return _validate_response_payload(
        payload,
        expected_request_id=expected_request_id,
        expected_source_id=expected_source_id,
        expected_adapter_kind=expected_adapter_kind,
    )


def serialize_response(response: WorkerResponse) -> bytes:
    """Serialize a response after applying the same strict checks as a parent would."""
    payload: dict[str, object] = {
        "protocol_version": response.protocol_version,
        "request_id": response.request_id,
        "source_id": response.source_id,
        "adapter_kind": response.adapter_kind,
        "outcome": response.outcome,
        "failure_category": response.failure_category,
    }
    if response.outcome == "success":
        if response.adapter_kind == "authorized_html":
            payload["source_text"] = response.source_text
            payload["observations"] = list(response.observations or ())
        else:
            payload["candidates"] = list(response.candidates or ())
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _validate_response_payload(
        _json_load(data, MAX_RESPONSE_BYTES, "response"),
        expected_request_id=response.request_id,
        expected_source_id=response.source_id,
        expected_adapter_kind=response.adapter_kind,
    )
    if len(data) > MAX_RESPONSE_BYTES:
        raise WorkerProtocolError("response exceeds the protocol size limit")
    return data
