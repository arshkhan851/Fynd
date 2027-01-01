"""Authorization-aware assessment, impact tokens, and deep redaction serializer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.discovery.registry import (
    RegistryError,
    authorization_decision,
    load_registry,
)
from app.discovery.urls import UnsafeSourceUrl, normalize_source_url
from app.duplicate_detection.core import (
    ALGORITHM_VERSION,
    ASSESSMENT_LIMIT,
    DetectionInputError,
    canonical_json,
    normalize_text,
    parse_date,
)
from app.duplicate_detection.epochs import (
    GLOBAL_REGISTRY_KEY,
    compute_registry_valid_until,
    field_epoch_key,
    read_epoch_vector,
    source_sentinel_key,
    validate_epoch_vector,
)
from app.models import (
    Competition,
    CompetitionChangeEvent,
    CompetitionChangeRequest,
    CompetitionOrganizer,
    CompetitionSource,
    DuplicateCandidate,
    DuplicateDecisionEvent,
    FieldEvidence,
    Organizer,
    OrganizerSubmission,
    SourcePublisher,
)

ASSESSMENT_SCHEMA_VERSION = 1
IMPACT_SCHEMA_VERSION = 1
MAX_EVIDENCE_ROWS = 10_000
MAX_OVERLAPPING_PAIRS = 1_000

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[4] / "docs" / "sources" / "registry.toml"


@dataclass(frozen=True)
class PolicyContext:
    """Single immutable validated registry snapshot bound to one UTC eval_time."""

    eval_time: datetime
    registry: Any | None
    unavailable: bool
    unavailable_reason: str | None = None


def load_policy_context(
    *, eval_time: datetime, registry_path: str | Path | None = None
) -> PolicyContext:
    """Load the registry once using explicit UTC date; distinguishes unavailability.

    Because registry validation is whole-registry and fail-closed, an unrelated
    invalid registry entry produces ``unavailable=True`` rather than falsely
    claiming a durable classification invalidation.
    """
    utc_time = eval_time.astimezone(UTC)
    target = DEFAULT_REGISTRY_PATH if registry_path is None else Path(registry_path)
    try:
        registry = load_registry(target, today=utc_time.date())
    except (OSError, RegistryError):
        return PolicyContext(
            eval_time=utc_time,
            registry=None,
            unavailable=True,
            unavailable_reason="authorization_registry_unavailable",
        )
    return PolicyContext(eval_time=utc_time, registry=registry, unavailable=False)


def _iso_utc(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _safe_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return parse_date(value)
    except DetectionInputError:
        return None


def _authorize_evidence_field(
    db: Session,
    policy: PolicyContext,
    competition_id: int,
    source: CompetitionSource,
    evidence: FieldEvidence,
) -> tuple[bool, str, datetime | None]:
    """Check field-level permission, ownership, source identity, URL, and grant.

    Operation authorization alone NEVER authorizes arbitrary stored evidence.
    """
    if evidence.competition_id != competition_id or source.competition_id != competition_id:
        return False, "provenance_unresolved", None
    if evidence.source_id != source.id:
        return False, "provenance_unresolved", None
    if source.source_kind == "manual":
        return False, "provenance_unresolved", None
    if source.organizer_submission_id is not None:
        submission = db.get(OrganizerSubmission, source.organizer_submission_id)
        if (
            submission is None
            or submission.status != "approved"
            or submission.approved_competition_id != competition_id
        ):
            return False, "current_authorization_denied", None
        return True, "approved_submission", None
    if not source.registry_source_id:
        return False, "provenance_unresolved", None
    if policy.unavailable or policy.registry is None:
        return False, "authorization_registry_unavailable", None
    record = policy.registry.get_source(source.registry_source_id)
    if record is None or record.id != source.registry_source_id:
        return False, "current_authorization_denied", None
    allowed_hosts = set(record.access.get("allowed_hosts", ()))
    if not source.source_url or not allowed_hosts:
        return False, "current_authorization_denied", None
    try:
        normalize_source_url(source.source_url, allowed_hosts)
    except UnsafeSourceUrl:
        return False, "current_authorization_denied", None
    # Both store and internal_review must pass with explicit UTC today and trigger=None.
    today = policy.eval_time.date()
    store_decision = authorization_decision(
        policy.registry, record, today=today, operation="store", trigger=None
    )
    review_decision = authorization_decision(
        policy.registry, record, today=today, operation="internal_review", trigger=None
    )
    if not store_decision.allowed or not review_decision.allowed:
        return False, "current_authorization_denied", None
    permitted_fields = set(record.use.get("fields", ()))
    if evidence.field_name not in permitted_fields:
        return False, "current_authorization_denied", None
    # Title permission also governs source_external_id metadata; no extra bypass allowed.
    valid_until = compute_registry_valid_until(
        next_audit_due=_safe_date(record.audit.get("next_audit_due")),
        grant_status=record.permission.get("grant", {}).get("status"),
        grant_expires_on=_safe_date(record.permission.get("grant", {}).get("expires_on")),
        contact_url_checked_on=_safe_date(policy.registry.contact_url_checked_on),
    )
    return True, "registry_authorized", valid_until


def _canonical_field_attribution(
    db: Session, competition: Competition, field_name: str, current_value: Any
) -> tuple[bool, str, dict[str, Any] | None]:
    """Verify manual/canonical scalar/date attribution via applied CompetitionChangeEvent."""
    rows = db.execute(
        select(CompetitionChangeEvent)
        .join(
            CompetitionChangeRequest,
            CompetitionChangeRequest.id == CompetitionChangeEvent.request_id,
        )
        .where(
            CompetitionChangeEvent.competition_id == competition.id,
            CompetitionChangeEvent.new_status == "applied",
        )
        .order_by(CompetitionChangeEvent.after_revision.desc(), CompetitionChangeEvent.id.desc())
        .limit(50)
    ).scalars().all()
    expected = current_value.isoformat() if hasattr(current_value, "isoformat") else current_value
    for event in rows:
        before = event.before_values or {}
        after = event.after_values or {}
        if field_name in after and before.get(field_name) != after.get(field_name):
            if after.get(field_name) == expected:
                return (
                    True,
                    "canonical_change_attributed",
                    {
                        "competition_id": competition.id,
                        "competition_revision": competition.revision,
                        "change_event_id": str(event.id),
                        "column": field_name,
                    },
                )
            return False, "provenance_unresolved", None
    return False, "provenance_unresolved", None


def _normalize_organizer_name(value: str | None) -> str | None:
    """Normalize organizer names via duplicate-detection Unicode NFKC + casefold rules."""
    if not isinstance(value, str):
        return None
    try:
        normalized = " ".join(normalize_text(value).split())
    except DetectionInputError:
        return None
    return normalized or None


def project_competition_title(
    db: Session,
    policy: PolicyContext,
    competition: Competition,
) -> str | dict[str, Any] | None:
    """Authorize a competition's canonical title using the same rules as detail view."""
    if competition.title is None:
        return None
    rows = db.execute(
        select(FieldEvidence, CompetitionSource)
        .join(CompetitionSource, CompetitionSource.id == FieldEvidence.source_id)
        .where(
            FieldEvidence.competition_id == competition.id,
            CompetitionSource.competition_id == competition.id,
            FieldEvidence.field_name == "title",
            FieldEvidence.review_state == "selected",
        )
        .order_by(FieldEvidence.id)
    ).all()
    if rows:
        for evidence, source in rows:
            allowed, _reason, _bound = _authorize_evidence_field(
                db, policy, competition.id, source, evidence
            )
            if not allowed:
                return {"redacted": True, "reason": "current_authorization_denied"}
        return competition.title
    orphan_selected = db.scalar(
        select(FieldEvidence.id)
        .where(
            FieldEvidence.competition_id == competition.id,
            FieldEvidence.field_name == "title",
            FieldEvidence.review_state == "selected",
        )
        .limit(1)
    )
    if orphan_selected is not None:
        return {"redacted": True, "reason": "current_authorization_denied"}
    ok, _attr_reason, _attr = _canonical_field_attribution(
        db, competition, "title", competition.title
    )
    if ok:
        return competition.title
    return {"redacted": True, "reason": "provenance_unresolved"}


