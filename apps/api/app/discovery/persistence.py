import logging
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.competition_coordination import (
    CoordinationError,
    enroll_session,
    require_coordination,
)
from app.competition_mutations import MATERIAL_EVIDENCE_FIELDS, bump_assessment_revision
from app.discovery.candidates import (
    DateObservationField,
    DateOnlyObservation,
    DateTimeObservation,
    DiscoveryCandidate,
    FormatObservation,
    TextObservation,
    UrlObservation,
)
from app.discovery.registry import RegistryError, authorize_source_operation
from app.discovery.urls import UnsafeSourceUrl, normalize_source_url
from app.duplicate_detection.errors import fatal_failure_category, is_recoverable_candidate_error
from app.models import Competition, CompetitionSource, FieldEvidence, SourcePublisher

logger = logging.getLogger(__name__)


def _source_url_lock_key(normalized_url: str) -> int:
    """Map a normalized URL to a deterministic signed PostgreSQL bigint key.

    The first 64 bits of SHA-256 are used. A collision only makes unrelated URLs
    share a lock; the exact normalized URL query below remains the deduplication
    authority, so collisions cannot cause records to be treated as duplicates.
    """
    digest = sha256(normalized_url.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


def _acquire_source_url_lock(session: Session, normalized_url: str) -> None:
    lock_key = _source_url_lock_key(normalized_url)
    # Use the Session's transaction connection. Transaction-scoped advisory locks
    # survive candidate savepoint rollback and release only at outer commit/rollback.
    session.connection().execute(select(func.pg_advisory_xact_lock(lock_key)))


def _validate_existing_source_identity(
    source: CompetitionSource, trusted_registry_source_id: str
) -> None:
    """Reject a deduplicated URL already bound to a different trusted source."""
    if (
        source.registry_source_id is not None
        and source.registry_source_id != trusted_registry_source_id
    ):
        raise RegistryError(
            "existing source URL is associated with a different registry source identity"
        )


@dataclass(frozen=True, slots=True)
class DiscoverySummary:
    """Persistence totals; skipped counts field observations outside registry scope."""

    discovered: int = 0
    skipped: int = 0
    existing: int = 0
    failed: int = 0
    skipped_fields: tuple[str, ...] = ()


_STRUCTURED_OBSERVATION_FIELDS = (
    "description",
    "official_url",
    "registration_url",
    "registration_deadline",
    "event_starts",
    "event_ends",
    "event_timezone",
    "format",
    "eligibility_summary",
)


def _candidate_evidence_specs(
    candidate: DiscoveryCandidate, permitted_fields: set[str]
) -> tuple[list[tuple[str, dict, str | None]], tuple[str, ...]]:
    """Serialize candidate values to review evidence without changing canonical data."""
    title = candidate.title.strip()
    title_value = {"title": title}
    if candidate.external_id:
        title_value["source_external_id"] = candidate.external_id
    specs: list[tuple[str, dict, str | None]] = [
        ("title", title_value, candidate.title_excerpt or title)
    ]
    skipped_fields: list[str] = []

    for field_name in _STRUCTURED_OBSERVATION_FIELDS:
        observation = getattr(candidate, field_name)
        if observation is None:
            continue
        if field_name not in permitted_fields:
            skipped_fields.append(field_name)
            continue

        if isinstance(observation, (TextObservation, UrlObservation, FormatObservation)):
            value = observation.value
        elif isinstance(observation, DateObservationField):
            if isinstance(observation.value, DateOnlyObservation):
                value = {"on": observation.value.on.isoformat()}
            elif isinstance(observation.value, DateTimeObservation):
                value = {"at": observation.value.at.isoformat()}
            else:  # Defensive against invalid runtime objects despite dataclass validation.
                raise TypeError(f"unsupported date observation for {field_name}")
        else:  # Defensive against invalid runtime objects despite dataclass validation.
            raise TypeError(f"unsupported observation for {field_name}")
        specs.append((field_name, {field_name: value}, observation.excerpt))

    return specs, tuple(skipped_fields)


def _refresh_existing_source(
    session: Session,
    source: CompetitionSource,
    evidence_specs: list[tuple[str, dict, str | None]],
) -> None:
    """Append new observations without changing canonical or reviewed data."""
    new_material_fields: list[str] = []
    for field_name, observed_value, evidence_excerpt in evidence_specs:
        exists = session.scalar(
            select(FieldEvidence.id)
            .where(
                FieldEvidence.source_id == source.id,
                FieldEvidence.field_name == field_name,
                FieldEvidence.field_key == "",
                FieldEvidence.observed_value == observed_value,
            )
            .limit(1)
        )
        if exists is None:
            session.add(
                FieldEvidence(
                    competition_id=source.competition_id,
                    source_id=source.id,
                    field_name=field_name,
                    field_key="",
                    observed_value=observed_value,
                    evidence_excerpt=evidence_excerpt,
                    review_state="candidate",
                )
            )
            if field_name in MATERIAL_EVIDENCE_FIELDS:
                new_material_fields.append(field_name)
    # This records discovery observation only. It is not a reachability check.
    source.last_observed_at = func.now()
    session.flush()
    if new_material_fields:
        competition = session.scalar(
            select(Competition)
            .where(Competition.id == source.competition_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if competition is not None:
            bump_assessment_revision(
                session,
                competition,
                reason_code="material_evidence_added",
                after_value={"fields": sorted(set(new_material_fields))},
                provenance={
                    "source_id": source.id,
                    "registry_source_id": source.registry_source_id,
                },
            )


def persist_candidates(
    session: Session,
    candidates: Iterable[DiscoveryCandidate],
    allowed_hosts: set[str],
    *,
    registry_source_id: str | None = None,
) -> DiscoverySummary:
    if not isinstance(registry_source_id, str) or not registry_source_id.strip():
        raise RegistryError("trusted registry source identity is required")
    if registry_source_id != registry_source_id.strip():
        raise RegistryError("trusted registry source identity is invalid")

    eval_date = datetime.now(UTC).date()
    # Persistence is an independent authorization boundary: a successful fetch check
    # does not grant either storage or internal-review permission.
    store_source = authorize_source_operation(
        registry_source_id, "store", today=eval_date, trigger=None
    )
    review_source = authorize_source_operation(
        registry_source_id, "internal_review", today=eval_date, trigger=None
    )
    if store_source.id != registry_source_id or review_source.id != registry_source_id:
        raise RegistryError("source authorization resolved an unexpected registry identity")
    if store_source != review_source:
        raise RegistryError("source registry changed during persistence authorization")

    if not isinstance(allowed_hosts, set) or any(
        not isinstance(host, str) or not host.strip() for host in allowed_hosts
    ):
        raise ValueError("allowed_hosts must be a set of non-empty host strings")

    candidate_list = list(candidates)
    trusted_hosts = set(store_source.access.get("allowed_hosts", ()))
    if not trusted_hosts:
        raise RegistryError("authorized source has no registered URL hosts")
    for candidate in candidate_list:
        if not isinstance(candidate, DiscoveryCandidate):
            raise TypeError("persistence accepts DiscoveryCandidate instances only")
        if (
            candidate.publisher_name.strip().casefold()
            != store_source.publisher_name.strip().casefold()
            or candidate.source_kind != store_source.source_kind
        ):
            raise RegistryError(
                "candidate publisher or source kind does not match the trusted registry source"
            )
        try:
            # Registry hosts are authoritative. The caller's existing allowlist remains
            # an additional URL restriction in the per-candidate persistence path below.
            normalize_source_url(candidate.source_url, trusted_hosts)
        except UnsafeSourceUrl as exc:
            raise RegistryError(
                f"candidate source URL violates trusted registry host restrictions: {exc}"
            ) from exc

    if not candidate_list:
        return DiscoverySummary()

    permitted_fields = set(store_source.use.get("fields", ()))
    if "title" not in permitted_fields:
        raise RegistryError(
            "trusted registry source field scope does not permit required title evidence"
        )

    prepared_candidates = []
    for candidate in candidate_list:
        evidence_specs, skipped_fields = _candidate_evidence_specs(candidate, permitted_fields)
        prepared_candidates.append((candidate, evidence_specs, skipped_fields))

    if session.get_bind().dialect.name != "postgresql":
        raise RuntimeError(
            "Discovery persistence requires PostgreSQL transaction-scoped advisory locks"
        )

    discovered = existing = failed = skipped = 0
    skipped_fields: set[str] = set()
    owns_transaction = not session.in_transaction()
    if owns_transaction:
        coord_handle = enroll_session(session)
    else:
        coord_handle = require_coordination(session)
    transaction = session.get_transaction() if owns_transaction else nullcontext()
    with transaction:
        # Revalidate store/internal_review under the gate using explicit UTC date to
        # eliminate the pre-gate TOCTOU authorization window.
        post_eval_date = datetime.now(UTC).date()
        post_store = authorize_source_operation(
            registry_source_id, "store", today=post_eval_date, trigger=None
        )
        post_review = authorize_source_operation(
            registry_source_id, "internal_review", today=post_eval_date, trigger=None
        )
        if post_store != store_source or post_review != review_source:
            raise RegistryError("source registry changed after coordination acquisition")
        for candidate_index, (candidate, evidence_specs, candidate_skipped_fields) in enumerate(
            prepared_candidates, start=1
        ):
            try:
                normalized = normalize_source_url(candidate.source_url, allowed_hosts)
                # Acquire before the global lookup and outside the candidate savepoint,
                # so rollback of one candidate cannot release the lock before the
                # caller's transaction finishes.
                _acquire_source_url_lock(session, normalized)
                with session.begin_nested():
                    existing_sources = session.scalars(
                        select(CompetitionSource)
                        .where(CompetitionSource.normalized_url == normalized)
                        .order_by(CompetitionSource.id)
                        .with_for_update()
                    ).all()
                    if existing_sources:
                        for existing_source in existing_sources:
                            _validate_existing_source_identity(existing_source, registry_source_id)
                        if len(existing_sources) == 1:
                            _refresh_existing_source(session, existing_sources[0], evidence_specs)
                            skipped += len(candidate_skipped_fields)
                            skipped_fields.update(candidate_skipped_fields)
                        existing += 1
                        continue

                    publisher = session.scalar(
                        select(SourcePublisher)
                        .where(
                            func.lower(SourcePublisher.name)
                            == candidate.publisher_name.strip().lower()
                        )
                        .limit(1)
                    )
                    if publisher is None:
                        publisher = SourcePublisher(name=candidate.publisher_name.strip())
                        session.add(publisher)
                        session.flush()

                    # Discovery and manual-import records remain private even
                    # after evidence review. This persistence path does not
                    # make publication decisions.
                    competition = Competition(is_published=False)
                    session.add(competition)
                    session.flush()
                    source = CompetitionSource(
                        competition_id=competition.id,
                        publisher_id=publisher.id,
                        source_kind=candidate.source_kind,
                        source_url=candidate.source_url,
                        normalized_url=normalized,
                        registry_source_id=registry_source_id,
                        last_observed_at=func.now(),
                    )
                    session.add(source)
                    session.flush()
                    session.add_all(
                        [
                            FieldEvidence(
                                competition_id=competition.id,
                                source_id=source.id,
                                field_name=field_name,
                                field_key="",
                                observed_value=observed_value,
                                evidence_excerpt=evidence_excerpt,
                                review_state="candidate",
                            )
                            for field_name, observed_value, evidence_excerpt in evidence_specs
                        ]
                    )
                    session.flush()
                    discovered += 1
                    skipped += len(candidate_skipped_fields)
                    skipped_fields.update(candidate_skipped_fields)
            except CoordinationError:
                raise
            except SQLAlchemyError as exc:
                if not is_recoverable_candidate_error(exc):
                    category = fatal_failure_category(exc)
                    coord_handle.poison(category)
                    raise CoordinationError(category, coord_handle) from exc
                failed += 1
                logger.warning(
                    "Discovery candidate %d failed persistence (%s)",
                    candidate_index,
                    type(exc).__name__,
                )
            except (UnsafeSourceUrl, RegistryError, ValueError, TypeError) as exc:
                failed += 1
                logger.warning(
                    "Discovery candidate %d failed persistence (%s)",
                    candidate_index,
                    type(exc).__name__,
                )
    return DiscoverySummary(
        discovered=discovered,
        skipped=skipped,
        existing=existing,
        failed=failed,
        skipped_fields=tuple(sorted(skipped_fields)),
    )
