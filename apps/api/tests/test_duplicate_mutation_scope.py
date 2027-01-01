"""Offline contracts for the duplicate-only two-competition mutation scope and v1 workflows."""

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.orm import Session, make_transient_to_detached
from sqlalchemy.orm.attributes import set_committed_value

from app import competition_mutations as writes
from app.competition_visibility import available_details, public_competition_visibility_predicate
from app.duplicate_detection.assessment import PolicyContext
from app.models import Competition, DuplicateDecisionEvent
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
            assessment_revision=0,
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
        snapshots = {
            row: (row.revision, row.assessment_revision, row.duplicate_of_id) for row in rows
        }
        try:
            yield nested
        except Exception:
            rollback["called"] = True
            for row, (revision, assessment_revision, duplicate_of_id) in snapshots.items():
                set_committed_value(row, "revision", revision)
                set_committed_value(row, "assessment_revision", assessment_revision)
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


def _coord_stub():
    return SimpleNamespace(require_authorization_until=lambda _dt: None)


def _ok_policy():
    return PolicyContext(
        eval_time=datetime(2027, 1, 1, tzinfo=UTC), registry=None, unavailable=False
    )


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
    assert (rows[0].assessment_revision, rows[1].assessment_revision) == (1, 1)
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
    session, _, _rollback, _ = _session_pair(monkeypatch, ids=(2, 8), revisions=session_revisions)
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


def test_pair_scope_rejects_direct_assessment_revision_edit(monkeypatch):
    session, rows, rollback, _ = _session_pair(monkeypatch)
    with pytest.raises(
        writes.CanonicalMutationError,
        match="assessment_revision may only be changed by the internal helper",
    ):
        with writes.canonical_write_pair(
            session,
            (2, 8),
            expected_revisions={2: 4, 8: 9},
            operation="consolidate",
            redirect_updates={8: 2},
        ) as scope:
            scope["competitions"][2].assessment_revision = 99
    assert rollback["called"]
    assert (rows[0].assessment_revision, rows[1].assessment_revision) == (0, 0)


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
    session, _rows, rollback, _ = _session_pair(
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


def test_legacy_combined_decide_is_deprecated_after_coordination(monkeypatch):
    called = []
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: called.append("guard"))
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: called.append("coord"))
    db = SimpleNamespace(in_transaction=lambda: True)
    with pytest.raises(duplicates.DuplicateConflict, match="deprecated"):
        duplicates.decide(db, a_id=2, b_id=8)
    assert called == ["guard", "coord"]


@pytest.mark.parametrize("action", ["classified_same", "classified_distinct"])
def test_classify_records_event_without_changing_revisions_or_redirects(monkeypatch, action):
    admin = SimpleNamespace(id=uuid4())
    comp_a = SimpleNamespace(id=2, revision=4, assessment_revision=1, duplicate_of_id=None)
    comp_b = SimpleNamespace(id=8, revision=9, assessment_revision=2, duplicate_of_id=None)
    pair = SimpleNamespace(
        competition_a_id=2,
        competition_b_id=8,
        review_state="pending",
        review_revision=0,
        current_classification_event_id=None,
        active_consolidation_event_id=None,
    )
    added = []

    @contextmanager
    def nested():
        yield

    db = SimpleNamespace(
        in_transaction=lambda: True,
        begin_nested=nested,
        add=added.append,
        flush=lambda: setattr(added[-1], "id", added[-1].id or uuid4()) if added else None,
    )
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: _coord_stub())
    monkeypatch.setattr(duplicates, "_lock_pair", lambda *_a, **_k: (comp_a, comp_b))
    monkeypatch.setattr(duplicates, "_lock_candidate", lambda *_a, **_k: pair)
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)
    monkeypatch.setattr(
        duplicates,
        "build_pair_assessment",
        lambda *_a, **_k: {
            "assessment_complete": True,
            "incomplete_reasons": [],
            "assessment_digest": "dup-assess-v1:" + "a" * 64,
            "assessment_revisions": {"a": 1, "b": 2},
            "epoch_vector": [],
            "valid_until": None,
            "evaluated_at": "2027-01-01T00:00:00.000000Z",
            "competitions": [],
        },
    )
    event = duplicates.classify(
        db,
        a_id=2,
        b_id=8,
        admin=admin,
        action=action,
        reason="reviewed evidence and source identity",
        expected_a=4,
        expected_b=9,
        expected_review_revision=0,
        expected_classification_event_id=None,
        assessment_digest="dup-assess-v1:" + "a" * 64,
        policy=_ok_policy(),
    )
    assert event.action == action
    assert event.event_schema_version == 1
    assert event.pair_review_revision == 1
    assert (event.resulting_a_revision, event.resulting_b_revision) == (4, 9)
    assert (comp_a.revision, comp_b.revision) == (4, 9)
    assert (comp_a.duplicate_of_id, comp_b.duplicate_of_id) == (None, None)
    assert pair.review_revision == 1
    assert pair.review_state == action
    assert pair.current_classification_event_id == event.id
    assert pair.active_consolidation_event_id is None