def _organizer_attribution(
    db: Session, competition_id: int
) -> list[dict[str, Any]]:
    """Conservative H2 organizer attribution: never invent missing provenance."""
    links = db.execute(
        select(CompetitionOrganizer, Organizer)
        .join(Organizer, Organizer.id == CompetitionOrganizer.organizer_id)
        .where(CompetitionOrganizer.competition_id == competition_id)
        .order_by(Organizer.id)
    ).all()
    if not links:
        return []
    submissions = db.scalars(
        select(OrganizerSubmission)
        .where(
            OrganizerSubmission.approved_competition_id == competition_id,
            OrganizerSubmission.status == "approved",
        )
        .order_by(OrganizerSubmission.id)
    ).all()
    # CompetitionOrganizer has no submission/source FK. Only emit positive attribution
    # when there is a single organizer link, a single approved submission linked to this
    # competition, and both organizer names match under core.normalize_text().
    unambiguous_single = False
    if len(links) == 1 and len(submissions) == 1:
        _single_link, single_organizer = links[0]
        single_submission = submissions[0]
        org_name = _normalize_organizer_name(single_organizer.name)
        sub_name = _normalize_organizer_name(single_submission.organizer_name)
        unambiguous_single = (
            single_submission.status == "approved"
            and single_submission.approved_competition_id == competition_id
            and org_name is not None
            and sub_name is not None
            and org_name == sub_name
        )
    output: list[dict[str, Any]] = []
    for _link, organizer in links:
        if unambiguous_single:
            output.append(
                {
                    "organizer_id": organizer.id,
                    "name": organizer.name,
                    "attribution": "approved_submission",
                    "authorized": True,
                }
            )
        else:
            output.append(
                {
                    "organizer_id": organizer.id,
                    "name": None,
                    "attribution": "unknown",
                    "authorized": False,
                    "redacted": True,
                    "reason": "provenance_unresolved",
                }
            )
    return output


