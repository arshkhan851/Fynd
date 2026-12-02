import json
from uuid import uuid4

import pytest

from app.discovery.worker_protocol import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    WorkerProtocolError,
    WorkerResponse,
    parse_request,
    parse_response,
    serialize_response,
)

REQUEST_ID = str(uuid4())
SOURCE_ID = "fixture-source"


def _request(**changes):
    payload = {
        "protocol_version": 1,
        "request_id": REQUEST_ID,
        "source_id": SOURCE_ID,
        "trigger": "scheduled",
    }
    payload.update(changes)
    return json.dumps(payload).encode()


def _html_payload(**changes):
    payload = {
        "protocol_version": 1,
        "request_id": REQUEST_ID,
        "source_id": SOURCE_ID,
        "adapter_kind": "authorized_html",
        "outcome": "success",
        "failure_category": None,
        "source_text": "Fynd Demo is open.",
        "observations": [
            {"field": "title", "value": "Fynd Demo", "evidence": "Fynd Demo"}
        ],
    }
    payload.update(changes)
    return payload


def test_request_round_trip():
    assert parse_request(_request()).trigger == "scheduled"


@pytest.mark.parametrize(
    "payload",
    [
        _request(protocol_version=2),
        _request(extra=True),
        _request(source_id=""),
        _request(request_id="not-a-uuid"),
        _request(trigger="automatic"),
        b'{"protocol_version":1,"protocol_version":1}',
        b"not-json",
        b'{"protocol_version":NaN}',
        b'{"protocol_version":Infinity}',
        b'{"protocol_version":' + b"9" * 5000 + b'}',
    ],
)
def test_request_rejects_unknown_version_invalid_fields_and_malformed_json(payload):
    with pytest.raises(WorkerProtocolError):
        parse_request(payload)


def test_request_rejects_missing_fields_and_oversize():
    with pytest.raises(WorkerProtocolError, match="fields"):
        parse_request(b'{"protocol_version":1}')
    with pytest.raises(WorkerProtocolError, match="size limit"):
        parse_request(b" " * (MAX_REQUEST_BYTES + 1))


def test_response_round_trip_and_rejects_mismatched_ids():
    encoded = json.dumps(_html_payload(), separators=(",", ":")).encode()
    response = parse_response(
        encoded, expected_request_id=REQUEST_ID, expected_source_id=SOURCE_ID,
        expected_adapter_kind="authorized_html",
    )
    assert response.observations[0]["evidence"] == "Fynd Demo"
    for changes in ({"request_id": str(uuid4())}, {"source_id": "other-source"}):
        with pytest.raises(WorkerProtocolError, match="does not match"):
            parse_response(
                json.dumps(_html_payload(**changes)).encode(),
                expected_request_id=REQUEST_ID,
                expected_source_id=SOURCE_ID,
            )


def test_response_rejects_unknown_version_and_missing_fields():
    with pytest.raises(WorkerProtocolError, match="version"):
        parse_response(
            json.dumps(_html_payload(protocol_version=2)).encode(),
            expected_request_id=REQUEST_ID,
            expected_source_id=SOURCE_ID,
        )
    with pytest.raises(WorkerProtocolError, match="missing|required"):
        parse_response(
            b'{"protocol_version":1}',
            expected_request_id=REQUEST_ID,
            expected_source_id=SOURCE_ID,
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"adapter_kind": "arbitrary.module"},
        {"outcome": "retry"},
        {"failure_category": "secret exception text", "outcome": "failed",
         "source_text": None, "observations": None},
        {"observations": [{"field": "title", "value": "x"}]},
    ],
)
def test_response_rejects_invalid_adapter_outcome_or_payload(changes):
    with pytest.raises(WorkerProtocolError):
        parse_response(
            json.dumps(_html_payload(**changes)).encode(),
            expected_request_id=REQUEST_ID,
            expected_source_id=SOURCE_ID,
        )


