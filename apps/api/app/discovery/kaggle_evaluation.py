"""Deterministic offline evaluation of the Kaggle listing-to-candidate data contract.

Empty fixture sets are rejected: they provide no evaluation evidence. Nonempty
datasets may have zero accepted candidates; ratios with zero observations are
reported as N/A, never as an accuracy percentage. Field accuracy is positional
over expected accepted rows; extra predictions fail the complete fixture match.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, fields
from pathlib import Path
from types import SimpleNamespace

from app.discovery.candidates import DiscoveryCandidate
from app.discovery.kaggle import (
    KAGGLE_ALLOWED_HOSTS,
    KAGGLE_PUBLISHER_NAME,
    KaggleMalformedResponseError,
    map_kaggle_listings,
)
from app.discovery.urls import validate_source_url

DATASET_PATH = Path(__file__).parents[2] / "tests" / "fixtures" / "kaggle_data_contract_v1.json"
_CANDIDATE_FIELDS = frozenset(
    {"title", "source_url", "external_id", "publisher_name", "source_kind"}
)
_FAILURES = frozenset({"missing_required", "invalid_type", "unsafe_url"})


def _validate_expected(fixture: dict) -> None:
    context = f"Kaggle fixture {fixture['fixture_id']} expected"
    expected = fixture["expected"]
    if "response_error" in expected:
        if (
            set(expected) != {"response_error"}
            or expected["response_error"] != "malformed_response"
        ):
            raise ValueError(
                f"{context}: response_error must be the sole label and be malformed_response"
            )
        return
    required = {"candidates", "listing_failures"}
    if not required <= set(expected) or set(expected) - required - {"optional_field_issue_count"}:
        raise ValueError(
            f"{context}: require candidates and listing_failures; unknown labels forbidden"
        )
    if not isinstance(expected["candidates"], list):
        raise ValueError(f"{context}.candidates must be a list")
    for index, row in enumerate(expected["candidates"]):
        label = f"{context}.candidates[{index}]"
        if not isinstance(row, dict) or set(row) != _CANDIDATE_FIELDS:
            raise ValueError(f"{label}: require exactly {', '.join(sorted(_CANDIDATE_FIELDS))}")
        try:
            DiscoveryCandidate(**row)
            validate_source_url(row["source_url"], KAGGLE_ALLOWED_HOSTS)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}: invalid candidate field type or value") from exc
        if row["external_id"] is not None and not row["external_id"].strip():
            raise ValueError(f"{label}.external_id must be null or a nonempty string")
        if row["publisher_name"] != KAGGLE_PUBLISHER_NAME or row["source_kind"] != "aggregator":
            raise ValueError(f"{label}: publisher_name/source_kind must match the Kaggle contract")
    failures = expected["listing_failures"]
    if not isinstance(failures, list) or any(
        not isinstance(item, str) or item not in _FAILURES for item in failures
    ):
        raise ValueError(f"{context}.listing_failures must be a list of {sorted(_FAILURES)}")
    count = expected.get("optional_field_issue_count", 0)
    if type(count) is not int or count < 0:
        raise ValueError(f"{context}.optional_field_issue_count must be a nonnegative integer")


@dataclass(frozen=True, slots=True)
class KaggleContractReport:
    dataset_version: int
    fixture_count: int
    row_count: int
    field_accuracy: tuple[tuple[str, int, int], ...]
    exact_row_mappings: int
    expected_rows_mapped: int
    predicted_rows_mapped: int
    accepted_row_recall_numerator: int
    listing_failure_counts: tuple[tuple[str, int], ...]
    malformed_response_count: int
    optional_external_id_missing: int
    optional_external_id_total: int
    optional_field_issue_count: int
    duplicate_source_url_rows: int
    fixture_outcomes_match: bool


def load_cases(path: Path = DATASET_PATH) -> tuple[int, tuple[dict, ...]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise ValueError("Kaggle evaluation dataset must contain valid UTF-8 JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {"schema_version", "fixtures"}:
        raise ValueError("Kaggle evaluation dataset has invalid top-level fields")
    version, fixtures = payload["schema_version"], payload["fixtures"]
    if type(version) is not int or version != 1 or not isinstance(fixtures, list) or not fixtures:
        raise ValueError("Kaggle evaluation dataset version or fixtures are invalid")
    seen = set()
    required = {"fixture_id", "response", "expected"}
    for fixture in fixtures:
        if not isinstance(fixture, dict) or set(fixture) != required:
            raise ValueError("Kaggle fixture fields do not match schema version 1")
        fixture_id = fixture["fixture_id"]
        if not isinstance(fixture_id, str) or not fixture_id.strip() or fixture_id in seen:
            raise ValueError("Kaggle fixture ID is empty or duplicated")
        seen.add(fixture_id)
        if not isinstance(fixture["response"], dict) or not isinstance(fixture["expected"], dict):
            raise ValueError(f"Kaggle fixture {fixture_id} has invalid response or label")
    for fixture in fixtures:
        _validate_expected(fixture)
    return version, tuple(fixtures)


def _candidate_row(candidate) -> dict[str, str | None]:
    return {
        "title": candidate.title,
        "source_url": candidate.source_url,
        "external_id": candidate.external_id,
        "publisher_name": candidate.publisher_name,
        "source_kind": candidate.source_kind,
    }


def evaluate(path: Path = DATASET_PATH) -> KaggleContractReport:
    version, fixtures = load_cases(path)
    row_count = mapped_expected = mapped_predicted = correct_rows = recall = 0
    field_correct: Counter[str] = Counter()
    field_totals: Counter[str] = Counter()
    failure_counts: Counter[str] = Counter()
    malformed = optional_missing = optional_total = optional_issues = duplicate_rows = 0
    outcomes_match = True
    all_urls: list[str] = []

    for fixture in fixtures:
        response = fixture["response"]
        expected = fixture["expected"]
        rows = response.get("competitions")
        if expected.get("response_error") == "malformed_response":
            try:
                map_kaggle_listings(rows)
            except KaggleMalformedResponseError:
                malformed += 1
            else:
                outcomes_match = False
            continue
        # Preserve malformed page shapes; never turn a string/dict into a list of rows.
        mapped_rows = (
            [SimpleNamespace(**row) if isinstance(row, dict) else row for row in rows]
            if isinstance(rows, list)
            else rows
        )
        try:
            candidates, failures, row_optional_issues = map_kaggle_listings(mapped_rows)
        except KaggleMalformedResponseError:
            outcomes_match = False
            candidates, failures, row_optional_issues = (), (), 0
        failure_counts.update(failures)
        actual = [_candidate_row(candidate) for candidate in candidates]
        supported_only = [
            all(
                getattr(candidate, field.name) is None
                for field in fields(DiscoveryCandidate)
                if field.name not in _CANDIDATE_FIELDS
            )
            for candidate in candidates
        ]
        expected_candidates = expected.get("candidates", [])
        expected_failures = expected.get("listing_failures", [])
        expected_optional_issues = expected.get("optional_field_issue_count", 0)
        optional_issues += row_optional_issues
        row_count += len(rows) if isinstance(rows, list) else 0
        mapped_predicted += len(actual)
        mapped_expected += len(expected_candidates)
        outcomes_match &= (
            actual == expected_candidates
            and all(supported_only)
            and list(failures) == expected_failures
            and row_optional_issues == expected_optional_issues
        )
        for candidate in actual:
            all_urls.append(candidate["source_url"])
        for index, expected_row in enumerate(expected_candidates):
            optional_total += 1
            if expected_row["external_id"] is None:
                optional_missing += 1
            predicted_row = actual[index] if index < len(actual) else None
            row_exact = predicted_row == expected_row and supported_only[index]
            for field in ("title", "source_url", "external_id"):
                field_totals[field] += 1
                same = predicted_row is not None and predicted_row[field] == expected_row[field]
                field_correct[field] += int(same)
            correct_rows += int(row_exact)
            recall += int(row_exact)

    urls_seen: set[str] = set()
    for url in all_urls:
        if url in urls_seen:
            duplicate_rows += 1
        urls_seen.add(url)
    return KaggleContractReport(
        version,
        len(fixtures),
        row_count,
        tuple(
            (field, field_correct[field], field_totals[field])
            for field in ("title", "source_url", "external_id")
        ),
        correct_rows,
        mapped_expected,
        mapped_predicted,
        recall,
        tuple(sorted(failure_counts.items())),
        malformed,
        optional_missing,
        optional_total,
        optional_issues,
        duplicate_rows,
        bool(
            outcomes_match
            and malformed
            == sum(
                fixture["expected"].get("response_error") == "malformed_response"
                for fixture in fixtures
            )
        ),
    )


def _ratio(correct: int, total: int) -> str:
    return f"{correct}/{total} ({correct / total:.1%})" if total else "0/0 (N/A: no observations)"


def main() -> int:
    report = evaluate()
    print(f"Offline Kaggle data contract benchmark v{report.dataset_version}")
    print(f"Fixtures: {report.fixture_count}; listing rows: {report.row_count}")
    for field, correct, total in report.field_accuracy:
        print(f"{field} exact mapping: {_ratio(correct, total)}")
    print(
        "Accepted listing recall: "
        f"{_ratio(report.accepted_row_recall_numerator, report.expected_rows_mapped)}"
    )
    print(f"Exact candidate rows: {_ratio(report.exact_row_mappings, report.expected_rows_mapped)}")
    print(
        "Source optional external_id missing: "
        f"{_ratio(report.optional_external_id_missing, report.optional_external_id_total)}"
    )
    print(f"Invalid optional field values: {report.optional_field_issue_count}")
    print(f"Duplicate source URL rows preserved by mapper: {report.duplicate_source_url_rows}")
    print(f"Malformed responses: {report.malformed_response_count}")
    print(
        "Listing skips: "
        + (", ".join(f"{name}={count}" for name, count in report.listing_failure_counts) or "none")
    )
    print(f"Expected fixture outcomes: {'PASS' if report.fixture_outcomes_match else 'FAIL'}")
    return 0 if report.fixture_outcomes_match else 1


if __name__ == "__main__":
    raise SystemExit(main())
