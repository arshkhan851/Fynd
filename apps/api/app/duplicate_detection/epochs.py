"""Coordinated durable authorization epochs and exact UTC expiry boundaries."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.competition_coordination import require_coordination
from app.duplicate_detection.core import ASSESSMENT_LIMIT, canonical_json
from app.models import DuplicateAssessmentChange, DuplicateAuthorizationEpoch

REGISTRY_SENTINEL = "__registry__"
SOURCE_SENTINEL = "__source__"
GLOBAL_REGISTRY_KEY = ("registry", "global", REGISTRY_SENTINEL)
VALID_AUTHORITY_KINDS = frozenset({"registry", "approved_submission", "canonical_change"})


def source_sentinel_key(authority_kind: str, authority_id: str) -> tuple[str, str, str]:
    if authority_kind not in {"registry", "approved_submission"} or not authority_id.strip():
        raise ValueError("invalid source sentinel key")
    return (authority_kind, authority_id, SOURCE_SENTINEL)


def field_epoch_key(
    authority_kind: str, authority_id: str, field_name: str
) -> tuple[str, str, str]:
    if authority_kind not in VALID_AUTHORITY_KINDS or not authority_id.strip():
        raise ValueError("invalid authority identity")
    if not field_name.strip() or field_name in {REGISTRY_SENTINEL, SOURCE_SENTINEL}:
        raise ValueError("invalid field epoch name")
    return (authority_kind, authority_id, field_name)


def policy_digest(policy_basis: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of a non-secret policy basis object."""
    return sha256(canonical_json(policy_basis, limit=ASSESSMENT_LIMIT)).hexdigest()


def _midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time(0, 0, 0), tzinfo=UTC)


def compute_registry_valid_until(
    *,
    next_audit_due: date | None,
    grant_status: str | None,
    grant_expires_on: date | None,
    contact_url_checked_on: date | None,
) -> datetime | None:
    """Compute exact earliest UTC invalidation instant per M1 rules.

    - audit.next_audit_due: exclusive (due <= today) -> next_audit_due @ 00:00:00Z
    - grant.expires_on: inclusive when granted -> expires_on + 1d @ 00:00:00Z
    - registry.contact_url_checked_on: 90-day inclusive -> checked + 91d @ 00:00:00Z
    """
    candidates: list[datetime] = []
    if next_audit_due is not None:
        candidates.append(_midnight_utc(next_audit_due))
    if grant_status == "granted" and grant_expires_on is not None:
        candidates.append(_midnight_utc(grant_expires_on + timedelta(days=1)))
    if contact_url_checked_on is not None:
        candidates.append(_midnight_utc(contact_url_checked_on + timedelta(days=91)))
    return min(candidates) if candidates else None


def activate_epoch(
    session: Session,
    *,
    authority_kind: str,
    authority_id: str,
    field_name: str,
    policy_basis: dict[str, Any],
    valid_until: datetime | None,
    reason_code: str,
    actor_user_id=None,
) -> DuplicateAuthorizationEpoch:
    """Create or advance one authorization epoch inside a coordinated transaction.

    Every activation increments ``revision`` monotonically, including revoke-and-restore
    transitions that reproduce an earlier identical policy_basis.
    """
    require_coordination(session)
    if authority_kind not in VALID_AUTHORITY_KINDS:
        raise ValueError("unsupported authority_kind")
    if field_name == REGISTRY_SENTINEL and (authority_kind, authority_id) != ("registry", "global"):
        raise ValueError("__registry__ sentinel requires ('registry', 'global', '__registry__')")
    if field_name == SOURCE_SENTINEL and authority_kind == "canonical_change":
        raise ValueError("canonical_change does not support __source__ sentinel")
    if valid_until is not None and valid_until.utcoffset() is None:
        raise ValueError("valid_until must be timezone-aware UTC")
    if not isinstance(policy_basis, dict):
        raise ValueError("policy_basis must be a dict")
    digest = policy_digest(policy_basis)
    boundary = valid_until.astimezone(UTC) if valid_until is not None else None
    now = datetime.now(UTC)

    epoch = session.scalar(
        select(DuplicateAuthorizationEpoch)
        .where(
            DuplicateAuthorizationEpoch.authority_kind == authority_kind,
            DuplicateAuthorizationEpoch.authority_id == authority_id,
            DuplicateAuthorizationEpoch.field_name == field_name,
        )
        .with_for_update()
    )
    if epoch is None:
        new_version = 1
        before_basis = None
        epoch = DuplicateAuthorizationEpoch(
            authority_kind=authority_kind,
            authority_id=authority_id,
            field_name=field_name,
            revision=new_version,
            policy_basis=policy_basis,
            policy_digest=digest,
            valid_until=boundary,
            updated_at=now,
        )
        session.add(epoch)
    else:
        if epoch.revision >= 2**63 - 1:
            raise ValueError("authorization epoch revision overflow")
        new_version = epoch.revision + 1
        before_basis = dict(epoch.policy_basis)
        epoch.revision = new_version
        epoch.policy_basis = policy_basis
        epoch.policy_digest = digest
        epoch.valid_until = boundary
        epoch.updated_at = now
    session.flush()
    session.add(
        DuplicateAssessmentChange(
            authority_kind=authority_kind,
            authority_id=authority_id,
            field_name=field_name,
            new_version=new_version,
            reason_code=reason_code,
            before_value=before_basis,
            after_value=policy_basis,
            provenance={"policy_digest": digest},
            actor_user_id=actor_user_id,
        )
    )
    session.flush()
    return epoch


def read_epoch_vector(
    session: Session, keys: list[tuple[str, str, str]]
) -> list[dict[str, Any]]:
    """Read current durable epoch versions for the supplied unique key list."""
    unique = sorted(set(keys))
    vector: list[dict[str, Any]] = []
    for kind, auth_id, field_name in unique:
        row = session.get(DuplicateAuthorizationEpoch, (kind, auth_id, field_name))
        vector.append(
            {
                "authority_kind": kind,
                "authority_id": auth_id,
                "field_name": field_name,
                "revision": row.revision if row is not None else 0,
                "policy_digest": row.policy_digest if row is not None else None,
                "valid_until": (
                    row.valid_until.astimezone(UTC).isoformat().replace("+00:00", "Z")
                    if row is not None and row.valid_until is not None
                    else None
                ),
            }
        )
    return vector


def validate_epoch_vector(
    session: Session,
    recorded_vector: list[dict[str, Any]],
    *,
    recorded_valid_until: datetime | None,
    eval_time: datetime,
) -> tuple[bool, list[str]]:
    """Verify durable monotonicity and UTC expiry; never restores invalidated events."""
    reasons: list[str] = []
    if eval_time.utcoffset() is None:
        raise ValueError("eval_time must be timezone-aware UTC")
    now_utc = eval_time.astimezone(UTC)
    if recorded_valid_until is not None and now_utc >= recorded_valid_until.astimezone(UTC):
        reasons.append("authorization_expired")
    for entry in recorded_vector:
        key = (entry["authority_kind"], entry["authority_id"], entry["field_name"])
        row = session.get(DuplicateAuthorizationEpoch, key)
        current_rev = row.revision if row is not None else 0
        current_digest = row.policy_digest if row is not None else None
        if current_rev != entry.get("revision") or current_digest != entry.get("policy_digest"):
            if "authorization_changed" not in reasons:
                reasons.append("authorization_changed")
        if (
            row is not None
            and row.valid_until is not None
            and now_utc >= row.valid_until.astimezone(UTC)
            and "authorization_expired" not in reasons
        ):
            reasons.append("authorization_expired")
    return (not reasons, reasons)