def test_response_rejects_oversized_output_and_invalid_candidate_lengths():
    with pytest.raises(WorkerProtocolError, match="size limit"):
        parse_response(
            b" " * (MAX_RESPONSE_BYTES + 1),
            expected_request_id=REQUEST_ID,
            expected_source_id=SOURCE_ID,
        )
    payload = {
        "protocol_version": 1,
        "request_id": REQUEST_ID,
        "source_id": "kaggle",
        "adapter_kind": "kaggle_official_client",
        "outcome": "success",
        "failure_category": None,
        "candidates": [{"title": "x" * 513, "source_url": "https://kaggle.com/x",
                        "external_id": None}],
    }
    with pytest.raises(WorkerProtocolError):
        parse_response(json.dumps(payload).encode(), expected_request_id=REQUEST_ID,
                       expected_source_id="kaggle")


@pytest.mark.parametrize(
    "source_url",
    [
        "javascript:alert(1)",
        "https:///missing-host",
        "https://user:password@kaggle.com/competition",
        "https://kaggle.com:bad/competition",
        "https://kaggle.com:0/competition",
        "https://kaggle.com:65536/competition",
        "https://kaggle.com:/competition",
        "https://kaggle.com/a\nheader",
        "https://kaggle.com/invalid%escape",
        "https://kaggle.com\\@evil.test/path",
    ],
)
def test_kaggle_candidate_rejects_unsafe_url_structure(source_url):
    payload = {
        "protocol_version": 1,
        "request_id": REQUEST_ID,
        "source_id": "kaggle",
        "adapter_kind": "kaggle_official_client",
        "outcome": "success",
        "failure_category": None,
        "candidates": [{"title": "Demo", "source_url": source_url, "external_id": None}],
    }
    with pytest.raises(WorkerProtocolError):
        parse_response(
            json.dumps(payload).encode(),
            expected_request_id=REQUEST_ID,
            expected_source_id="kaggle",
        )


def test_kaggle_url_structure_is_not_registry_host_authorization():
    payload = {
        "protocol_version": 1,
        "request_id": REQUEST_ID,
        "source_id": "kaggle",
        "adapter_kind": "kaggle_official_client",
        "outcome": "success",
        "failure_category": None,
        "candidates": [{
            "title": "Demo", "source_url": "https://other.example/competition",
            "external_id": None,
        }],
    }
    # Structural parsing accepts a valid HTTPS URL; the parent must authorize its host.
    assert parse_response(
        json.dumps(payload).encode(), expected_request_id=REQUEST_ID,
        expected_source_id="kaggle",
    ).candidates[0]["source_url"] == "https://other.example/competition"


def test_response_reuses_extraction_validator_for_field_values_and_grounding():
    for invalid_row in (
        {"field": "unknown", "value": "x", "evidence": "Fynd Demo"},
        {"field": "registration_deadline", "value": {"on": "not-a-date"},
         "evidence": "Fynd Demo"},
        {"field": "official_url", "value": "javascript:alert(1)",
         "evidence": "Fynd Demo"},
        {"field": "title", "value": "Other", "evidence": "fabricated"},
    ):
        with pytest.raises(WorkerProtocolError, match="HTML"):
            parse_response(
                json.dumps(_html_payload(observations=[invalid_row])).encode(),
                expected_request_id=REQUEST_ID,
                expected_source_id=SOURCE_ID,
            )


def test_failure_response_round_trip_and_missing_failure_category_rejected():
    response = WorkerResponse(1, REQUEST_ID, SOURCE_ID, "authorized_html", "failed",
                              failure_category="adapter_error")
    assert parse_response(serialize_response(response), expected_request_id=REQUEST_ID,
                          expected_source_id=SOURCE_ID).failure_category == "adapter_error"
    payload = {
        "protocol_version": 1, "request_id": REQUEST_ID, "source_id": SOURCE_ID,
        "adapter_kind": "authorized_html", "outcome": "failed", "failure_category": None,
    }
    with pytest.raises(WorkerProtocolError):
        parse_response(json.dumps(payload).encode(), expected_request_id=REQUEST_ID,
                       expected_source_id=SOURCE_ID)
