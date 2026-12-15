import json
from dataclasses import fields, replace
from datetime import date
from pathlib import Path

import pytest

from app.discovery import kaggle_evaluation
from app.discovery.candidates import (
    DateObservationField,
    DateOnlyObservation,
    DiscoveryCandidate,
    FormatObservation,
    TextObservation,
    UrlObservation,
)
from app.discovery.kaggle import KaggleMalformedResponseError, map_kaggle_listings


def test_versioned_fixture_labels_match_actual_adapter_mapping(monkeypatch):
    monkeypatch.setattr(
        "app.discovery.kaggle.authorize_source_execution",
        lambda *a, **k: pytest.fail("offline mapping must not authorize or execute a source"),
    )
    version, fixtures = kaggle_evaluation.load_cases()
    report = kaggle_evaluation.evaluate()

    assert version == report.dataset_version == 1
    assert len(fixtures) == report.fixture_count == 8
    assert report.row_count == 16
    assert report.fixture_outcomes_match
    assert report.expected_rows_mapped == report.predicted_rows_mapped == 6
    assert report.exact_row_mappings == 6
    assert report.accepted_row_recall_numerator == 6
    assert report.field_accuracy == (("title", 6, 6), ("source_url", 6, 6), ("external_id", 6, 6))
    assert report.listing_failure_counts == (
        ("invalid_type", 2),
        ("missing_required", 3),
        ("unsafe_url", 5),
    )
    assert report.malformed_response_count == 1
    assert report.optional_external_id_missing == 3
    assert report.optional_external_id_total == 6
    assert report.optional_field_issue_count == 2
    assert report.duplicate_source_url_rows == 1


def test_repeated_evaluation_is_deterministic():
    assert kaggle_evaluation.evaluate() == kaggle_evaluation.evaluate()


@pytest.mark.parametrize("bad_rows", [None, "not-a-list", {"title": "Event"}, 12])
def test_shared_page_mapping_rejects_malformed_response_shapes(bad_rows):
    with pytest.raises(KaggleMalformedResponseError):
        map_kaggle_listings(bad_rows)


def test_fixture_loader_rejects_duplicate_fixture_ids(tmp_path: Path):
    payload = {
        "schema_version": 1,
        "fixtures": [
            {"fixture_id": "same", "response": {}, "expected": {}},
            {"fixture_id": "same", "response": {}, "expected": {}},
        ],
    }
    path = tmp_path / "dataset.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicated"):
        kaggle_evaluation.load_cases(path)


def _fixture(external_id=None):
    row = {
        "title": "Example",
        "source_url": "https://www.kaggle.com/competitions/example",
        "external_id": external_id,
        "publisher_name": "Kaggle",
        "source_kind": "aggregator",
    }
    return {
        "fixture_id": "example",
        "response": {
            "competitions": [
                {
                    "title": row["title"],
                    "url": row["source_url"],
                    "ref": external_id,
                }
            ]
        },
        "expected": {"candidates": [row], "listing_failures": []},
    }


def _dataset(tmp_path, fixtures):
    path = tmp_path / "cases.json"
    path.write_text(json.dumps({"schema_version": 1, "fixtures": fixtures}), encoding="utf-8")
    return path


@pytest.mark.parametrize("external_id", [None, "example"])
def test_missing_prediction_never_receives_field_credit(tmp_path, monkeypatch, external_id):
    path = _dataset(tmp_path, [_fixture(external_id)])
    monkeypatch.setattr(kaggle_evaluation, "map_kaggle_listings", lambda rows: ((), (), 0))
    report = kaggle_evaluation.evaluate(path)
    assert report.field_accuracy == (("title", 0, 1), ("source_url", 0, 1), ("external_id", 0, 1))
    assert report.expected_rows_mapped == 1
    assert report.predicted_rows_mapped == report.exact_row_mappings == 0
    assert not report.fixture_outcomes_match


@pytest.mark.parametrize("external_id", [None, "example"])
def test_present_candidate_optional_field_scores_normally(tmp_path, external_id):
    report = kaggle_evaluation.evaluate(_dataset(tmp_path, [_fixture(external_id)]))
    assert report.fixture_outcomes_match
    assert report.field_accuracy[-1] == ("external_id", 1, 1)
    assert report.optional_external_id_missing == int(external_id is None)


def test_extra_predictions_fail_complete_contract(tmp_path, monkeypatch):
    fixture = _fixture()
    candidate = DiscoveryCandidate(**fixture["expected"]["candidates"][0])
    monkeypatch.setattr(
        kaggle_evaluation,
        "map_kaggle_listings",
        lambda rows: (
            (candidate, replace(candidate, title="Unexpected")),
            (),
            0,
        ),
    )
    report = kaggle_evaluation.evaluate(_dataset(tmp_path, [fixture]))
    assert report.expected_rows_mapped == report.exact_row_mappings == 1
    assert report.predicted_rows_mapped == 2
    assert not report.fixture_outcomes_match


