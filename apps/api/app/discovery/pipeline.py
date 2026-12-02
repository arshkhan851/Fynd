"""End-to-end authorized discovery extraction entry point."""

from pathlib import Path

import httpx
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.discovery.extraction_persistence import persist_extraction_candidate
from app.discovery.ollama import OllamaExtractionClient
from app.discovery.orchestration import AuthorizedExtractionResult, AuthorizedSourceExtraction
from app.discovery.persistence import DiscoverySummary


def prepare_html(
    registry_source_id: str,
    source_url: str,
    *,
    ollama_client: OllamaExtractionClient,
    registry_path: str | Path | None = None,
    fetch_transport: httpx.BaseTransport | None = None,
    trigger: str = "manual",
) -> AuthorizedExtractionResult:
    """Remote discovery only; no session and no persistence."""
    return AuthorizedSourceExtraction(
        ollama_client,
        registry_path=registry_path,
        transport=fetch_transport,
    ).extract(registry_source_id, source_url, trigger=trigger)


def run_authorized_extraction_pipeline(
    session: Session, registry_source_id: str, source_url: str, *,
    ollama_client: OllamaExtractionClient, registry_path: str | Path | None = None,
    fetch_transport: httpx.BaseTransport | None = None, trigger: str = "manual",
) -> DiscoverySummary:
    """Compatibility entry point. A real Session must have no active transaction."""
    if isinstance(session, Session):
        bind = session.get_bind()
        if session.in_transaction() or (isinstance(bind, Connection) and bind.in_transaction()):
            raise ValueError("discovery requires a session without an active transaction")
    extraction = prepare_html(
        registry_source_id, source_url, ollama_client=ollama_client,
        registry_path=registry_path, fetch_transport=fetch_transport, trigger=trigger,
    )
    return persist_extraction_candidate(session, extraction)