def test_consolidate_requires_valid_token_and_preserves_published_survivor(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    cls_id = uuid4()
    pair = SimpleNamespace(
        competition_a_id=2,
        competition_b_id=8,
        review_state="classified_same",
        review_revision=1,
        current_classification_event_id=cls_id,
        active_consolidation_event_id=None,
    )
    canonical = SimpleNamespace(
        id=2,
        revision=4,
        assessment_revision=0,
        duplicate_of_id=None,
        publication_state="unpublished",
    )
    published_dup = SimpleNamespace(
        id=8, revision=9, assessment_revision=0, duplicate_of_id=None, publication_state="published"
    )
    cls_event = SimpleNamespace(id=cls_id, action="classified_same", event_schema_version=1)
    db = SimpleNamespace(in_transaction=lambda: True, get=lambda *_: cls_event)
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: _coord_stub())
    monkeypatch.setattr(duplicates, "_lock_candidate", lambda *_a, **_k: pair)
    monkeypatch.setattr(
        duplicates, "evaluate_classification_validity", lambda *_a, **_k: (True, [])
    )
    monkeypatch.setattr(
        duplicates,
        "build_pair_assessment",
        lambda *_a, **_k: {
            "assessment_complete": True,
            "incomplete_reasons": [],
            "assessment_digest": "dup-assess-v1:" + "b" * 64,
            "valid_until": None,
        },
    )
    monkeypatch.setattr("app.competition_changes.service.actor", lambda *_a, **_k: admin)

    @contextmanager
    def pair_scope(_db, *_args, **_kwargs):
        yield {
            "competitions": {2: canonical, 8: published_dup},
            "original_redirects": {2: None, 8: None},
        }

    monkeypatch.setattr(duplicates, "canonical_write_pair", pair_scope)
    with pytest.raises(duplicates.DuplicateConflict, match="select the published competition"):
        duplicates.consolidate(
            db,
            a_id=2,
            b_id=8,
            admin=admin,
            survivor_id=2,
            reason="same official event",
            expected_a=4,
            expected_b=9,
            expected_review_revision=1,
            classification_event_id=cls_id,
            impact_token="dup-impact-v1:" + "c" * 64,
            policy=_ok_policy(),
        )
    assert pair.active_consolidation_event_id is None