@pytest.mark.parametrize(
    "expected",
    [
        None,
        [],
        {},
        {"candidates": [], "listing_failures": [], "unknown": 1},
        {"candidates": {}, "listing_failures": []},
        {"candidates": [None], "listing_failures": []},
        {"candidates": [], "listing_failures": "unsafe_url"},
        {"candidates": [], "listing_failures": [{}]},
        {"candidates": [], "listing_failures": ["unknown"]},
        {"response_error": "unknown"},
        {"response_error": False},
        {"response_error": []},
        {"response_error": "malformed_response", "candidates": []},
        *[
            {"candidates": [], "listing_failures": [], "optional_field_issue_count": value}
            for value in (True, -1, 1.5, "1", None, [])
        ],
    ],
)
def test_invalid_expected_labels_raise_actionable_value_error(tmp_path, expected):
    fixture = _fixture()
    fixture["expected"] = expected
    with pytest.raises(ValueError, match="fixture example"):
        kaggle_evaluation.load_cases(_dataset(tmp_path, [fixture]))


@pytest.mark.parametrize(
    "field,value",
    [
        ("title", None),
        ("title", " "),
        ("source_url", []),
        ("source_url", "https://untrusted.example/event"),
        ("external_id", False),
        ("external_id", " "),
        ("publisher_name", "Invented"),
        ("source_kind", "official"),
        ("description", "Invented"),
    ],
)
def test_invalid_expected_candidate_fields(tmp_path, field, value):
    fixture = _fixture()
    fixture["expected"]["candidates"][0][field] = value
    with pytest.raises(ValueError, match=r"example expected.candidates\[0\]"):
        kaggle_evaluation.load_cases(_dataset(tmp_path, [fixture]))


@pytest.mark.parametrize(
    "field", ["title", "source_url", "external_id", "publisher_name", "source_kind"]
)
def test_missing_expected_candidate_field(tmp_path, field):
    fixture = _fixture()
    del fixture["expected"]["candidates"][0][field]
    with pytest.raises(ValueError, match="require exactly"):
        kaggle_evaluation.load_cases(_dataset(tmp_path, [fixture]))


def test_empty_dataset_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="version or fixtures"):
        kaggle_evaluation.load_cases(_dataset(tmp_path, []))


@pytest.mark.parametrize(
    "record",
    [
        None,
        [],
        {},
        {
            "fixture_id": [],
            "response": {},
            "expected": {},
        },
        {
            "fixture_id": "example",
            "response": [],
            "expected": {},
        },
    ],
)
def test_invalid_fixture_records_raise_value_error(tmp_path, record):
    with pytest.raises(ValueError, match="Kaggle fixture"):
        kaggle_evaluation.load_cases(_dataset(tmp_path, [record]))


@pytest.mark.parametrize(
    "rows,expected",
    [
        ([], {"candidates": [], "listing_failures": []}),
        ([{}], {"candidates": [], "listing_failures": ["missing_required"]}),
        (None, {"response_error": "malformed_response"}),
    ],
)
def test_zero_accepted_dataset_reports_na(tmp_path, monkeypatch, capsys, rows, expected):
    fixture = _fixture()
    fixture["response"]["competitions"] = rows
    fixture["expected"] = expected
    report = kaggle_evaluation.evaluate(_dataset(tmp_path, [fixture]))
    assert report.fixture_outcomes_match
    assert report.field_accuracy == (("title", 0, 0), ("source_url", 0, 0), ("external_id", 0, 0))
    monkeypatch.setattr(kaggle_evaluation, "evaluate", lambda: report)
    assert kaggle_evaluation.main() == 0
    output = capsys.readouterr().out
    assert "N/A: no observations" in output
    assert "%" not in output


def test_unexpected_malformed_response_keeps_expected_denominators(tmp_path):
    fixture = _fixture()
    fixture["response"]["competitions"] = "malformed"
    report = kaggle_evaluation.evaluate(_dataset(tmp_path, [fixture]))
    assert not report.fixture_outcomes_match
    assert report.expected_rows_mapped == 1
    assert all(correct == 0 and total == 1 for _, correct, total in report.field_accuracy)


_UNSUPPORTED_VALUES = {
    "description": TextObservation("Unexpected"),
    "official_url": UrlObservation("https://example.org"),
    "registration_url": UrlObservation("https://example.org"),
    "registration_deadline": DateObservationField(DateOnlyObservation(date(2027, 1, 1))),
    "event_starts": DateObservationField(DateOnlyObservation(date(2027, 1, 1))),
    "event_ends": DateObservationField(DateOnlyObservation(date(2027, 1, 2))),
    "event_timezone": TextObservation("UTC"),
    "format": FormatObservation("online"),
    "eligibility_summary": TextObservation("Unexpected"),
    "title_excerpt": "Unexpected",
}


@pytest.mark.parametrize("field,value", _UNSUPPORTED_VALUES.items())
def test_unsupported_observations_fail_contract(tmp_path, monkeypatch, field, value):
    fixture = _fixture()
    candidate = DiscoveryCandidate(**fixture["expected"]["candidates"][0])
    candidate = replace(candidate, **{field: value})
    monkeypatch.setattr(
        kaggle_evaluation, "map_kaggle_listings", lambda rows: ((candidate,), (), 0)
    )
    report = kaggle_evaluation.evaluate(_dataset(tmp_path, [fixture]))
    assert not report.fixture_outcomes_match
    assert report.exact_row_mappings == report.accepted_row_recall_numerator == 0


def test_all_unsupported_fields_have_negative_coverage():
    assert {field.name for field in fields(DiscoveryCandidate)} == {
        "title",
        "source_url",
        "external_id",
        "publisher_name",
        "source_kind",
        *_UNSUPPORTED_VALUES,
    }


def test_invalid_json_has_clear_error(tmp_path):
    path = tmp_path / "invalid.json"
    path.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="valid UTF-8 JSON"):
        kaggle_evaluation.load_cases(path)
