"""Bounded, non-executable occurrence templates. No source policy is enabled here.

These immutable objects are inputs to future policy activation, not evidence of
registry authorization. Matchers must still check source and field permissions.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlsplit

from app.discovery.urls import UnsafeSourceUrl, normalize_source_url
from app.duplicate_detection.core import DetectionInputError

_CAPTURES = frozenset({"occurrence_id", "year", "edition", "region", "track"})
_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DIGITS = re.compile(r"[0-9]{1,10}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


@dataclass(frozen=True)
class Capture:
    name: str
    kind: str

    def __post_init__(self):
        if self.name not in _CAPTURES or self.kind not in {"token", "digits"}:
            raise DetectionInputError()


@dataclass(frozen=True)
class Template:
    parts: tuple[str | Capture, ...]

    def __post_init__(self):
        if type(self.parts) is not tuple or not 1 <= len(self.parts) <= 17:
            raise DetectionInputError()
        names = []
        for index, part in enumerate(self.parts):
            if isinstance(part, Capture):
                names.append(part.name)
                if index and isinstance(self.parts[index - 1], Capture):
                    raise DetectionInputError()
            elif not isinstance(part, str) or not part or len(part.encode("utf-8")) > 2048:
                raise DetectionInputError()
        if len(names) > 8 or len(set(names)) != len(names):
            raise DetectionInputError()

    def match(self, value: str) -> tuple[tuple[str, str], ...] | None:
        if not isinstance(value, str) or len(value.encode("utf-8")) > 2048:
            raise DetectionInputError()

        @cache
        def visit(index: int, offset: int) -> tuple[tuple[tuple[str, str], ...], ...]:
            if index == len(self.parts):
                return ((),) if offset == len(value) else ()
            part = self.parts[index]
            if isinstance(part, str):
                if not value.startswith(part, offset):
                    return ()
                return visit(index + 1, offset + len(part))
            expression, bound = (_TOKEN, 128) if part.kind == "token" else (_DIGITS, 10)
            results = []
            for end in range(offset + 1, min(len(value), offset + bound) + 1):
                fragment = value[offset:end]
                if not expression.fullmatch(fragment):
                    break
                for suffix in visit(index + 1, end):
                    results.append(((part.name, fragment), *suffix))
                    if len(results) == 2:
                        return tuple(results)  # Detect ambiguity; never choose a favorable parse.
            return tuple(results)

        matches = visit(0, 0)
        if len(matches) > 1:
            raise DetectionInputError()
        return matches[0] if matches else None


@dataclass(frozen=True)
class IdRule:
    rule_id: str
    template: Template

    def __post_init__(self):
        if not isinstance(self.rule_id, str) or not _ID.fullmatch(self.rule_id):
            raise DetectionInputError()


def match_external_id(value: str, rules: tuple[IdRule, ...]) -> tuple[str, tuple] | None:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 512:
        raise DetectionInputError()
    if type(rules) is not tuple or len(rules) > 64:
        raise DetectionInputError()
    if len({rule.rule_id for rule in rules}) != len(rules):
        raise DetectionInputError()
    matches = [(rule.rule_id, result) for rule in rules if (result := rule.template.match(value))
               is not None]
    if len(matches) > 1:
        raise DetectionInputError()
    return matches[0] if matches else None


@dataclass(frozen=True)
class OfficialRule:
    rule_id: str
    host: str
    path: Template
    query: tuple[tuple[str, Template], ...] = ()

    def __post_init__(self):
        if not isinstance(self.rule_id, str) or not _ID.fullmatch(self.rule_id):
            raise DetectionInputError()
        if not isinstance(self.host, str) or not re.fullmatch(
            r"[a-z0-9]+(?:[.-][a-z0-9]+)*", self.host
        ):
            raise DetectionInputError()
        if not self.path.parts or not isinstance(self.path.parts[0], str):
            raise DetectionInputError()
        if not self.path.parts[0].startswith("/"):
            raise DetectionInputError()
        if sum(part.count("/") for part in self.path.parts if isinstance(part, str)) > 32:
            raise DetectionInputError()
        if type(self.query) is not tuple or len(self.query) > 32:
            raise DetectionInputError()
        names = [key for key, _ in self.query]
        if len(names) != len(set(names)) or any(
            not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", key) for key in names
        ):
            raise DetectionInputError()
        # Captures have one meaning across the entire rule, including query values.
        captures = [part.name for template in (self.path, *(t for _, t in self.query))
                    for part in template.parts if isinstance(part, Capture)]
        if len(captures) > 8 or len(captures) != len(set(captures)):
            raise DetectionInputError()


def match_official_url(
    value: str, rules: tuple[OfficialRule, ...], *, excluded_paths: frozenset[str]
) -> tuple[str, str, tuple] | None:
    if not isinstance(value, str) or len(value.encode("utf-8")) > 2048:
        raise DetectionInputError()
    if type(rules) is not tuple or len(rules) > 64:
        raise DetectionInputError()
    if len({rule.rule_id for rule in rules}) != len(rules):
        raise DetectionInputError()
    try:
        host = (urlsplit(value).hostname or "").lower().rstrip(".")
        # Check exact host BEFORE invoking the existing suffix-capable URL normalizer.
        if host not in {rule.host for rule in rules}:
            return None
        normalized = normalize_source_url(value, {host})
        parts = urlsplit(normalized)
    except (ValueError, UnsafeSourceUrl):
        raise DetectionInputError() from None
    if parts.path in excluded_paths or parts.path == "/":
        return None
    query = tuple(item.partition("=") for item in parts.query.split("&")) if parts.query else ()
    matches = []
    for rule in rules:
        if rule.host != host or len(rule.query) != len(query):
            continue
        captures = rule.path.match(parts.path)
        if captures is None:
            continue
        for (key, template), (actual, equals, raw) in zip(rule.query, query, strict=True):
            extra = template.match(raw) if actual == key and equals else None
            if extra is None:
                break
            captures += extra
        else:
            matches.append((rule.rule_id, normalized, captures))
    if len(matches) > 1:
        raise DetectionInputError()
    return matches[0] if matches else None