def _epoch_keys_for_sources(
    sources: list[CompetitionSource], evidence_by_source: dict[int, list[FieldEvidence]]
) -> list[tuple[str, str, str]]:
    keys: list[tuple[str, str, str]] = [GLOBAL_REGISTRY_KEY]
    for source in sources:
        if source.registry_source_id:
            keys.append(source_sentinel_key("registry", source.registry_source_id))
            for item in evidence_by_source.get(source.id, ()):
                keys.append(field_epoch_key("registry", source.registry_source_id, item.field_name))
        elif source.organizer_submission_id is not None:
            keys.append(
                source_sentinel_key("approved_submission", str(source.organizer_submission_id))
            )
    return keys


def build_pair_assessment(
    db: Session,
    *,
    a_id: int,
    b_id: int,
    policy: PolicyContext,
    redirect_overrides: dict[int, int | None] | None = None,
) -> dict[str, Any]:
    """Compute bounded current assessment, dependency vector, and digest for (a_id, b_id)."""
    candidate = db.get(DuplicateCandidate, (a_id, b_id))
    if candidate is None:
        raise ValueError("duplicate candidate was not found")
    competitions = db.scalars(
        select(Competition).where(Competition.id.in_((a_id, b_id))).order_by(Competition.id)
    ).all()
    if len(competitions) != 2:
        raise ValueError("one or both competitions were not found")
    comp_map = {c.id: c for c in competitions}

    def _redirect(cid: int) -> int | None:
        if redirect_overrides is not None and cid in redirect_overrides:
            return redirect_overrides[cid]
        return comp_map[cid].duplicate_of_id

    incomplete_reasons: list[str] = []
    evidence_count = 0
    valid_until_bounds: list[datetime] = []
    epoch_keys: list[tuple[str, str, str]] = [GLOBAL_REGISTRY_KEY]
    projected_competitions: list[dict[str, Any]] = []

    if policy.unavailable:
        incomplete_reasons.append(policy.unavailable_reason or "authorization_registry_unavailable")

    for comp_id in (a_id, b_id):
        comp = comp_map[comp_id]
        sources = db.scalars(
            select(CompetitionSource)
            .where(CompetitionSource.competition_id == comp_id)
            .order_by(CompetitionSource.id)
        ).all()
        publishers = {
            row.id: row.name
            for row in db.scalars(
                select(SourcePublisher).where(
                    SourcePublisher.id.in_(
                        {s.publisher_id for s in sources if s.publisher_id is not None}
                    )
                )
            ).all()
        } if any(s.publisher_id is not None for s in sources) else {}

        evidence_by_source: dict[int, list[FieldEvidence]] = {}
        projected_sources: list[dict[str, Any]] = []
        denied_selected_fields: set[str] = set()

        for source in sources:
            remaining = MAX_EVIDENCE_ROWS - evidence_count + 1
            if remaining <= 0:
                incomplete_reasons.append("evidence_limit_exceeded")
                break
            rows = db.scalars(
                select(FieldEvidence)
                .where(
                    FieldEvidence.competition_id == comp_id,
                    FieldEvidence.source_id == source.id,
                )
                .order_by(FieldEvidence.id)
                .limit(remaining)
            ).all()
            evidence_count += len(rows)
            if evidence_count > MAX_EVIDENCE_ROWS:
                incomplete_reasons.append("evidence_limit_exceeded")
                rows = rows[: max(0, len(rows) - (evidence_count - MAX_EVIDENCE_ROWS))]
            evidence_by_source[source.id] = rows

            projected_evidence: list[dict[str, Any]] = []
            for item in rows:
                allowed, reason, bound = _authorize_evidence_field(
                    db, policy, comp_id, source, item
                )
                if bound is not None:
                    valid_until_bounds.append(bound)
                if allowed:
                    projected_evidence.append(
                        {
                            "id": item.id,
                            "field_name": item.field_name,
                            "field_key": item.field_key,
                            "review_state": item.review_state,
                            "observed_at": _iso_utc(item.observed_at),
                            "confidence": (
                                str(item.confidence) if item.confidence is not None else None
                            ),
                            "observed_value": item.observed_value,
                            "excerpt": item.evidence_excerpt,
                            "redacted": False,
                            "authorization_reason": reason,
                        }
                    )
                else:
                    if item.review_state == "selected":
                        denied_selected_fields.add(item.field_name)
                    projected_evidence.append(
                        {
                            "id": item.id,
                            "field_name": item.field_name,
                            "field_key": item.field_key,
                            "review_state": item.review_state,
                            "redacted": True,
                            "authorization_reason": reason,
                        }
                    )
            source_url_allowed = bool(
                source.source_url
                and not policy.unavailable
                and (
                    source.organizer_submission_id is not None
                    or (
                        source.registry_source_id
                        and any(not e["redacted"] for e in projected_evidence)
                    )
                )
            )
            projected_sources.append(
                {
                    "id": source.id,
                    "source_kind": source.source_kind,
                    "publisher": publishers.get(source.publisher_id),
                    "registry_source_id": source.registry_source_id,
                    "check_status": source.check_status,
                    "source_url": source.source_url if source_url_allowed else None,
                    "source_url_redacted": bool(source.source_url) and not source_url_allowed,
                    "evidence": projected_evidence,
                }
            )

        epoch_keys.extend(_epoch_keys_for_sources(sources, evidence_by_source))

        # Project canonical fields conservatively: denied selected blocks canonical fallback.
        canonical_fields: dict[str, Any] = {}
        for col, ev_field in (
            ("title", "title"),
            ("official_url", "official_url"),
            ("registration_url", "registration_url"),
            ("registration_deadline_on", "registration_deadline"),
            ("registration_deadline_at", "registration_deadline"),
            ("event_starts_on", "event_starts"),
            ("event_starts_at", "event_starts"),
            ("event_ends_on", "event_ends"),
            ("event_ends_at", "event_ends"),
        ):
            raw_val = getattr(comp, col)
            if raw_val is None:
                canonical_fields[col] = None
            elif ev_field in denied_selected_fields:
                canonical_fields[col] = {"redacted": True, "reason": "current_authorization_denied"}
            else:
                has_authorized_ev = any(
                    not e["redacted"]
                    and e["field_name"] == ev_field
                    and e["review_state"] == "selected"
                    for s in projected_sources
                    for e in s["evidence"]
                )
                if has_authorized_ev:
                    canonical_fields[col] = (
                        raw_val.isoformat() if hasattr(raw_val, "isoformat") else raw_val
                    )
                else:
                    ok, _attr_reason, _attr = _canonical_field_attribution(db, comp, col, raw_val)
                    if ok:
                        canonical_fields[col] = (
                            raw_val.isoformat() if hasattr(raw_val, "isoformat") else raw_val
                        )
                    else:
                        canonical_fields[col] = {
                            "redacted": True,
                            "reason": "provenance_unresolved",
                        }

        projected_competitions.append(
            {
                "id": comp.id,
                "revision": comp.revision,
                "assessment_revision": comp.assessment_revision,
                "publication_state": comp.publication_state,
                "duplicate_of_id": _redirect(comp.id),
                "fields": canonical_fields,
                "organizers": _organizer_attribution(db, comp_id),
                "sources": projected_sources,
            }
        )

    epoch_vector = read_epoch_vector(db, epoch_keys)
    earliest_valid_until = min(valid_until_bounds) if valid_until_bounds else None
    unique_reasons = sorted(set(incomplete_reasons))

    digest_basis = {
        "schema_version": ASSESSMENT_SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "pair": [a_id, b_id],
        "review_revision": candidate.review_revision,
        "assessment_revisions": [
            comp_map[a_id].assessment_revision,
            comp_map[b_id].assessment_revision,
        ],
        "redirects": [_redirect(a_id), _redirect(b_id)],
        "epoch_vector": epoch_vector,
        "valid_until": _iso_utc(earliest_valid_until),
        "incomplete_reasons": unique_reasons,
        "competitions": projected_competitions,
    }
    digest = sha256(canonical_json(digest_basis, limit=ASSESSMENT_LIMIT)).hexdigest()
    return {
        "schema_version": ASSESSMENT_SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "evaluated_at": _iso_utc(policy.eval_time),
        "valid_until": _iso_utc(earliest_valid_until),
        "assessment_complete": not unique_reasons,
        "incomplete_reasons": unique_reasons,
        "assessment_digest": f"dup-assess-v1:{digest}",
        "assessment_revisions": {
            "a": comp_map[a_id].assessment_revision,
            "b": comp_map[b_id].assessment_revision,
        },
        "epoch_vector": epoch_vector,
        "competitions": projected_competitions,
        "authorization_unavailable": policy.unavailable,
    }


