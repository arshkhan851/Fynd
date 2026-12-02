"""Reusable discovery primitives; source adapters can be added independently."""

from importlib import import_module

# Preserve public imports without loading the database in discovery-only workers.
_EXPORTS = {
    "DiscoveryCandidate": "candidates",
    "DiscoveryExecutionResult": "execution",
    "SourceExecutionOutcome": "execution",
    "execute_selected_sources": "execution",
    "persist_extraction_candidate": "extraction_persistence",
    "DiscoverySummary": "persistence",
    "persist_candidates": "persistence",
    "run_authorized_extraction_pipeline": "pipeline",
}


def __getattr__(name):
    if name not in _EXPORTS:
        raise AttributeError(name)
    value = getattr(import_module(f"app.discovery.{_EXPORTS[name]}"), name)
    globals()[name] = value
    return value

__all__ = [
    "DiscoveryCandidate",
    "DiscoveryExecutionResult",
    "DiscoverySummary",
    "SourceExecutionOutcome",
    "execute_selected_sources",
    "persist_candidates",
    "persist_extraction_candidate",
    "run_authorized_extraction_pipeline",
]
