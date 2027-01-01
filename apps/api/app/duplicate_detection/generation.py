"""Opt-in deterministic duplicate candidate generation (disabled by default).

Never automatically merges, redirects, deletes, or alters reviewed pairs.
Real-source strong anchors require explicitly approved occurrence-scope manifests;
none are enabled by default in v1.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.competition_coordination import require_coordination
from app.duplicate_detection.core import (
    ALGORITHM_VERSION,
    DETECTION_LIMIT,
    Priority,
    canonical_json,
)
from app.models import DuplicateCandidate


@dataclass(frozen=True)
class CandidateProposal:
    competition_a_id: int
    competition_b_id: int
    priority: Priority
    envelope: dict[str, Any]


def upsert_pending_candidate(
    session: Session,
    proposal: CandidateProposal,
    *,
    enabled: bool = False,
) -> str:
    """Create or deterministically replace a pending pair under coordination.

    Returns ``"disabled"``, ``"inserted"``, ``"updated"``, ``"unchanged"``, or
    ``"reviewed_untouched"``. Never modifies a non-pending row or another
    algorithm version.
    """
    if not enabled:
        return "disabled"
    require_coordination(session)
    a_id, b_id = proposal.competition_a_id, proposal.competition_b_id
    if type(a_id) is not int or type(b_id) is not int or a_id <= 0 or a_id >= b_id:
        raise ValueError("ordered distinct positive competition IDs required")
    envelope_bytes = canonical_json(proposal.envelope, limit=DETECTION_LIMIT)
    if (
        proposal.envelope.get("schema_version") != 1
        or proposal.envelope.get("algorithm_version") != ALGORITHM_VERSION
        or proposal.envelope.get("pair") != [a_id, b_id]
        or proposal.envelope.get("priority") != proposal.priority.value
    ):
        raise ValueError("proposal envelope metadata mismatch")

    score = proposal.priority.score
    stmt = (
        pg_insert(DuplicateCandidate)
        .values(
            competition_a_id=a_id,
            competition_b_id=b_id,
            score=score,
            matching_signals=proposal.envelope,
            algorithm_version=ALGORITHM_VERSION,
            review_state="pending",
        )
        .on_conflict_do_nothing(
            index_elements=[
                DuplicateCandidate.competition_a_id,
                DuplicateCandidate.competition_b_id,
            ]
        )
        .returning(DuplicateCandidate.competition_a_id)
    )
    inserted = session.scalar(stmt)
    if inserted is not None:
        return "inserted"

    existing = session.scalar(
        select(DuplicateCandidate)
        .where(
            DuplicateCandidate.competition_a_id == a_id,
            DuplicateCandidate.competition_b_id == b_id,
        )
        .with_for_update()
    )
    if existing is None:
        return "unchanged"
    if (
        existing.review_state != "pending"
        or existing.algorithm_version != ALGORITHM_VERSION
    ):
        return "reviewed_untouched"
    if (
        existing.score == score
        and canonical_json(existing.matching_signals, limit=DETECTION_LIMIT) == envelope_bytes
    ):
        return "unchanged"
    existing.score = score
    existing.matching_signals = proposal.envelope
    session.flush()
    return "updated"