def evaluate_classification_validity(
    db: Session,
    *,
    candidate: DuplicateCandidate,
    event: DuplicateDecisionEvent | None,
    comp_a: Competition,
    comp_b: Competition,
    policy: PolicyContext,
    redirect_overrides: dict[int, int | None] | None = None,
) -> tuple[bool, list[str]]:
    """Determine if a classification event is currently usable to authorize consolidation."""
    if event is None:
        return False, ["no_classification"]
    if event.event_schema_version != 1 or event.assessment_snapshot is None:
        return False, ["legacy_unverified"]
    reasons: list[str] = []
    if candidate.current_classification_event_id != event.id:
        reasons.append("classification_superseded")
    snap = event.assessment_snapshot
    snap_revs = snap.get("assessment_revisions") or {}
    if (
        snap_revs.get("a") != comp_a.assessment_revision
        or snap_revs.get("b") != comp_b.assessment_revision
    ):
        reasons.append("material_state_changed")
    snap_redirects = snap.get("redirects")
    current_redirects = [
        redirect_overrides[comp_a.id]
        if redirect_overrides is not None and comp_a.id in redirect_overrides
        else comp_a.duplicate_of_id,
        redirect_overrides[comp_b.id]
        if redirect_overrides is not None and comp_b.id in redirect_overrides
        else comp_b.duplicate_of_id,
    ]
    if snap_redirects != current_redirects:
        reasons.append("redirect_topology_changed")
    recorded_valid_until = None
    if snap.get("valid_until"):
        recorded_valid_until = datetime.fromisoformat(snap["valid_until"].replace("Z", "+00:00"))
    epoch_ok, epoch_reasons = validate_epoch_vector(
        db,
        snap.get("epoch_vector") or [],
        recorded_valid_until=recorded_valid_until,
        eval_time=policy.eval_time,
    )
    if not epoch_ok:
        reasons.extend(epoch_reasons)
    if policy.unavailable:
        reasons.append(policy.unavailable_reason or "authorization_registry_unavailable")
    return (not reasons, sorted(set(reasons)))


