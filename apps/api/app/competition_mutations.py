"""Competition-first canonical writes; authorization remains with the calling service.

The caller owns the outer transaction. This context owns a savepoint and increments
once after a successful operation. It never commits or grants publication permission.
It guards application helpers, not arbitrary SQL or a malicious in-process caller.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session, object_session

from app.competition_coordination import require_coordination
from app.models import (
    Competition,
    CompetitionCategory,
    CompetitionOrganizer,
    CompetitionPrize,
    CompetitionSource,
    CompetitionTopic,
    DuplicateAssessmentChange,
    FieldEvidence,
)


class CanonicalMutationError(ValueError):
    """A canonical write lacks a valid context or uses a stale revision."""


MATERIAL_COMPETITION_FIELDS = frozenset(
    {
        "title",
        "description",
        "eligibility_summary",
        "format",
        "official_url",
        "registration_url",
        "registration_opens_on",
        "registration_opens_at",
        "registration_deadline_on",
        "registration_deadline_at",
        "event_starts_on",
        "event_starts_at",
        "event_ends_on",
        "event_ends_at",
        "event_timezone",
        "duplicate_of_id",
    }
)
MATERIAL_EVIDENCE_FIELDS = frozenset(
    {
        "title",
        "description",
        "eligibility_summary",
        "format",
        "official_url",
        "registration_url",
        "registration_opens",
        "registration_deadline",
        "event_starts",
        "event_ends",
        "event_timezone",
    }
)
_ASSESSMENT_CHANGE_MAX_BYTES = 1024 * 1024

_active: ContextVar[tuple[Session, Competition, object] | None] = ContextVar(
    "canonical_write", default=None
)
_pair_active: ContextVar[tuple | None] = ContextVar("canonical_pair_write", default=None)

_approved = ContextVar("canonical_approved_changes", default=None)
_initial_insert = ContextVar("canonical_initial_insert", default=None)
_assessment_write: ContextVar[tuple[Session, int, int] | None] = ContextVar(
    "assessment_revision_write", default=None
)
_material_changed: ContextVar[bool] = ContextVar("canonical_material_changed", default=False)

_BLOCKED = "fynd_canonical_flush_protection"
_CANONICAL_LINKS = (CompetitionCategory, CompetitionOrganizer, CompetitionPrize, CompetitionTopic)


def _is_authorized_assessment_bump(session: Session, competition: Competition) -> bool:
    token = _assessment_write.get()
    if token is None or token[0] is not session:
        return False
    _, competition_id, expected_new = token
    if competition.id != competition_id or competition.assessment_revision != expected_new:
        return False
    state = inspect(competition)
    changed = [key for key, attr in state.attrs.items() if attr.history.has_changes()]
    return changed == ["assessment_revision"]


def bump_assessment_revision(
    session: Session,
    competition: Competition,
    *,
    reason_code: str,
    before_value: dict | None = None,
    after_value: dict | None = None,
    provenance: dict | None = None,
    actor_user_id=None,
) -> int:
    """Increment Competition.assessment_revision and append DuplicateAssessmentChange.

    Caller must hold the coordination gate and row lock on ``competition`` inside
    an active transaction/savepoint. Fails closed on overflow or oversize payload.
    """
    import json

    require_coordination(session)
    if not session.in_transaction():
        raise CanonicalMutationError("assessment revision update requires an active transaction")
    if not isinstance(reason_code, str) or not 1 <= len(reason_code.strip()) <= 64:
        raise CanonicalMutationError("invalid assessment change reason code")
    before = before_value if before_value is not None else None
    after = after_value if after_value is not None else None
    prov = {} if provenance is None else provenance
    if (
        (before is not None and not isinstance(before, dict))
        or (after is not None and not isinstance(after, dict))
        or not isinstance(prov, dict)
    ):
        raise CanonicalMutationError("assessment change payloads must be JSON objects")
    total_bytes = sum(
        len(json.dumps(item, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        for item in (before, after, prov)
        if item is not None
    )
    if total_bytes > _ASSESSMENT_CHANGE_MAX_BYTES:
        raise CanonicalMutationError("assessment change payload exceeds size limit")
    current = competition.assessment_revision
    if type(current) is not int or not 0 <= current < 2**63 - 1:
        raise CanonicalMutationError("assessment revision overflow or invalid state")
    new_version = current + 1
    token = _assessment_write.set((session, competition.id, new_version))
    try:
        competition.assessment_revision = new_version
        session.add(
            DuplicateAssessmentChange(
                competition_id=competition.id,
                new_version=new_version,
                reason_code=reason_code.strip(),
                before_value=before,
                after_value=after,
                provenance=prov,
                actor_user_id=actor_user_id,
            )
        )
        session.flush()
    finally:
        _assessment_write.reset(token)
    return new_version


def _pending_canonical(session: Session) -> set:
    """Inspect ORM history only: no SQL, lazy loads, or flushes."""
    result = set()
    for value in set(session.new) | set(session.dirty) | set(session.deleted):
        state = inspect(value)
        if isinstance(value, Competition):
            if _is_authorized_assessment_bump(session, value):
                canonical = False
            else:
                attributes = [column.key for column in state.mapper.column_attrs] + [
                    "category_links",
                    "organizer_links",
                    "topic_links",
                    "prizes",
                ]
                canonical = (
                    value in session.new
                    or value in session.deleted
                    or any(state.attrs[key].history.has_changes() for key in attributes)
                )
        elif isinstance(value, _CANONICAL_LINKS):
            canonical = True
        elif isinstance(value, CompetitionSource):
            # New discovery provenance and last_observed_at-only refreshes are non-canonical.
            changed_cols = [
                c.key for c in state.mapper.column_attrs if state.attrs[c.key].history.has_changes()
            ]
            canonical = value not in session.new and (
                value in session.deleted
                or any(col != "last_observed_at" for col in changed_cols)
            )
        elif isinstance(value, FieldEvidence):
            history = state.attrs.review_state.history
            canonical = "selected" in (
                *history.added,
                *history.deleted,
                state.dict.get("review_state"),
            ) or (
                state.persistent
                and (
                    "review_state" not in state.dict
                    or (bool(history.added) and not history.deleted)
                )
            )
        else:
            canonical = False
        if canonical:
            result.add(value)
    return result


def _end_rejected_transaction(session, previous_transaction):
    # Only an explicit outer rollback resets protection; savepoint rollback does not.
    if previous_transaction.parent is None:
        session.info.pop(_BLOCKED, None)


def _refuse_unresolved_flush(session, _flush_context, _instances):
    active = _active.get()
    initial = _initial_insert.get()
    pair_active = _pair_active.get()
    if (
        not session.info.get(_BLOCKED)
        and (active is None or active[0] is not session)
        and (pair_active is None or pair_active[0] is not session)
        and (initial is None or initial[0] is not session)
    ):
        return
    pending = _pending_canonical(session)
    if initial is not None and initial[0] is session:
        _, value, fields, savepoint = initial
        state = inspect(value)
        if (
            session.get_nested_transaction() is savepoint
            and value in session.new
            and value not in session.deleted
            and object_session(value) is session
            and all(
                state.dict.get(key) == expected and type(state.dict.get(key)) is type(expected)
                for key, expected in fields.items()
            )
            and all(
                not attr.history.has_changes()
                or (key in fields and state.dict.get(key) == fields[key])
                for key, attr in state.attrs.items()
            )
        ):
            pending.discard(value)
    active = _active.get()
    if active is not None and active[0] is session:
        require_canonical_write(active[1], session)
        pending = {
            v
            for v in pending
            if (_approved.get() or {}).get(v, (None, {}))[0] != _fingerprint(session, v)
        }
    pair_active = _pair_active.get()
    if pair_active is not None and pair_active[0] is session:
        _, competitions, savepoint, _expected, updates, _original_redirects = pair_active
        if session.get_nested_transaction() is not savepoint:
            raise CanonicalMutationError("duplicate mutation savepoint is no longer active")
        approved = _approved.get() or {}
        pending = {
            value
            for value in pending
            if value not in competitions.values()
            or approved.get(value, (None, {}))[0] != _fingerprint(session, value)
        }
    if pending:
        raise CanonicalMutationError(
            "unscoped canonical changes remain pending; explicitly revert or roll back them"
        )


def _fingerprint(session, value):
    state = inspect(value)
    return (
        value in session.new,
        value in session.deleted,
        tuple(
            (key, repr(attr.history.added), repr(attr.history.deleted))
            for key, attr in state.attrs.items()
            if attr.history.has_changes()
        ),
    )


def write_canonical_fields(value, fields, *, session=None, insert=False, delete=False):
    """Apply declared values to one exact object, after validating all earlier pending work.

    No scope is opened. Flush permission is the resulting history of this target
    only. Internal flushes may clear histories; subsequent writes validate afresh.
    """
    active = _active.get()
    if active is None:
        raise CanonicalMutationError("canonical mutation requires the shared write context")
    db, competition, _ = active
    if session is not None and session is not db:
        raise CanonicalMutationError("wrong mutation session")
    require_canonical_write(competition, db)
    require_coordination(db)
    _refuse_unresolved_flush(db, None, None)
    state = inspect(value)
    if value is not competition and state.dict.get("competition_id") != competition.id:
        raise CanonicalMutationError("unexpected target competition")
    if not isinstance(value, (Competition, FieldEvidence, *_CANONICAL_LINKS)):
        raise CanonicalMutationError("unsupported canonical target")
    # Only a prior explicit declaration may contribute permission. Never infer
    # permission from pending histories, including candidate-only evidence edits.
    previous = _approved.get().get(value)
    prior = previous[1] if previous and previous[0] == _fingerprint(db, value) else {}
    expected = {**prior, **fields}
    if delete:
        if fields or insert or value in db.new:
            raise CanonicalMutationError("invalid declared deletion")
        db.delete(value)
    else:
        for name, intended in fields.items():
            setattr(value, name, intended)
        if insert:
            db.add(value)
    if any(
        attr.history.has_changes() and (key not in expected or state.dict.get(key) != expected[key])
        for key, attr in state.attrs.items()
    ):
        raise CanonicalMutationError("unexpected canonical field change")
    if isinstance(value, Competition) and any(k in MATERIAL_COMPETITION_FIELDS for k in fields):
        _material_changed.set(True)
    elif isinstance(value, CompetitionOrganizer):
        _material_changed.set(True)
    elif isinstance(value, FieldEvidence) and state.dict.get("field_name") in (
        MATERIAL_EVIDENCE_FIELDS
    ):
        _material_changed.set(True)
    _approved.get()[value] = (_fingerprint(db, value), expected.copy())
    _refuse_unresolved_flush(db, None, None)


def insert_unpublished_competition(session: Session) -> Competition:
    """Insert only the declared blank revision-zero row in the caller's savepoint.

    This permission lasts for this insertion flush only. Approval subsequently
    enters canonical_write and increments revision once, from zero to one.
    No pending history is adopted, and prior rejection protection is preserved.
    """
    if (
        _active.get() is not None
        or _pair_active.get() is not None
        or _initial_insert.get() is not None
    ):
        raise CanonicalMutationError("nested canonical operations are not allowed")
    guard_canonical_entry(session)
    savepoint = session.get_nested_transaction()
    if not session.in_transaction() or savepoint is None:
        raise CanonicalMutationError("initial insertion requires a caller-owned savepoint")
    require_coordination(session)
    fields = {"is_published": False, "publication_state": "unpublished", "revision": 0}
    competition = Competition(**fields)
    token = _initial_insert.set((session, competition, fields, savepoint))
    try:
        session.add(competition)
        _refuse_unresolved_flush(session, None, None)
        session.flush()
        return competition
    except Exception:
        # A caller catching this error must not subsequently flush rejected work.
        # Installing protection does not discard or roll back caller-owned state.
        try:
            guard_canonical_entry(session)
        except CanonicalMutationError:
            pass
        raise
    finally:
        _initial_insert.reset(token)


def add_organizer_link(session, competition, organizer_id):
    fields = dict(competition_id=competition.id, organizer_id=organizer_id, role="organizer")
    write_canonical_fields(CompetitionOrganizer(**fields), fields, session=session, insert=True)


def publish_competition(session, competition):
    write_canonical_fields(
        competition, dict(publication_state="published", is_published=True), session=session
    )


def guard_canonical_entry(session: Session) -> None:
    """Inspect before savepoints/queries without changing pending work.

    After rejection, all canonical flushes require the shared context, including
    changes to newly dirty objects. Restoring fields permits unrelated work and
    contextual writes; protection remains until explicit outer rollback. An outer
    rollback resets protection. Listeners remain installed but are then inert.
    Existing provenance is conservative: loaded relationships cannot prove complete,
    current candidate-only association (collections may be filtered or stale).
    Resolve/rollback pending provenance and use an authorized write context instead.
    This does not guard arbitrary SQL or sessions that never enter these services.
    """
    if _pending_canonical(session):
        session.info[_BLOCKED] = True
        if not event.contains(session, "before_flush", _refuse_unresolved_flush):
            event.listen(session, "before_flush", _refuse_unresolved_flush)
            event.listen(session, "after_soft_rollback", _end_rejected_transaction)
        raise CanonicalMutationError("unscoped canonical changes must be resolved before mutation")


def require_canonical_write(competition: Competition, session: Session | None = None) -> None:
    active = _active.get()
    if (
        active is None
        or active[1] is not competition
        or (session is not None and active[0] is not session)
        or object_session(competition) is not active[0]
        or active[0].get_nested_transaction() is not active[2]
    ):
        raise CanonicalMutationError("canonical mutation requires the shared write context")


def locked_competition(session: Session, competition_id: int) -> Competition:
    active = _active.get()
    if active is None or active[0] is not session or active[1].id != competition_id:
        raise CanonicalMutationError("competition must be locked before dependent rows")
    require_canonical_write(active[1], session)
    return active[1]


@contextmanager
def canonical_write(
    session: Session,
    competition_id: int,
    *,
    expected_revision: int,
    lifecycle_action: str | None = None,
):
    if (
        _active.get() is not None
        or _pair_active.get() is not None
        or _initial_insert.get() is not None
    ):
        raise CanonicalMutationError("nested canonical operations are not allowed")
    guard_canonical_entry(session)
    if type(expected_revision) is not int or not 0 <= expected_revision < 2**63 - 1:
        raise CanonicalMutationError("an explicit valid expected revision is required")
    if type(competition_id) is not int or competition_id <= 0:
        raise CanonicalMutationError("competition ID must be a positive integer")
    if not session.in_transaction():
        raise CanonicalMutationError("canonical write requires a caller-owned transaction")
    require_coordination(session)
    with session.begin_nested() as savepoint:
        competition = session.scalar(
            select(Competition)
            .where(Competition.id == competition_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if competition is None:
            raise CanonicalMutationError("competition was not found")
        if competition.revision != expected_revision:
            raise CanonicalMutationError("competition revision is stale")
        original_state = competition.publication_state
        original_assessment_revision = competition.assessment_revision
        token = _active.set((session, competition, savepoint))
        approved_token = _approved.set({})
        material_token = _material_changed.set(False)
        try:
            yield competition
            require_canonical_write(competition, session)
            if competition.revision != expected_revision:
                raise CanonicalMutationError("revision may only be changed by the write context")
            if competition.assessment_revision != original_assessment_revision:
                raise CanonicalMutationError(
                    "assessment_revision may only be changed by the internal helper"
                )
            permitted = {
                "cancel": ({"published"}, "cancelled"),
                "remove": ({"published", "cancelled"}, "removed"),
                "restore": ({"cancelled", "removed"}, "published"),
            }
            if lifecycle_action in permitted:
                origins, destination = permitted[lifecycle_action]
                if original_state not in origins or competition.publication_state != destination:
                    raise CanonicalMutationError("invalid lifecycle transition")
            elif lifecycle_action == "correct":
                if competition.publication_state != original_state:
                    raise CanonicalMutationError("correction cannot change publication state")
            elif lifecycle_action is not None:
                raise CanonicalMutationError("unknown lifecycle operation")
            elif (
                original_state in {"cancelled", "removed"}
                and competition.publication_state != original_state
            ):
                raise CanonicalMutationError("restoration requires lifecycle approval")
            if competition.is_published is not (
                competition.publication_state in {"published", "cancelled"}
            ):
                raise CanonicalMutationError("publication state and compatibility flag disagree")
            _refuse_unresolved_flush(session, None, None)
            next_fields = {"revision": expected_revision + 1}
            bump_assessment = _material_changed.get()
            if bump_assessment:
                next_assessment = original_assessment_revision + 1
                if next_assessment >= 2**63 - 1:
                    raise CanonicalMutationError("assessment revision overflow")
                next_fields["assessment_revision"] = next_assessment
            write_canonical_fields(competition, next_fields, session=session)
            if bump_assessment:
                session.add(
                    DuplicateAssessmentChange(
                        competition_id=competition.id,
                        new_version=next_fields["assessment_revision"],
                        reason_code=(
                            f"canonical_{lifecycle_action}"
                            if lifecycle_action
                            else "canonical_material_update"
                        ),
                        before_value={"revision": expected_revision},
                        after_value={"revision": expected_revision + 1},
                        provenance={"kind": "canonical_write"},
                    )
                )
            session.flush()
        finally:
            _material_changed.reset(material_token)
            _approved.reset(approved_token)
            _active.reset(token)


@contextmanager
def canonical_write_pair(
    session: Session,
    competition_ids,
    *,
    expected_revisions,
    operation,
    redirect_updates=None,
):
    """Lock and mutate exactly two competitions for duplicate decisions only.

    The only caller-declared canonical field is ``duplicate_of_id``. Both rows
    receive exactly one revision increment. Candidate and decision-event writes
    made by the caller remain inside this same savepoint and outer transaction.
    """
    if (
        _active.get() is not None
        or _pair_active.get() is not None
        or _initial_insert.get() is not None
    ):
        raise CanonicalMutationError("nested or overlapping canonical operations are not allowed")
    guard_canonical_entry(session)
    ids = tuple(competition_ids)
    if (
        len(ids) != 2
        or len(set(ids)) != 2
        or any(type(value) is not int or value <= 0 for value in ids)
    ):
        raise CanonicalMutationError(
            "duplicate operation requires exactly two distinct competition IDs"
        )
    ordered_ids = tuple(sorted(ids))
    if not isinstance(expected_revisions, dict) or set(expected_revisions) != set(ordered_ids):
        raise CanonicalMutationError("expected revisions must cover exactly both competitions")
    if any(
        type(expected_revisions[value]) is not int or not 0 <= expected_revisions[value] < 2**63 - 1
        for value in ordered_ids
    ):
        raise CanonicalMutationError("both expected revisions must be nonnegative integers")
    updates = {} if redirect_updates is None else dict(redirect_updates)
    if operation not in {"confirm_distinct", "consolidate", "reverse"}:
        raise CanonicalMutationError("unsupported duplicate mutation operation")
    if operation == "confirm_distinct" and updates:
        raise CanonicalMutationError("duplicate decisions cannot change redirects")
    if operation == "consolidate" and len(updates) != 1:
        raise CanonicalMutationError("consolidation must declare exactly one redirect")
    if operation == "reverse" and len(updates) != 1:
        raise CanonicalMutationError("reversal must declare exactly one redirect clear")
    if not set(updates).issubset(ordered_ids):
        raise CanonicalMutationError("redirect updates may target only the locked pair")
    if any(type(source) is not int for source in updates):
        raise CanonicalMutationError("redirect source IDs must be integers")
    if not session.in_transaction():
        raise CanonicalMutationError("canonical write requires a caller-owned transaction")
    require_coordination(session)
    for source, target in updates.items():
        if target is not None and (
            type(target) is not int or target not in ordered_ids or target == source
        ):
            raise CanonicalMutationError(
                "duplicate redirects must point to the other locked competition"
            )
    proposed = {value: updates.get(value, _MISSING_REDIRECT) for value in ordered_ids}
    for source, target in updates.items():
        if target is not None and proposed[target] == source:
            raise CanonicalMutationError("duplicate redirects cannot form a cycle")

    with session.begin_nested() as savepoint:
        rows = session.scalars(
            select(Competition)
            .where(Competition.id.in_(ordered_ids))
            .order_by(Competition.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        if len(rows) != 2 or tuple(row.id for row in rows) != ordered_ids:
            raise CanonicalMutationError("both competitions must exist")
        competitions = dict(zip(ordered_ids, rows, strict=True))
        for competition_id, competition in competitions.items():
            if competition.revision != expected_revisions[competition_id]:
                raise CanonicalMutationError("one or both competition revisions are stale")
        # Redirect targets must remain canonical; this rejects chains and cycles.
        for source, target in updates.items():
            if target is not None:
                target_row = competitions[target]
                if target_row.duplicate_of_id is not None:
                    raise CanonicalMutationError("redirect target is already consolidated")
                dependent = session.scalar(
                    select(Competition.id).where(Competition.duplicate_of_id == source).limit(1)
                )
                if dependent is not None:
                    raise CanonicalMutationError("redirect would create a duplicate chain")
        original_redirects = {
            competition_id: competition.duplicate_of_id
            for competition_id, competition in competitions.items()
        }
        original_assessment_revisions = {
            competition_id: competition.assessment_revision
            for competition_id, competition in competitions.items()
        }
        if operation == "consolidate":
            source, target = next(iter(updates.items()))
            if target is None or original_redirects[source] is not None:
                raise CanonicalMutationError(
                    "consolidation requires a new redirect from a canonical record"
                )
        elif operation == "reverse":
            source, target = next(iter(updates.items()))
            if target is not None or original_redirects[source] != next(
                value for value in ordered_ids if value != source
            ):
                raise CanonicalMutationError("reversal must clear the existing pair redirect")
        token = _pair_active.set(
            (
                session,
                competitions,
                savepoint,
                dict(expected_revisions),
                updates,
                original_redirects,
            )
        )
        approved_token = _approved.set({})
        try:
            for source, intended in updates.items():
                competition = competitions[source]
                if competition.duplicate_of_id is not None and intended is not None:
                    raise CanonicalMutationError(
                        "already redirected competitions cannot be consolidated"
                    )
                competition.duplicate_of_id = intended
                _approved.get()[competition] = (
                    _fingerprint(session, competition),
                    {"duplicate_of_id": intended},
                )
            _refuse_unresolved_flush(session, None, None)
            yield {"competitions": competitions, "original_redirects": original_redirects}
            if session.get_nested_transaction() is not savepoint:
                raise CanonicalMutationError("duplicate mutation savepoint is no longer active")
            for competition_id, competition in competitions.items():
                expected = expected_revisions[competition_id]
                if competition.revision != expected:
                    raise CanonicalMutationError(
                        "revision may only be changed by the write context"
                    )
                if competition.assessment_revision != original_assessment_revisions[competition_id]:
                    raise CanonicalMutationError(
                        "assessment_revision may only be changed by the internal helper"
                    )
                state = inspect(competition)
                for key, attribute in state.attrs.items():
                    if not attribute.history.has_changes():
                        continue
                    if key == "duplicate_of_id" and competition_id in updates:
                        if competition.duplicate_of_id != updates[competition_id]:
                            raise CanonicalMutationError(
                                "declared redirect was changed during duplicate operation"
                            )
                        continue
                    raise CanonicalMutationError(
                        "duplicate operation changed an unauthorized competition field"
                    )
                if (
                    competition_id in updates
                    and competition.duplicate_of_id != updates[competition_id]
                ):
                    raise CanonicalMutationError(
                        "declared redirect was changed during duplicate operation"
                    )
                competition.revision = expected + 1
                permitted = {"revision": expected + 1}
                if competition_id in updates:
                    permitted["duplicate_of_id"] = updates[competition_id]
                if operation in {"consolidate", "reverse"}:
                    next_assessment = original_assessment_revisions[competition_id] + 1
                    if next_assessment >= 2**63 - 1:
                        raise CanonicalMutationError("assessment revision overflow")
                    competition.assessment_revision = next_assessment
                    permitted["assessment_revision"] = next_assessment
                    session.add(
                        DuplicateAssessmentChange(
                            competition_id=competition_id,
                            new_version=next_assessment,
                            reason_code=f"redirect_topology_{operation}",
                            before_value={
                                "duplicate_of_id": original_redirects[competition_id],
                            },
                            after_value={
                                "duplicate_of_id": competition.duplicate_of_id,
                            },
                            provenance={"kind": "canonical_write_pair", "operation": operation},
                        )
                    )
                _approved.get()[competition] = (_fingerprint(session, competition), permitted)
            _refuse_unresolved_flush(session, None, None)
            session.flush()
        finally:
            _approved.reset(approved_token)
            _pair_active.reset(token)


_MISSING_REDIRECT = object()


event.listen(Session, "before_flush", _refuse_unresolved_flush)
