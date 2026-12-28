"""Offline contracts for the duplicate-only two-competition mutation scope."""

from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import Session, make_transient_to_detached
from sqlalchemy.orm.attributes import set_committed_value

from app import competition_mutations as writes
from app.competition_visibility import available_details, public_competition_visibility_predicate
from app.models import Competition, DuplicateCandidate, DuplicateDecisionEvent
from app.review import duplicates


class _Rows:
    def __init__(self, values):
        self.values = values

    def all(self):
        return self.values


def _session_pair(monkeypatch, *, revisions=(4, 9), ids=(2, 8), redirects=None, flush_error=None):
    session = Session()
    rows = []
    for competition_id, revision in zip(ids, revisions, strict=True):
        row = Competition(
            id=competition_id,
            revision=revision,
            publication_state="unpublished",
            is_published=False,
            duplicate_of_id=(redirects or {}).get(competition_id),
        )
        make_transient_to_detached(row)
        session.add(row)
        rows.append(row)
    rows.sort(key=lambda row: row.id)

    nested = None
    rollback = {"called": False}

    @contextmanager
    def begin_nested():
        nonlocal nested
        nested = object()
        snapshots = {row: (row.revision, row.duplicate_of_id) for row in rows}
        try:
            yield nested
        except Exception:
            rollback["called"] = True
            for row, (revision, duplicate_of_id) in snapshots.items():
                set_committed_value(row, "revision", revision)
                set_committed_value(row, "duplicate_of_id", duplicate_of_id)
            callback = session.info.get("offline_savepoint_rollback")
            if callback:
                callback()
            for value in list(session.new):
                session.expunge(value)
            raise
        finally:
            nested = None

    captured = {}

    def scalars(statement):
        captured["sql"] = str(statement)
        return _Rows(rows)

    def scalar(_statement):
        return None

    def flush():
        writes._refuse_unresolved_flush(session, None, None)
        if flush_error:
            raise flush_error

    monkeypatch.setattr(writes, "require_coordination", lambda *a: None)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *a: None)
    monkeypatch.setattr(session, "in_transaction", lambda: True)
    monkeypatch.setattr(session, "begin_nested", begin_nested)
    monkeypatch.setattr(session, "get_nested_transaction", lambda: nested)
    monkeypatch.setattr(session, "scalars", scalars)
    monkeypatch.setattr(session, "scalar", scalar)
    monkeypatch.setattr(session, "flush", flush)
    return session, rows, rollback, captured


def test_pair_scope_locks_ascending_and_increments_both_once(monkeypatch):
    session, rows, _, captured = _session_pair(monkeypatch, ids=(8, 2), revisions=(9, 4))

    with writes.canonical_write_pair(
        session,
        (8, 2),
        expected_revisions={8: 9, 2: 4},
        operation="consolidate",
        redirect_updates={8: 2},
    ) as scope:
        assert scope["competitions"] == {2: rows[0], 8: rows[1]}
        assert scope["original_redirects"] == {2: None, 8: None}

    assert "ORDER BY competitions.id" in captured["sql"]
    assert (rows[0].revision, rows[1].revision) == (5, 10)
    assert rows[1].duplicate_of_id == 2


@pytest.mark.parametrize(
    ("ids", "revisions", "expected", "message"),
    [
        ((2,), (4,), {2: 4}, "exactly two distinct"),
        ((2, 2), (4, 4), {2: 4}, "exactly two distinct"),
        ((2, 8), (4, 8), {2: 4, 8: 9}, "stale"),
        ((2, 8), (3, 9), {2: 4, 8: 9}, "stale"),
        ((2, 8), (4, 9), {2: 4}, "cover exactly both"),
    ],
)
def test_pair_scope_rejects_invalid_membership_or_revisions(
    monkeypatch, ids, revisions, expected, message
):
    session_revisions = revisions if len(revisions) == 2 else (4, 9)
    session, _, rollback, _ = _session_pair(monkeypatch, ids=(2, 8), revisions=session_revisions)
    with pytest.raises(writes.CanonicalMutationError, match=message):
        with writes.canonical_write_pair(
            session,
            ids,
            expected_revisions=expected,
            operation="confirm_distinct",
        ):
            pass


def test_pair_scope_rejects_undeclared_canonical_field(monkeypatch):
    session, rows, rollback, _ = _session_pair(monkeypatch)
    with pytest.raises(writes.CanonicalMutationError, match="unauthorized competition field"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ) as scope:
            scope["competitions"][2].title = "unapproved edit"
    assert rollback["called"]
    assert (rows[0].revision, rows[1].revision) == (4, 9)


