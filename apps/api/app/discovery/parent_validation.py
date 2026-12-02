"""Convert untrusted worker data using current registry identity, never worker provenance."""

import json

from app.discovery.candidates import DiscoveryCandidate
from app.discovery.extraction import validate_extraction_result
from app.discovery.extraction_persistence import _candidate_from_extraction
from app.discovery.orchestration import AuthorizedExtractionResult
from app.discovery.urls import validate_source_url
from app.discovery.worker_protocol import parse_response, serialize_response


def adapter_kind(source):
    if source.access.get("method") in {"html", "structured_html"}:
        return "authorized_html"
    if (source.id == "kaggle" and source.adapter == "app.discovery.kaggle"
            and source.access.get("method") == "official_client"):
        return "kaggle_official_client"
    raise ValueError("unsupported adapter configuration")


def validated_candidates(response, source):
    response = parse_response(
        serialize_response(response), expected_request_id=response.request_id,
        expected_source_id=source.id, expected_adapter_kind=adapter_kind(source),
    )
    if response.outcome != "success":
        raise ValueError("worker did not return discovery data")
    hosts = set(source.access["allowed_hosts"])
    if response.adapter_kind == "authorized_html":
        observations = validate_extraction_result(
            json.dumps({"fields": response.observations}), response.source_text,
        )
        result = AuthorizedExtractionResult(
            registry_source_id=source.id,
            source_url=validate_source_url(source.homepage_url, hosts),
            publisher_name=source.publisher_name, source_kind=source.source_kind,
            allowed_hosts=tuple(sorted(hosts)), observations=observations,
            source_text=response.source_text,
        )
        return (_candidate_from_extraction(result),)
    return tuple(DiscoveryCandidate(
        title=row["title"], source_url=validate_source_url(row["source_url"], hosts),
        external_id=row["external_id"], publisher_name=source.publisher_name,
        source_kind=source.source_kind,
    ) for row in response.candidates)