def derive_lifecycle_status(
    *,
    candidate: DuplicateCandidate,
    current_classification: DuplicateDecisionEvent | None,
    classification_valid: bool,
    latest_event: DuplicateDecisionEvent | None,
) -> str:
    if candidate.active_consolidation_event_id is not None:
        return "active_consolidation"
    if latest_event is not None and latest_event.action == "reversed":
        return "reversed_re_review_required"
    if current_classification is not None:
        if not classification_valid:
            return "stale_classification"
        return current_classification.action
    if candidate.review_state in {"confirmed_same", "confirmed_distinct"}:
        return "legacy_unverified"
    if candidate.review_state == "reversed":
        return "reversed_re_review_required"
    return candidate.review_state


def redact_matching_signals(
    candidate: DuplicateCandidate,
    *,
    all_evidence_authorized: bool,
) -> dict[str, Any]:
    """Never expose raw stored matching_signals unless authorized; return allowlisted summary."""
    raw = candidate.matching_signals
    if not isinstance(raw, dict):
        return {"redacted": True, "reason": "legacy_context_unavailable"}
    if not all_evidence_authorized:
        return {
            "redacted": True,
            "reason": "current_authorization_denied",
            "algorithm_version": candidate.algorithm_version,
            "pair": [candidate.competition_a_id, candidate.competition_b_id],
        }
    if raw.get("schema_version") != 1:
        return {
            "redacted": True,
            "reason": "legacy_context_unavailable",
            "algorithm_version": candidate.algorithm_version,
            "pair": [candidate.competition_a_id, candidate.competition_b_id],
        }
    allowed_top = {
        "schema_version",
        "algorithm_version",
        "pair",
        "priority",
        "assessment_complete",
        "incomplete_reasons",
        "signals",
    }
    if set(raw) != allowed_top:
        return {"redacted": True, "reason": "legacy_context_unavailable"}
    return {key: raw[key] for key in sorted(allowed_top)}