def test_pair_scope_rejects_chains_and_nested_scope(monkeypatch):
    session, _, rollback, _ = _session_pair(monkeypatch)
    with pytest.raises(writes.CanonicalMutationError, match="nested or overlapping"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ):
            with writes.canonical_write_pair(
                session,
                (2, 8),
                expected_revisions={2: 4, 8: 9},
                operation="confirm_distinct",
            ):
                pass
    assert rollback["called"]


def test_pair_scope_rejects_chains_and_undeclared_redirect_change(monkeypatch):
    session, _, _, _ = _session_pair(monkeypatch, redirects={2: 8})
    with pytest.raises(writes.CanonicalMutationError, match="already consolidated"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ):
            pass

    # Start a clean session/context after the rejected preflight.
    session.expunge_all()
    session, rows, rollback, _ = _session_pair(monkeypatch)
    with pytest.raises(writes.CanonicalMutationError, match="declared redirect"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ):
            rows[1].duplicate_of_id = None
    assert rollback["called"]


def test_duplicate_migration_keeps_candidate_history_restrictive_and_downgrade_safe():
    from pathlib import Path

    migration = (
        Path(__file__).parents[1]
        / "migrations"
        / "versions"
        / "a619d34e7b20_duplicate_decision_history.py"
    ).read_text()
    assert 'down_revision = "f5a83b0d721c"' in migration
    assert 'ondelete="RESTRICT"' in migration
    assert "duplicate_candidates_competition_a_id_fkey" in migration
    assert "duplicate_candidates_competition_b_id_fkey" in migration
    assert "op.alter_column" not in migration
    assert "refusing destructive downgrade" in migration
    assert "trg_duplicate_decision_events_append_only" in migration
    assert "action IN ('confirmed_same', 'consolidated')" in migration


def test_pair_scope_rolls_back_when_final_audit_flush_fails(monkeypatch):
    session, rows, rollback, _ = _session_pair(
        monkeypatch, flush_error=RuntimeError("synthetic audit insertion failure")
    )
    with pytest.raises(RuntimeError, match="audit insertion failure"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ):
            pass
    assert rollback["called"]


def test_pair_scope_rolls_back_when_second_revision_update_fails(monkeypatch):
    session, _, rollback, _ = _session_pair(monkeypatch)

    def fail_second_revision(target, value, _old, _initiator):
        if target.id == 8 and value == 10:
            raise RuntimeError("synthetic second-record mutation failure")

    sqlalchemy_event.listen(Competition.revision, "set", fail_second_revision)
    try:
        with pytest.raises(RuntimeError, match="second-record mutation failure"):
            with writes.canonical_write_pair(
                session,
                (2, 8),
                expected_revisions={2: 4, 8: 9},
                operation="confirm_distinct",
            ):
                pass
    finally:
        sqlalchemy_event.remove(Competition.revision, "set", fail_second_revision)
    assert rollback["called"]


def test_pair_scope_rejects_missing_competition(monkeypatch):
    session, _, rollback, _ = _session_pair(monkeypatch)
    monkeypatch.setattr(session, "scalars", lambda _statement: _Rows([]))
    with pytest.raises(writes.CanonicalMutationError, match="both competitions must exist"):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="confirm_distinct",
        ):
            pass
    assert rollback["called"]


@pytest.mark.parametrize(
    ("action", "canonical_id", "review_state", "redirects"),
    [
        ("confirmed_same", 2, "confirmed_same", {8: 2}),
        ("confirmed_distinct", None, "confirmed_distinct", {}),
        ("consolidated", 2, "confirmed_same", {8: 2}),
    ],
)
def test_duplicate_decision_service_records_supported_actions(
    monkeypatch, action, canonical_id, review_state, redirects
):
    candidate = SimpleNamespace(review_state="pending")
    admin = SimpleNamespace(id=uuid4())
    db = SimpleNamespace(added=[], in_transaction=lambda: True)
    db.add = db.added.append
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "_candidate_for_update", lambda *_: candidate)
    monkeypatch.setattr(duplicates, "_has_overlapping_same_decision", lambda *_: False)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_args, **_kwargs: admin)
    captured = {}

    @contextmanager
    def pair_scope(_db, ids, *, expected_revisions, operation, redirect_updates):
        captured.update(
            ids=ids,
            expected_revisions=expected_revisions,
            operation=operation,
            redirect_updates=redirect_updates,
        )
        comps = {
            2: SimpleNamespace(id=2, duplicate_of_id=None, publication_state="published"),
            8: SimpleNamespace(id=8, duplicate_of_id=None, publication_state="published"),
        }
        originals = {2: None, 8: None}
        for source, target in redirect_updates.items():
            comps[source].duplicate_of_id = target
        yield {"competitions": comps, "original_redirects": originals}

    monkeypatch.setattr(duplicates, "canonical_write_pair", pair_scope)
    event = duplicates.decide(
        db,
        a_id=2,
        b_id=8,
        admin=admin,
        action=action,
        reason="reviewed evidence and source identity",
        expected_a=4,
        expected_b=9,
        canonical_id=canonical_id,
    )
    assert candidate.review_state == review_state
    assert captured["ids"] == (2, 8)
    assert captured["expected_revisions"] == {2: 4, 8: 9}
    assert captured["redirect_updates"] == redirects
    assert (
        captured["operation"]
        == {
            "confirmed_same": "consolidate",
            "confirmed_distinct": "confirm_distinct",
            "consolidated": "consolidate",
        }[action]
    )
    assert event.action == action
    assert (event.resulting_a_revision, event.resulting_b_revision) == (5, 10)
    assert db.added == [event]


