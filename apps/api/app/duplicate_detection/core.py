"""Pure v1 normalization and review ranking. No database or authorization side effects.

Callers must resolve authorized evidence before using these primitives. A positive
comparison is neither authorization nor a human duplicate classification.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

ALGORITHM_VERSION = "fynd-duplicate-v1.0.0"
UNICODE_VERSION = "14.0.0"
DETECTION_LIMIT = 16 * 1024
ASSESSMENT_LIMIT = 1024 * 1024
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_ORDINAL = re.compile(r"([0-9]+)(st|nd|rd|th)?")


class DetectionInputError(ValueError):
    """Fixed safe diagnostic, never includes rejected input."""

    def __init__(self) -> None:
        super().__init__("duplicate_detection_invalid_input")


class DetectionLimitError(ValueError):
    def __init__(self) -> None:
        super().__init__("duplicate_detection_context_limit")


def normalize_text(value: str) -> str:
    if unicodedata.unidata_version != UNICODE_VERSION:
        raise DetectionInputError()
    if not isinstance(value, str) or any(
        unicodedata.category(char) == "Cs"
        or (unicodedata.category(char) == "Cc" and char not in "\t\n\r\f\v")
        for char in value
    ):
        raise DetectionInputError()
    return unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", value).casefold())


def _ordered_tokens(value: str) -> tuple[str, ...]:
    groups: list[str] = []
    current: list[str] = []
    for char in normalize_text(value):
        if unicodedata.category(char)[0] in "LMN":
            current.append(char)
        elif current:
            groups.append("".join(current))
            current.clear()
    if current:
        groups.append("".join(current))
    return tuple(groups)


def title_tokens(value: str) -> tuple[str, ...]:
    return tuple(sorted(set(_ordered_tokens(value))))


@dataclass(frozen=True)
class TitleComparison:
    intersection_count: int
    union_count: int

    @property
    def eligible(self) -> bool:
        return self.union_count > 0 and 100 * self.intersection_count >= 92 * self.union_count


def compare_titles(left: str, right: str) -> TitleComparison:
    a, b = set(title_tokens(left)), set(title_tokens(right))
    return TitleComparison(len(a & b), len(a | b))


def title_year(value: str) -> int | None:
    years = {
        int(token)
        for token in title_tokens(value)
        if re.fullmatch(r"[0-9]{4}", token) and 1900 <= int(token) <= 2199
    }
    return next(iter(years)) if len(years) == 1 else None


def title_edition(value: str) -> int | None:
    tokens = _ordered_tokens(value)
    numbers: list[int] = []
    for index, token in enumerate(tokens):
        if token != "edition":
            continue
        for neighbor in (index - 1, index + 1):
            if not 0 <= neighbor < len(tokens):
                continue
            match = _ORDINAL.fullmatch(tokens[neighbor])
            if not match:
                continue
            # Bound conversion independently of Python's configurable integer limit.
            if len(match[1]) > 128:
                return None
            number = int(match[1])
            suffix = (
                "th"
                if 11 <= number % 100 <= 13
                else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
            )
            if match[2] is not None and match[2] != suffix:
                return None
            numbers.append(number)
    return numbers[0] if len(numbers) == 1 else None


def parse_date(value: str) -> date:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise DetectionInputError()
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise DetectionInputError() from None


def parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise DetectionInputError()
    # fromisoformat normalizes out-of-range offset minutes; reject them first.
    if value[-1] != "Z" and (int(value[-5:-3]) > 23 or int(value[-2:]) > 59):
        raise DetectionInputError()
    try:
        return datetime.fromisoformat(value).astimezone(UTC)
    except (ValueError, OverflowError):
        raise DetectionInputError() from None


def timestamp_text(value: str) -> str:
    return parse_timestamp(value).isoformat(timespec="microseconds").replace("+00:00", "Z")


class IntervalRelation(StrEnum):
    OVERLAP = "overlap"
    CONFLICT = "conflict"
    INDETERMINATE = "indeterminate"


def compare_intervals(
    left: tuple[str | None, str | None, str],
    right: tuple[str | None, str | None, str],
) -> IntervalRelation:
    """Endpoints, then explicit precision. Invalid/missing/mixed input is unknown."""
    if left[2] != right[2] or left[2] not in {"date", "timestamp"}:
        return IntervalRelation.INDETERMINATE
    parser = parse_date if left[2] == "date" else parse_timestamp
    try:
        a, b, c, d = (parser(value) for value in (*left[:2], *right[:2]))
    except DetectionInputError:
        return IntervalRelation.INDETERMINATE
    if a > b or c > d:
        return IntervalRelation.INDETERMINATE
    return IntervalRelation.OVERLAP if max(a, c) <= min(b, d) else IntervalRelation.CONFLICT


class Priority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"

    @property
    def score(self) -> Decimal:
        return {
            self.CRITICAL: Decimal("0.900"),
            self.HIGH: Decimal("0.700"),
            self.MEDIUM: Decimal("0.500"),
            self.LOW: Decimal("0.300"),
        }[self]


def review_priority(
    *,
    same_competition: bool,
    redirected: bool,
    occurrence_id_exact: bool,
    official_event_url_exact: bool,
    title_similar: bool,
    organizer_match: bool,
    event_overlap: bool,
    edition_or_date_conflict: bool,
    occurrence_distinction: bool,
) -> Priority | None:
    """Rank resolved signals only; callers may not infer anchors from generic URLs."""
    if same_competition or redirected:
        return None
    strong = occurrence_id_exact or official_event_url_exact
    if not (strong or (title_similar and (organizer_match or event_overlap))):
        return None
    if strong:
        return Priority.CRITICAL if edition_or_date_conflict else Priority.HIGH
    return Priority.LOW if occurrence_distinction else Priority.MEDIUM


def canonical_json(value: Any, *, limit: int = DETECTION_LIMIT) -> bytes:
    """Canonical bounded JSON. Reject floats, coercion, invalid Unicode and cycles."""

    def validate(item: Any, ancestors: frozenset[int]) -> None:
        if item is None or type(item) in (bool, int):
            return
        if isinstance(item, str):
            if any(unicodedata.category(char) == "Cs" for char in item):
                raise DetectionInputError()
            return
        if type(item) not in (dict, list) or id(item) in ancestors:
            raise DetectionInputError()
        ancestry = ancestors | {id(item)}
        if isinstance(item, dict):
            for key, member in item.items():
                if not isinstance(key, str):
                    raise DetectionInputError()
                validate(key, ancestry)
                validate(member, ancestry)
        else:
            for member in item:
                validate(member, ancestry)

    if type(limit) is not int or not 0 < limit <= ASSESSMENT_LIMIT:
        raise DetectionInputError()
    try:
        validate(value, frozenset())
        result = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    except (RecursionError, ValueError, UnicodeError):
        raise DetectionInputError() from None
    if len(result) > limit:
        raise DetectionLimitError()
    return result
