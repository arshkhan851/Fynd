"""Bounded execution of explicitly selected authorized discovery sources."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import httpx
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.competition_coordination import CoordinationError, enroll_session
from app.discovery.extraction_persistence import persist_extraction_candidate
from app.discovery.kaggle import KaggleDiscoveryAdapter
from app.discovery.ollama import OllamaExtractionClient
from app.discovery.persistence import DiscoverySummary, persist_candidates
from app.discovery.pipeline import prepare_html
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


def _prepare_source(
    source: SourceRecord,
    *,
    ollama_client: OllamaExtractionClient,
    registry_path: str | Path | None,
    fetch_transport: httpx.BaseTransport | None,
    trigger: ExecutionTrigger,
) -> object:
    """Prepare one allowlisted source without opening a database transaction.

    The registry adapter string is deliberately not imported or invoked dynamically.  New
    execution paths must be added here with an explicit source and access-method contract.
    Persistence independently reauthorizes storage and review permissions.
    """
    method = source.access.get("method")
    if method in _HTML_ACCESS_METHODS:
        return prepare_html(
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
        return batch.candidates

    raise RegistryError("source adapter configuration is not supported by controlled execution")


def _persist_source(session, source, prepared, *, registry_path, trigger):
    current, failure = _resolve_authorized_source(source.id, registry_path, trigger)
    if failure is not None or current != source:
        raise RegistryError("source authorization changed before persistence")
    if source.access.get("method") in _HTML_ACCESS_METHODS:
        return persist_extraction_candidate(session, prepared)
    return persist_candidates(session, prepared, set(current.access["allowed_hosts"]),
                              registry_source_id=source.id)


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

    All remote work is prepared before persistence begins. The supplied Session must be
    clean (no active transaction); callers retain ownership of the resulting persistence
    transaction and must commit or roll it back. Per-source savepoints isolate failures.
    For enforced process deadlines use runtime.execute_discovery with a session factory.
    """
    if trigger not in {"manual", "scheduled"}:
        raise ValueError("trigger must be 'manual' or 'scheduled'")
    selected_ids = _validate_source_ids(source_ids)
    bind = session.get_bind()
    if session.in_transaction() or (isinstance(bind, Connection) and bind.in_transaction()):
        raise ValueError("discovery requires a session without an active transaction")
    prepared_sources = []
    for source_id in selected_ids:
        source, authorization_failure = _resolve_authorized_source(
            source_id, registry_path, trigger
        )
        if authorization_failure is not None:
            prepared_sources.append((None, authorization_failure, None))
            continue

        assert source is not None
        try:
            prepared = _prepare_source(
                source, ollama_client=ollama_client, registry_path=registry_path,
                fetch_transport=fetch_transport, trigger=trigger,
            )
            prepared_sources.append((source, None, prepared))
        except CoordinationError:
            raise
        except Exception as exc:
            prepared_sources.append((None, SourceExecutionOutcome(
                source_id, "failed", source.homepage_url,
                reason=f"execution failed ({type(exc).__name__})",
            ), None))

    return _persist_prepared_sources(session, prepared_sources,
                                     registry_path=registry_path, trigger=trigger)


def _persist_prepared_sources(session, prepared_sources, *, registry_path=None, trigger="manual"):
    """Parent-only persistence phase; contains no remote discovery calls."""
    if any(failure is None for _, failure, _ in prepared_sources):
        enroll_session(session)
    outcomes = []
    for source, failure, prepared in prepared_sources:
        if failure is not None:
            outcomes.append(failure)
            continue
        source_id = source.id
        try:
            with session.begin_nested():
                summary = _persist_source(
                    session, source, prepared, registry_path=registry_path, trigger=trigger,
                )
        except CoordinationError:
            raise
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