def test_confirm_same_requires_canonical_selection(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    candidate = SimpleNamespace(review_state="pending")
    db = SimpleNamespace(in_transaction=lambda: True)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "_candidate_for_update", lambda *_: candidate)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)
    entered_scope = []
    monkeypatch.setattr(
        duplicates,
        "canonical_write_pair",
        lambda *_a, **_k: entered_scope.append(True),
    )

    with pytest.raises(duplicates.DuplicateConflict, match="select one member"):
        duplicates.decide(
            db,
            a_id=2,
            b_id=8,
            admin=admin,
            action="confirmed_same",
            reason="same official event and organizer",
            expected_a=4,
            expected_b=9,
        )
    assert entered_scope == []
    assert candidate.review_state == "pending"


def test_confirm_same_redirects_one_of_two_published_records(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    candidate = SimpleNamespace(review_state="pending")
    canonical = Competition(
        id=2, title="Canonical", publication_state="published", is_published=True
    )
    duplicate = Competition(
        id=8, title="Duplicate", publication_state="published", is_published=True
    )
    assert available_details(canonical) and available_details(duplicate)
    db = SimpleNamespace(added=[], in_transaction=lambda: True)
    db.add = db.added.append
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "_candidate_for_update", lambda *_: candidate)
    monkeypatch.setattr(duplicates, "_has_overlapping_same_decision", lambda *_: False)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)
    captured = {}

    @contextmanager
    def pair_scope(_db, ids, *, expected_revisions, operation, redirect_updates):
        captured.update(operation=operation, redirects=redirect_updates)
        comps = {2: canonical, 8: duplicate}
        originals = {key: value.duplicate_of_id for key, value in comps.items()}
        for source, target in redirect_updates.items():
            comps[source].duplicate_of_id = target
        yield {"competitions": comps, "original_redirects": originals}

    monkeypatch.setattr(duplicates, "canonical_write_pair", pair_scope)
    event = duplicates.decide(
        db,
        a_id=2,
        b_id=8,
        admin=admin,
        action="confirmed_same",
        reason="same official event and organizer",
        expected_a=4,
        expected_b=9,
        canonical_id=2,
    )
    assert captured == {"operation": "consolidate", "redirects": {8: 2}}
    assert candidate.review_state == "confirmed_same"
    assert duplicate.duplicate_of_id == canonical.id
    assert available_details(canonical)
    assert not available_details(duplicate)
    assert event.action == "confirmed_same"
    assert "duplicate_of_id IS NULL" in str(public_competition_visibility_predicate().compile())


def test_confirm_same_preserves_visibility_by_requiring_published_survivor(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    candidate = SimpleNamespace(review_state="pending")
    canonical = SimpleNamespace(id=2, duplicate_of_id=None, publication_state="unpublished")
    published_duplicate = SimpleNamespace(id=8, duplicate_of_id=None, publication_state="published")
    db = SimpleNamespace(in_transaction=lambda: True)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "_candidate_for_update", lambda *_: candidate)
    monkeypatch.setattr(duplicates, "_has_overlapping_same_decision", lambda *_: False)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)

    @contextmanager
    def pair_scope(_db, *_args, **_kwargs):
        yield {
            "competitions": {2: canonical, 8: published_duplicate},
            "original_redirects": {2: None, 8: None},
        }

    monkeypatch.setattr(duplicates, "canonical_write_pair", pair_scope)
    with pytest.raises(duplicates.DuplicateConflict, match="select the published competition"):
        duplicates.decide(
            db,
            a_id=2,
            b_id=8,
            admin=admin,
            action="confirmed_same",
            reason="same official event and organizer",
            expected_a=4,
            expected_b=9,
            canonical_id=2,
        )
    assert candidate.review_state == "pending"
    assert published_duplicate.duplicate_of_id is None


