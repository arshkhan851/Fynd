"""Bounded execution of explicitly selected authorized discovery sources."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from sqlalchemy.orm import Session

from app.discovery.kaggle import KaggleDiscoveryAdapter
from app.discovery.ollama import OllamaExtractionClient
from app.discovery.persistence import DiscoverySummary, persist_candidates
from app.discovery.pipeline import run_authorized_extraction_pipeline
from app.discovery.registry import (
    RegistryError,
    SourceRecord,
    authorize_source_execution,
)

MAX_SOURCES_PER_EXECUTION = 5
_HTML_ACCESS_METHODS = frozenset({"html", "structured_html"})
_KAGGLE_ADAPTER = "app.discovery.kaggle"
_KAGGLE_SOURCE_ID = "kaggle"

ExecutionStatus = Literal["succeeded", "existing", "unauthorized", "not_found", "failed"]
ExecutionTrigger = Literal["manual", "scheduled"]


@dataclass(frozen=True, slots=True)
class SourceExecutionOutcome:
    source_id: str
    status: ExecutionStatus
    source_url: str | None = None
    persistence: DiscoverySummary | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class DiscoveryExecutionResult:
    outcomes: tuple[SourceExecutionOutcome, ...]


def _validate_source_ids(source_ids: Sequence[str]) -> tuple[str, ...]:
    if isinstance(source_ids, (str, bytes)) or not isinstance(source_ids, Sequence):
        raise TypeError("source_ids must be an explicit sequence of source IDs")
    if not source_ids:
        raise ValueError("at least one source ID must be selected")
    if len(source_ids) > MAX_SOURCES_PER_EXECUTION:
        raise ValueError(
            f"at most {MAX_SOURCES_PER_EXECUTION} sources may be executed at once"
        )
    if any(not isinstance(source_id, str) or not source_id.strip() for source_id in source_ids):
        raise ValueError("source IDs must be non-empty strings")
    if len(set(source_ids)) != len(source_ids):
        raise ValueError("duplicate source IDs are not allowed in one execution")
    return tuple(source_ids)


def _resolve_authorized_source(
    source_id: str,
    registry_path: str | Path | None,
    trigger: ExecutionTrigger,
) -> tuple[SourceRecord | None, SourceExecutionOutcome | None]:
    try:
        if trigger == "manual":
            authorized = authorize_source_execution(source_id, registry_path)
        else:
            authorized = authorize_source_execution(source_id, registry_path, trigger=trigger)
    except RegistryError as exc:
        message = str(exc)
        if "not registered" in message:
            status: ExecutionStatus = "not_found"
        elif f"source {source_id} fetch refused:" in message:
            status = "unauthorized"
        else:
            status = "failed"
        return None, SourceExecutionOutcome(source_id, status, reason=message)
    except Exception as exc:
        return None, SourceExecutionOutcome(
            source_id,
            "failed",
            reason=f"authorization check failed ({type(exc).__name__})",
        )

    if authorized.id != source_id:
        return None, SourceExecutionOutcome(
            source_id,
            "failed",
            reason="authorization resolved a different source identity",
        )
    return authorized, None


def _run_authorized_source(
    session: Session,
    source: SourceRecord,
    *,
    ollama_client: OllamaExtractionClient,
    registry_path: str | Path | None,
    fetch_transport: httpx.BaseTransport | None,
    trigger: ExecutionTrigger,
) -> DiscoverySummary:
    """Run one allowlisted execution path using an already authorized source record.

    The registry adapter string is deliberately not imported or invoked dynamically.  New
    execution paths must be added here with an explicit source and access-method contract.
    Persistence independently reauthorizes storage and review permissions.
    """
    method = source.access.get("method")
    if method in _HTML_ACCESS_METHODS:
        return run_authorized_extraction_pipeline(
            session,
            source.id,
            source.homepage_url,
            ollama_client=ollama_client,
            registry_path=registry_path,
            fetch_transport=fetch_transport,
            trigger=trigger,
        )

    if (
        source.id == _KAGGLE_SOURCE_ID
        and source.adapter == _KAGGLE_ADAPTER
        and method == "official_client"
    ):
        # Construction occurs only after the executor's fetch authorization.  The adapter
        # retains its own fail-closed guard for direct callers.
        adapter = KaggleDiscoveryAdapter(registry_path=registry_path)
        batch = adapter.discover() if trigger == "manual" else adapter.discover(trigger=trigger)
        if batch.registry_source_id != source.id:
            raise RegistryError("adapter output does not match the authorized source identity")
        return persist_candidates(
            session,
            batch.candidates,
            set(source.access["allowed_hosts"]),
            registry_source_id=source.id,
        )

    raise RegistryError("source adapter configuration is not supported by controlled execution")


def execute_selected_sources(
    session: Session,
    source_ids: Sequence[str],
    *,
    ollama_client: OllamaExtractionClient,
    registry_path: str | Path | None = None,
    fetch_transport: httpx.BaseTransport | None = None,
    trigger: ExecutionTrigger = "manual",
) -> DiscoveryExecutionResult:
    """Execute one bounded batch of explicitly selected registry sources.

    Each source uses its registry homepage URL and is authorized before pipeline invocation;
    the pipeline rechecks fetch authorization and persistence rechecks store/review permission.
    A nested transaction isolates an unexpected source failure from later selections. The
    caller retains ownership of the outer transaction and must commit or roll it back.
    """
    if trigger not in {"manual", "scheduled"}:
        raise ValueError("trigger must be 'manual' or 'scheduled'")
    selected_ids = _validate_source_ids(source_ids)
    outcomes: list[SourceExecutionOutcome] = []

    for source_id in selected_ids:
        source, authorization_failure = _resolve_authorized_source(
            source_id, registry_path, trigger
        )
        if authorization_failure is not None:
            outcomes.append(authorization_failure)
            continue

        assert source is not None
        try:
            with session.begin_nested():
                summary = _run_authorized_source(
                    session,
                    source,
                    ollama_client=ollama_client,
                    registry_path=registry_path,
                    fetch_transport=fetch_transport,
                    trigger=trigger,
                )
        except Exception as exc:
            outcomes.append(
                SourceExecutionOutcome(
                    source_id,
                    "failed",
                    source.homepage_url,
                    reason=f"execution failed ({type(exc).__name__})",
                )
            )
            continue

        if summary.failed:
            status: ExecutionStatus = "failed"
            reason = "persistence reported a candidate failure"
        elif summary.discovered:
            status = "succeeded"
            reason = None
        elif summary.existing:
            status = "existing"
            reason = None
        else:
            status = "failed"
            reason = "execution produced no persisted or existing candidate"
        outcomes.append(
            SourceExecutionOutcome(
                source_id,
                status,
                source.homepage_url,
                persistence=summary,
                reason=reason,
            )
        )

    return DiscoveryExecutionResult(tuple(outcomes))
