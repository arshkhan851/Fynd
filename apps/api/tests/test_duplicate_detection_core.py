"""Offline specification tests; never import application database configuration."""

from decimal import Decimal

import pytest

from app.duplicate_detection import core


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Straße STRASSE", ("strasse",)),
        ("İ", ("i\u0307",)),
        ("Edition ² ₂", ("2", "edition")),
        ("Event—2026/AI", ("2026", "ai", "event")),
        ("research\nscience", ("research", "science")),
        ("!!!", ()),
    ],
)
def test_normalization(value, expected):
    assert core.title_tokens(value) == expected


@pytest.mark.parametrize("value", [None, 42, "private\0value", "\ud800", "\x1bsecret"])
def test_invalid_text_is_sanitized(value):
    with pytest.raises(core.DetectionInputError) as error:
        core.title_tokens(value)
    assert str(error.value) == "duplicate_detection_invalid_input"


def test_wrong_unicode_database_fails_closed(monkeypatch):
    monkeypatch.setattr(core.unicodedata, "unidata_version", "99.0.0")
    with pytest.raises(core.DetectionInputError):
        core.title_tokens("title")


def test_jaccard_exact_threshold_and_empty_sets():
    shared = " ".join(f"token{i}" for i in range(23))
    result = core.compare_titles(shared + " 2026", shared + " 2027")
    assert (result.intersection_count, result.union_count, result.eligible) == (23, 25, True)
    smaller = " ".join(f"token{i}" for i in range(22))
    assert not core.compare_titles(smaller + " 2026", smaller + " 2027").eligible
    assert not core.compare_titles("", "").eligible
    assert not core.compare_titles("Hackathon 2026", "Hackathon 2027").eligible
    assert core.compare_titles("one one two", "two one").eligible


@pytest.mark.parametrize(
    ("title", "year", "edition"),
    [
        ("2026 event 2026", 2026, None),
        ("2026 2027 edition", None, 2027),
        ("1899 2200", None, None),
        ("21st edition", None, 21),
        ("edition 12th", None, 12),
        ("11st edition", None, None),
        ("edition 2nd 3rd edition", None, None),
        ("2 edition 3", None, None),
        ("edition 42", None, 42),
        ("Edition ²", None, 2),
    ],
)
def test_occurrence_tokens(title, year, edition):
    assert core.title_year(title) == year
    assert core.title_edition(title) == edition


@pytest.mark.parametrize(
    "value",
    [
        "2026-01-01 12:00:00Z",
        "2026-01-01T12:00:00",
        "2026-01-01T12:00:60Z",
        "2026-01-01T12:00:00.1234567Z",
        "2026-01-01T12:00:00+24:00",
        "2026-01-01T12:00:00+01:60",
        "2026-02-30T12:00:00Z",
        "2026-01-01T24:00:00Z",
        "2026-01-01T12:00:00Z\n",
        None,
    ],
)
def test_timestamp_rejects_non_rfc3339(value):
    with pytest.raises(core.DetectionInputError):
        core.parse_timestamp(value)


def test_timestamp_equivalence_and_fixed_precision():
    assert core.timestamp_text("2026-01-01T12:00:00+05:30") == "2026-01-01T06:30:00.000000Z"
    assert core.timestamp_text("2026-01-01T06:30:00Z") == "2026-01-01T06:30:00.000000Z"


@pytest.mark.parametrize(
    ("right", "result"),
    [
        (("2026-01-02", "2026-01-03", "date"), core.IntervalRelation.OVERLAP),
        (("2026-01-03", "2026-01-04", "date"), core.IntervalRelation.CONFLICT),
        ((None, "2026-01-03", "date"), core.IntervalRelation.INDETERMINATE),
        (("2026-01-03", "2026-01-02", "date"), core.IntervalRelation.INDETERMINATE),
        (
            ("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "timestamp"),
            core.IntervalRelation.INDETERMINATE,
        ),
    ],
)
def test_inclusive_intervals_and_unknown_precision(right, result):
    assert core.compare_intervals(("2026-01-01", "2026-01-02", "date"), right) == result


def priority(**changes):
    values = dict(
        same_competition=False,
        redirected=False,
        occurrence_id_exact=False,
        official_event_url_exact=False,
        title_similar=False,
        organizer_match=False,
        event_overlap=False,
        edition_or_date_conflict=False,
        occurrence_distinction=False,
    )
    return core.review_priority(**(values | changes))


def test_priority_is_not_classification_and_contradictions_do_not_hide_pairs():
    assert priority(occurrence_id_exact=True) == core.Priority.HIGH
    assert priority(official_event_url_exact=True, edition_or_date_conflict=True) == (
        core.Priority.CRITICAL
    )
    assert priority(title_similar=True, organizer_match=True) == core.Priority.MEDIUM
    assert priority(title_similar=True, event_overlap=True, occurrence_distinction=True) == (
        core.Priority.LOW
    )
    assert priority(title_similar=True, organizer_match=True, edition_or_date_conflict=True) == (
        core.Priority.MEDIUM
    )
    assert priority(title_similar=True) is None
    assert priority(organizer_match=True) is None
    assert priority(event_overlap=True) is None
    assert priority(occurrence_id_exact=True, same_competition=True) is None
    assert priority(occurrence_id_exact=True, redirected=True) is None
    assert [item.score for item in core.Priority] == [
        Decimal("0.900"),
        Decimal("0.700"),
        Decimal("0.500"),
        Decimal("0.300"),
    ]


def test_canonical_json_is_order_independent_and_utf8():
    assert core.canonical_json({"z": "Straße", "a": [True, None, 12]}) == (
        '{"a":[true,null,12],"z":"Straße"}'.encode()
    )
    assert core.canonical_json({"b": 2, "a": 1}) == core.canonical_json({"a": 1, "b": 2})
    assert core.canonical_json("\n\0") == b'"\\n\\u0000"'


@pytest.mark.parametrize("value", [1.1, float("nan"), Decimal("0.1"), {1: "x"}, {1, 2}, "\ud800"])
def test_canonical_json_rejects_non_contract_values(value):
    with pytest.raises(core.DetectionInputError):
        core.canonical_json(value)


def test_canonical_json_bound_is_utf8_bytes_and_never_truncates():
    assert len(core.canonical_json("é" * 8191)) == core.DETECTION_LIMIT
    with pytest.raises(core.DetectionLimitError):
        core.canonical_json("é" * 8192)
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(core.DetectionInputError):
        core.canonical_json(cyclic)