def test_confirm_same_returns_stale_revision_conflict(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "_has_overlapping_same_decision", lambda *_: False)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)

    @contextmanager
    def stale_scope(*_args, **_kwargs):
        raise writes.CanonicalMutationError("one or both competition revisions are stale")
        yield  # pragma: no cover

    monkeypatch.setattr(duplicates, "canonical_write_pair", stale_scope)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)
    with pytest.raises(duplicates.DuplicateConflict, match="revisions are stale"):
        duplicates.decide(
            SimpleNamespace(in_transaction=lambda: True),
            a_id=2,
            b_id=8,
            admin=admin,
            action="confirmed_same",
            reason="same official event and organizer",
            expected_a=4,
            expected_b=9,
            canonical_id=2,
        )


def test_confirm_same_audit_flush_failure_rolls_back_candidate_and_pair(monkeypatch):
    session, rows, rollback, _ = _session_pair(
        monkeypatch, flush_error=RuntimeError("synthetic audit event insert failure")
    )
    for row in rows:
        set_committed_value(row, "publication_state", "published")
        set_committed_value(row, "is_published", True)
    candidate = DuplicateCandidate(
        competition_a_id=2,
        competition_b_id=8,
        score="0.990",
        matching_signals={"official_domain": True},
        algorithm_version="offline-test",
        review_state="pending",
    )
    make_transient_to_detached(candidate)
    session.add(candidate)
    session.info["offline_savepoint_rollback"] = lambda: [
        set_committed_value(candidate, "review_state", "pending"),
        set_committed_value(candidate, "reviewed_at", None),
        set_committed_value(candidate, "review_note", None),
    ]

    def scalar(statement):
        if statement.column_descriptions[0]["entity"] is DuplicateCandidate:
            return candidate
        return None

    monkeypatch.setattr(session, "scalar", scalar)
    monkeypatch.setattr(duplicates, "_has_overlapping_same_decision", lambda *_args: False)
    monkeypatch.setattr(
        "app.competition_changes.service.actor",
        lambda *_args, **_kwargs: SimpleNamespace(id=uuid4()),
    )
    with pytest.raises(RuntimeError, match="audit event insert failure"):
        duplicates.decide(
            session,
            a_id=2,
            b_id=8,
            admin=SimpleNamespace(id=uuid4()),
            action="confirmed_same",
            reason="same official event and organizer",
            expected_a=4,
            expected_b=9,
            canonical_id=2,
        )
    assert rollback["called"]
    assert candidate.review_state == "pending"
    assert candidate.reviewed_at is None and candidate.review_note is None
    assert (rows[0].revision, rows[1].revision) == (4, 9)
    assert rows[1].duplicate_of_id is None
    assert not session.new


def test_duplicate_reversal_records_append_only_reversal(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    event_id = uuid4()
    original = SimpleNamespace(
        id=event_id,
        action="confirmed_same",
        competition_a_id=2,
        competition_b_id=8,
        resulting_a_revision=5,
        resulting_b_revision=10,
    )
    source = Competition(id=8, revision=10, duplicate_of_id=2)
    target = Competition(id=2, revision=5, duplicate_of_id=None)
    for competition in (source, target):
        set_committed_value(competition, "title", "Published listing")
        set_committed_value(competition, "publication_state", "published")
        set_committed_value(competition, "is_published", True)
    assert not available_details(source)
    db = SimpleNamespace(added=[], in_transaction=lambda: True)
    db.get = lambda *_: original
    db.add = db.added.append
    db.scalars = lambda *_: _Rows([target, source])
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: None)

    def scalar(statement):
        entity = statement.column_descriptions[0]["entity"]
        if entity is DuplicateDecisionEvent:
            return (
                original
                if statement.column_descriptions[0]["expr"] is DuplicateDecisionEvent
                else None
            )
        return None

    db.scalar = scalar
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_args, **_kwargs: admin)
    captured = {}

    @contextmanager
    def pair_scope(_db, ids, *, expected_revisions, operation, redirect_updates):
        captured.update(
            ids=ids,
            revisions=expected_revisions,
            operation=operation,
            updates=redirect_updates,
        )
        for source_id, destination_id in redirect_updates.items():
            ({2: target, 8: source}[source_id]).duplicate_of_id = destination_id
        yield {
            "competitions": {2: target, 8: source},
            "original_redirects": {2: None, 8: 2},
        }

    monkeypatch.setattr(duplicates, "canonical_write_pair", pair_scope)
    reversal = duplicates.reverse(
        db,
        event_id=event_id,
        admin=admin,
        reason="reversing the prior consolidation",
        expected_a=5,
        expected_b=10,
    )
    assert captured == {
        "ids": (2, 8),
        "revisions": {2: 5, 8: 10},
        "operation": "reverse",
        "updates": {8: None},
    }
    assert reversal.action == "reversed"
    assert reversal.consolidation_event_id == event_id
    assert db.added == [reversal]
    assert available_details(source)