def _collect_impact_topology(
    db: Session,
    *,
    a_id: int,
    b_id: int,
    redirect_overrides: dict[int, int | None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Collect deterministic redirect component and overlapping pairs touching (a_id, b_id)."""
    component_ids = {a_id, b_id}
    direct_incoming = db.scalars(
        select(Competition.id)
        .where(Competition.duplicate_of_id.in_((a_id, b_id)))
        .order_by(Competition.id)
    ).all()
    component_ids.update(direct_incoming)
    endpoints = db.scalars(
        select(Competition).where(Competition.id.in_(component_ids)).order_by(Competition.id)
    ).all()

    def _effective_redirect(row: Competition) -> int | None:
        if redirect_overrides is not None and row.id in redirect_overrides:
            return redirect_overrides[row.id]
        return row.duplicate_of_id

    for row in endpoints:
        target = _effective_redirect(row)
        if target is not None:
            component_ids.add(target)
    component_rows = db.scalars(
        select(Competition).where(Competition.id.in_(component_ids)).order_by(Competition.id)
    ).all()
    component = [
        {
            "id": row.id,
            "duplicate_of_id": _effective_redirect(row),
            "revision": row.revision,
            "assessment_revision": row.assessment_revision,
        }
        for row in component_rows
    ]

    overlap_rows = db.scalars(
        select(DuplicateCandidate)
        .where(
            or_(
                DuplicateCandidate.competition_a_id.in_(component_ids),
                DuplicateCandidate.competition_b_id.in_(component_ids),
            ),
            ~(
                (DuplicateCandidate.competition_a_id == a_id)
                & (DuplicateCandidate.competition_b_id == b_id)
            ),
        )
        .order_by(DuplicateCandidate.competition_a_id, DuplicateCandidate.competition_b_id)
        .limit(MAX_OVERLAPPING_PAIRS + 1)
    ).all()
    truncated = len(overlap_rows) > MAX_OVERLAPPING_PAIRS
    overlaps = [
        {
            "pair": [row.competition_a_id, row.competition_b_id],
            "review_state": row.review_state,
            "review_revision": row.review_revision,
            "current_classification_event_id": (
                str(row.current_classification_event_id)
                if row.current_classification_event_id is not None
                else None
            ),
            "active_consolidation_event_id": (
                str(row.active_consolidation_event_id)
                if row.active_consolidation_event_id is not None
                else None
            ),
        }
        for row in overlap_rows[:MAX_OVERLAPPING_PAIRS]
    ]
    return component, overlaps, truncated


def compute_consolidation_impact(
    db: Session,
    *,
    candidate: DuplicateCandidate,
    classification_event_id,
    source_id: int,
    survivor_id: int,
    assessment_digest: str,
    comp_a: Competition,
    comp_b: Competition,
    redirect_overrides: dict[int, int | None] | None = None,
) -> dict[str, Any]:
    """Build canonical consolidation impact payload and ``dup-impact-v1:`` token."""
    component, overlaps, truncated = _collect_impact_topology(
        db,
        a_id=candidate.competition_a_id,
        b_id=candidate.competition_b_id,
        redirect_overrides=redirect_overrides,
    )
    comp_map = {comp_a.id: comp_a, comp_b.id: comp_b}
    source_pub = comp_map[source_id].publication_state
    survivor_pub = comp_map[survivor_id].publication_state
    pub_safe = not (source_pub == "published" and survivor_pub != "published")
    payload = {
        "schema_version": IMPACT_SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "action": "consolidated",
        "pair": [candidate.competition_a_id, candidate.competition_b_id],
        "source_id": source_id,
        "survivor_id": survivor_id,
        "classification_event_id": str(classification_event_id),
        "pair_review_revision": candidate.review_revision,
        "assessment_digest": assessment_digest,
        "revisions": [comp_a.revision, comp_b.revision],
        "component": component,
        "overlapping_pairs": overlaps,
        "publication_safe": pub_safe,
        "complete": not truncated,
    }
    token = "dup-impact-v1:" + sha256(canonical_json(payload, limit=ASSESSMENT_LIMIT)).hexdigest()
    return {"token": token, "snapshot": payload}


def compute_reversal_impact(
    db: Session,
    *,
    candidate: DuplicateCandidate,
    consolidation_event: DuplicateDecisionEvent,
    source_id: int,
    survivor_id: int,
    comp_a: Competition,
    comp_b: Competition,
    redirect_overrides: dict[int, int | None] | None = None,
) -> dict[str, Any]:
    """Build canonical reversal impact payload and ``dup-reversal-impact-v1:`` token."""
    component, overlaps, truncated = _collect_impact_topology(
        db,
        a_id=candidate.competition_a_id,
        b_id=candidate.competition_b_id,
        redirect_overrides=redirect_overrides,
    )
    payload = {
        "schema_version": IMPACT_SCHEMA_VERSION,
        "algorithm_version": ALGORITHM_VERSION,
        "action": "reversed",
        "pair": [candidate.competition_a_id, candidate.competition_b_id],
        "source_id": source_id,
        "survivor_id": survivor_id,
        "consolidation_event_id": str(consolidation_event.id),
        "pair_review_revision": candidate.review_revision,
        "revisions": [comp_a.revision, comp_b.revision],
        "component": component,
        "overlapping_pairs": overlaps,
        "complete": not truncated,
    }
    token = (
        "dup-reversal-impact-v1:"
        + sha256(canonical_json(payload, limit=ASSESSMENT_LIMIT)).hexdigest()
    )
    return {"token": token, "snapshot": payload}