def test_consolidate_redirects_one_of_two_published_records(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    cls_id = uuid4()
    pair = SimpleNamespace(
        competition_a_id=2,
        competition_b_id=8,
        review_state="classified_same",
        review_revision=1,
        current_classification_event_id=cls_id,
        active_consolidation_event_id=None,
    )
    canonical = Competition(
        id=2, title="Canonical", publication_state="published", is_published=True
    )
    duplicate = Competition(
        id=8, title="Duplicate", publication_state="published", is_published=True
    )
    assert available_details(canonical) and available_details(duplicate)
    cls_event = SimpleNamespace(id=cls_id, action="classified_same", event_schema_version=1)
    added = []
    db = SimpleNamespace(
        added=added,
        in_transaction=lambda: True,
        get=lambda *_: cls_event,
        add=added.append,
        flush=lambda: setattr(added[-1], "id", added[-1].id or uuid4()) if added else None,
    )
    expected_token = "dup-impact-v1:" + "d" * 64
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: _coord_stub())
    monkeypatch.setattr(duplicates, "_lock_candidate", lambda *_a, **_k: pair)
    monkeypatch.setattr(
        duplicates, "evaluate_classification_validity", lambda *_a, **_k: (True, [])
    )
    monkeypatch.setattr(
        duplicates,
        "build_pair_assessment",
        lambda *_a, **_k: {
            "assessment_complete": True,
            "incomplete_reasons": [],
            "assessment_digest": "dup-assess-v1:" + "b" * 64,
            "valid_until": None,
        },
    )
    monkeypatch.setattr(
        duplicates,
        "compute_consolidation_impact",
        lambda *_a, **_k: {"token": expected_token, "snapshot": {"complete": True}},
    )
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
    event = duplicates.consolidate(
        db,
        a_id=2,
        b_id=8,
        admin=admin,
        survivor_id=2,
        reason="same official event and organizer",
        expected_a=4,
        expected_b=9,
        expected_review_revision=1,
        classification_event_id=cls_id,
        impact_token=expected_token,
        policy=_ok_policy(),
    )
    assert captured == {"operation": "consolidate", "redirects": {8: 2}}
    assert pair.review_state == "consolidated"
    assert pair.review_revision == 2
    assert pair.current_classification_event_id == cls_id
    assert pair.active_consolidation_event_id == event.id
    assert duplicate.duplicate_of_id == canonical.id
    assert available_details(canonical)
    assert not available_details(duplicate)
    assert event.redirect_transition == {
        "source_id": 8,
        "survivor_id": 2,
        "before_source_target": None,
        "after_source_target": 2,
        "before_survivor_target": None,
        "after_survivor_target": None,
    }
    assert "duplicate_of_id IS NULL" in str(public_competition_visibility_predicate().compile())


def test_duplicate_reversal_requires_impact_token_and_records_v1_reversal(monkeypatch):
    admin = SimpleNamespace(id=uuid4())
    event_id = uuid4()
    original = SimpleNamespace(
        id=event_id,
        action="consolidated",
        event_schema_version=1,
        competition_a_id=2,
        competition_b_id=8,
        resulting_a_revision=5,
        resulting_b_revision=10,
        redirect_transition={
            "source_id": 8,
            "survivor_id": 2,
            "before_source_target": None,
            "after_source_target": 2,
            "before_survivor_target": None,
            "after_survivor_target": None,
        },
    )
    pair = SimpleNamespace(
        competition_a_id=2,
        competition_b_id=8,
        review_state="consolidated",
        review_revision=2,
        current_classification_event_id=uuid4(),
        active_consolidation_event_id=event_id,
    )
    source = Competition(id=8, revision=10, duplicate_of_id=2)
    target = Competition(id=2, revision=5, duplicate_of_id=None)
    for competition in (source, target):
        set_committed_value(competition, "title", "Published listing")
        set_committed_value(competition, "publication_state", "published")
        set_committed_value(competition, "is_published", True)
    assert not available_details(source)
    added = []
    db = SimpleNamespace(added=added, in_transaction=lambda: True)
    db.get = lambda *_: original
    db.add = added.append
    db.flush = lambda: setattr(added[-1], "id", added[-1].id or uuid4()) if added else None
    db.scalars = lambda *_: _Rows([target, source])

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
    expected_token = "dup-reversal-impact-v1:" + "e" * 64
    monkeypatch.setattr(duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(duplicates, "require_coordination", lambda *_: _coord_stub())
    monkeypatch.setattr(duplicates, "_lock_candidate", lambda *_a, **_k: pair)
    monkeypatch.setattr(
        duplicates,
        "compute_reversal_impact",
        lambda *_a, **_k: {"token": expected_token, "snapshot": {"complete": True}},
    )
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
    with pytest.raises(duplicates.DuplicateConflict, match="dup-reversal-impact-v1"):
        duplicates.reverse(
            db,
            event_id=event_id,
            admin=admin,
            reason="missing token",
            expected_a=5,
            expected_b=10,
        )

    reversal = duplicates.reverse(
        db,
        event_id=event_id,
        admin=admin,
        reason="reversing the prior consolidation",
        expected_a=5,
        expected_b=10,
        expected_review_revision=2,
        impact_token=expected_token,
    )
    assert captured == {
        "ids": (2, 8),
        "revisions": {2: 5, 8: 10},
        "operation": "reverse",
        "updates": {8: None},
    }
    assert reversal.action == "reversed"
    assert reversal.event_schema_version == 1
    assert reversal.pair_review_revision == 3
    assert reversal.consolidation_event_id == event_id
    assert pair.active_consolidation_event_id is None
    assert pair.current_classification_event_id is None
    assert pair.review_state == "reversed"
    assert available_details(source)
