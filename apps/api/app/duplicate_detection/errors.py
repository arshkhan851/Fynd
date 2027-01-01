"""Structured SQLSTATE error classification for duplicate and discovery persistence."""

from __future__ import annotations

from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError

from app.competition_coordination import CoordinationError, Failure

# Only constraints explicitly attributable to a single candidate savepoint may be
# treated as recoverable local failures. Everything else fails closed as fatal.
RECOVERABLE_CANDIDATE_CONSTRAINTS = frozenset(
    {
        "ck_duplicate_candidates_ordered_pair",
        "ck_duplicate_candidates_score_range",
        "ck_field_evidence_field_name",
    }
)

_FATAL_SQLSTATE_CLASSES = frozenset({"08", "25", "40", "53", "58", "XX"})
_FATAL_SQLSTATES = frozenset({"55P03", "57014", "57P01", "57P02", "57P03"})
_CANDIDATE_SQLSTATES = frozenset({"23502", "23503", "23505", "23514"})


def _sqlstate(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return state if isinstance(state, str) else None


def _constraint_name(exc: BaseException) -> str | None:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    name = getattr(diag, "constraint_name", None)
    return name if isinstance(name, str) else None


def is_recoverable_candidate_error(exc: BaseException) -> bool:
    """Return True only for typed local validation or allowlisted DB constraints."""
    if isinstance(exc, CoordinationError):
        return False
    if not isinstance(exc, SQLAlchemyError):
        return False
    if isinstance(exc, OperationalError) or getattr(exc, "connection_invalidated", False):
        return False
    state = _sqlstate(exc)
    if state is None:
        return False
    if state[:2] in _FATAL_SQLSTATE_CLASSES or state in _FATAL_SQLSTATES:
        return False
    if state in _CANDIDATE_SQLSTATES:
        constraint = _constraint_name(exc)
        return constraint in RECOVERABLE_CANDIDATE_CONSTRAINTS
    return False


def fatal_failure_category(exc: SQLAlchemyError) -> Failure:
    """Map fatal database errors to fixed coordination Failure categories."""
    if isinstance(exc, DBAPIError) and getattr(exc, "connection_invalidated", False):
        return Failure.INVALID_CONNECTION
    state = _sqlstate(exc)
    if state is not None:
        if state[:2] == "08" or state in {"57P01", "57P02", "57P03"}:
            return Failure.INVALID_CONNECTION
        if state in {"55P03", "57014"}:
            return Failure.TIMEOUT
        if state == "40P01":
            return Failure.DEADLOCK
    return Failure.DATABASE_ERROR
