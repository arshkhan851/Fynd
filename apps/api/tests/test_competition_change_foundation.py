"""Offline contracts and PostgreSQL DDL; deliberately no engine/connection fixtures."""

import ast
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session, configure_mappers, make_transient_to_detached
from sqlalchemy.schema import CreateTable

from app import competition_mutations as writes
from app.competition_changes.schemas import (
    AdminChangeRequest,
    OwnerChangeRequest,
    parse_change_request,
)
from app.models import Competition, CompetitionChangeEvent, CompetitionChangeRequest, FieldEvidence
from app.review.service import _apply_accepted_evidence, _apply_canonical_value
from app.submissions.service import _publish_approved_competition


def payload(action="correct"):
    return {
        "schema_version": 1,
        "action": action,
        "base_revision": 2,
        "reason": "Updated details",
        "changes": {"fields": [{"op": "set", "field": "title", "value": "New title"}]}
        if action == "correct"
        else {},
    }


@pytest.mark.parametrize("action", ["correct", "cancel", "remove", "restore"])
def test_owner_actions_and_explicit_consent(action):
    data = payload(action)
    if action in {"correct", "restore"}:
        with pytest.raises(ValidationError):
            OwnerChangeRequest.model_validate(data)
        data["consent"] = {"declaration_version": "v1", "declaration_text": "I permit this"}
    request = OwnerChangeRequest.model_validate(data)
    assert request.action == action
    assert parse_change_request(json.dumps(data).encode(), owner=True) == request


def test_admin_cannot_supply_organizer_consent_or_actor_identity():
    for field, value in [
        ("consent", {}),
        ("requester_user_id", "fake"),
        ("originating_submission_id", 1),
        ("requester_kind", "owner"),
    ]:
        with pytest.raises(ValidationError):
            AdminChangeRequest.model_validate({**payload(), field: value})


@pytest.mark.parametrize(
    "field,value",
    [
        ("schema_version", True),
        ("schema_version", "1"),
        ("schema_version", 2),
        ("base_revision", True),
        ("base_revision", "2"),
        ("base_revision", -1),
        ("base_revision", 2**63),
        ("reason", "  "),
        ("action", "publish"),
    ],
)
def test_invalid_request_fields(field, value):
    with pytest.raises(ValidationError):
        AdminChangeRequest.model_validate({**payload(), field: value})


@pytest.mark.parametrize(
    "change",
    [
        {"op": "set", "field": "title", "value": None},
        {"op": "clear", "field": "title"},
        {"op": "clear", "field": "event_timezone", "value": None},
        {"op": "set", "field": "event_timezone", "value": "Not/AZone"},
        {"op": "set", "field": "event_starts", "value": {"at": "2027-01-01T10:00:00"}},
        {"op": "set", "field": "event_starts", "value": {"on": "2027-02-30"}},
        {"op": "set", "field": "event_starts", "value": {"on": "2027-01-01", "at": None}},
        {"op": "set", "field": "official_url", "value": "https://user:pass@example.org"},
        {"op": "set", "field": "prize", "value": "invented"},
    ],
)
def test_existing_value_validation_is_reused(change):
    with pytest.raises(ValidationError):
        AdminChangeRequest.model_validate({**payload(), "changes": {"fields": [change]}})


def test_unchanged_set_clear_and_empty_category_set_are_distinct():
    request = AdminChangeRequest.model_validate(
        {
            **payload(),
            "changes": {
                "fields": [{"op": "clear", "field": "event_timezone"}],
                "categories": {"ids": [], "primary_id": None},
            },
        }
    )
    assert request.changes.fields[0].op == "clear"
    assert request.changes.categories.ids == []
    assert not any(item.field == "title" for item in request.changes.fields)


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"categories": None},
        {"categories": {"ids": [1, 1], "primary_id": 1}},
        {"categories": {"ids": [1], "primary_id": 2}},
        {"categories": {"ids": [True], "primary_id": 1}},
        {"fields": [{"op": "clear", "field": "event_timezone"}] * 2},
    ],
)
def test_invalid_or_empty_correction(changes):
    with pytest.raises(ValidationError):
        AdminChangeRequest.model_validate({**payload(), "changes": changes})


@pytest.mark.parametrize(
    "data",
    [b'{"schema_version":1,"schema_version":1}', b'{"x":NaN}', b"\xff", b"{", b" " * 65537],
    ids=["duplicate", "nonfinite", "utf8", "malformed", "oversize"],
)
def test_bounded_strict_json(data):
    with pytest.raises(ValueError):
        parse_change_request(data, owner=False)


@pytest.fixture
def write_setup(monkeypatch):
    session = MagicMock(spec=Session)
    session.in_transaction.return_value = True
    session.dirty = session.deleted = session.new = set()
    competition = Competition(
        id=7,
        title=None,
        revision=4,
        assessment_revision=0,
        publication_state="published",
        is_published=True,
    )
    make_transient_to_detached(competition)
    session.scalar.return_value = competition
    savepoint = session.begin_nested.return_value.__enter__.return_value
    session.get_nested_transaction.return_value = savepoint
    monkeypatch.setattr(writes, "object_session", lambda value: session)
    monkeypatch.setattr(writes, "require_coordination", lambda *a: None)
    return session, competition


def test_one_increment_for_multiple_internal_changes_and_no_commit(write_setup):
    session, competition = write_setup
    with writes.canonical_write(session, 7, expected_revision=4) as locked:
        assert writes.locked_competition(session, 7) is locked
        _apply_canonical_value(
            locked, FieldEvidence(field_name="title", observed_value={"title": "First"})
        )
        _apply_canonical_value(
            locked,
            FieldEvidence(field_name="description", observed_value={"description": "Second"}),
        )
        assert locked.revision == 4
    assert competition.revision == 5
    assert competition.title == "First" and competition.description == "Second"
    session.commit.assert_not_called()
    statement = session.scalar.call_args.args[0]
    assert "FOR UPDATE" in str(statement.compile(dialect=postgresql.dialect()))
    assert statement.get_execution_options()["populate_existing"] is True
    with pytest.raises(writes.CanonicalMutationError):
        writes.require_canonical_write(competition)


def test_stale_write_does_not_enter_operation(write_setup):
    session, competition = write_setup
    with pytest.raises(writes.CanonicalMutationError, match="stale"):
        with writes.canonical_write(session, 7, expected_revision=3):
            pytest.fail("stale writer entered mutation")
    assert competition.revision == 4
    session.flush.assert_not_called()


@pytest.mark.parametrize("revision", [None, True, "4", -1, 2**63 - 1])
def test_invalid_revision_rejected_before_session_access(write_setup, revision):
    session, _ = write_setup
    with pytest.raises(writes.CanonicalMutationError):
        with writes.canonical_write(session, 7, expected_revision=revision):
            pytest.fail("invalid revision entered mutation")
    session.scalar.assert_not_called()
    session.begin_nested.assert_not_called()


def test_failure_delegates_rollback_to_savepoint_without_increment(write_setup):
    session, competition = write_setup
    with pytest.raises(RuntimeError, match="failure"):
        with writes.canonical_write(session, 7, expected_revision=4):
            raise RuntimeError("failure")
    assert competition.revision == 4
    exit_args = session.begin_nested.return_value.__exit__.call_args.args
    assert exit_args[0] is RuntimeError
    session.commit.assert_not_called()


def test_internal_helpers_require_context_before_queries_or_mutation():
    session = MagicMock(spec=Session)
    competition = Competition(id=7, revision=1, assessment_revision=0)
    evidence = FieldEvidence(field_name="title", observed_value={"title": "unsafe"})
    for call in (
        lambda: _apply_canonical_value(competition, evidence),
        lambda: _apply_accepted_evidence(session, evidence, competition, None),
        lambda: _publish_approved_competition(session, competition, None),
    ):
        with pytest.raises(writes.CanonicalMutationError):
            call()
    session.scalar.assert_not_called()
    session.scalars.assert_not_called()


@pytest.mark.parametrize("state", ["cancelled", "removed"])
def test_correction_cannot_restore_with_existing_write_context(write_setup, state):
    session, competition = write_setup
    competition.publication_state = state
    with pytest.raises(writes.CanonicalMutationError, match="restoration"):
        with writes.canonical_write(session, 7, expected_revision=4):
            competition.publication_state = "published"
    assert competition.revision == 4


def test_nested_operation_and_wrong_competition_rejected(write_setup):
    session, competition = write_setup
    with writes.canonical_write(session, 7, expected_revision=4):
        with pytest.raises(writes.CanonicalMutationError):
            writes.locked_competition(session, 8)
        with pytest.raises(writes.CanonicalMutationError, match="nested"):
            with writes.canonical_write(session, 7, expected_revision=4):
                pytest.fail("nested operation allowed")
    assert competition.revision == 5


def test_model_and_frozen_migration_postgres_ddl_match():
    configure_mappers()
    path = (
        Path(__file__).parents[1]
        / "migrations/versions/e4f72a9c610b_add_competition_change_lifecycle.py"
    )
    tree = ast.parse(path.read_text())
    sql = [
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
        and isinstance(node.args[0], ast.Constant)
    ]

    def normalize(value):
        return " ".join(value.split())

    for model in (CompetitionChangeRequest, CompetitionChangeEvent):
        compiled = str(CreateTable(model.__table__).compile(dialect=postgresql.dialect()))
        # Compare the historical table definition before the later action extension.
        compiled = compiled.replace("'restore', 'review'", "'restore'")
        assert normalize(compiled) in [normalize(value) for value in sql]
    assert any("CASE WHEN is_published" in value for value in sql)
    assert Competition.__table__.c.revision.nullable is False
    assert Competition.__table__.c.publication_state.nullable is False
    assert {c.name for c in Competition.__table__.constraints} >= {
        "ck_competitions_revision",
        "ck_competitions_publication_state",
        "ck_competitions_publication_compatibility",
    }


def test_constraints_explicitly_exclude_null_transition_and_revision_loopholes():
    checks = {
        c.name: str(c.sqltext)
        for c in CompetitionChangeEvent.__table__.constraints
        if hasattr(c, "sqltext")
    }
    assert "previous_status IS NOT NULL" in checks["ck_change_event_transition"]
    assert "before_revision IS NOT NULL" in checks["ck_change_event_revisions"]
    assert "after_revision IS NOT NULL" in checks["ck_change_event_revisions"]
    assert "actor_kind = 'admin'" in checks["ck_change_event_actor"]


def test_candidate_only_operations_do_not_open_canonical_context():
    import inspect

    from app.discovery.persistence import persist_candidates
    from app.review.service import create_category_proposal, reject_evidence

    for function in (persist_candidates, create_category_proposal, reject_evidence):
        assert "canonical_write(" not in inspect.getsource(function)


def test_real_evidence_acceptance_locks_competition_first_and_increments_once(
    write_setup, monkeypatch
):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.auth.models import User
    from app.models import CompetitionSource
    from app.review.service import accept_evidence

    session, competition = write_setup
    evidence = FieldEvidence(
        id=3,
        competition_id=7,
        source_id=9,
        field_name="title",
        field_key="",
        observed_value={"title": "Reviewed title"},
        review_state="candidate",
    )
    reviewer = User(id=uuid4(), is_active=True)
    source = CompetitionSource(
        id=9, registry_source_id="test", source_url="https://example.org/event"
    )
    make_transient_to_detached(evidence)
    session.get.return_value = evidence
    session.scalar.side_effect = [competition, evidence, source, reviewer]
    session.scalars.return_value.all.return_value = []
    monkeypatch.setattr(
        "app.review.service.authorize_source_operation",
        lambda *a: SimpleNamespace(access={"allowed_hosts": ["example.org"]}),
    )
    monkeypatch.setattr("app.review.service.require_coordination", lambda *a: None)
    assert accept_evidence(session, 3, reviewer=reviewer, expected_revision=4) is evidence
    assert competition.title == "Reviewed title"
    assert competition.revision == 5
    assert evidence.review_state == "selected"
    statements = [
        str(call.args[0].compile(dialect=postgresql.dialect()))
        for call in session.scalar.call_args_list
    ]
    assert "FROM competitions" in statements[0] and "FOR UPDATE" in statements[0]
    assert "FROM field_evidence" in statements[1]


def test_submission_helper_requires_competition_context_before_submission_lock(monkeypatch):
    from app.review.service import accept_submission_evidence

    monkeypatch.setattr("app.review.service.require_coordination", lambda *a: None)
    session = MagicMock(spec=Session)
    session.in_transaction.return_value = True
    with pytest.raises(writes.CanonicalMutationError, match="locked before"):
        accept_submission_evidence(
            session,
            1,
            submission_id=2,
            source_id=3,
            competition_id=4,
            validated_evidence_specs={},
            reviewer=None,
        )
    session.scalar.assert_not_called()


def test_unassign_category_uses_shared_revision(write_setup, monkeypatch):
    from uuid import uuid4

    from app.auth.models import User
    from app.models import Category, CompetitionCategory
    from app.review.service import unassign_category

    monkeypatch.setattr("app.review.service.require_coordination", lambda *a: None)
    session, competition = write_setup
    category = Category(id=3, slug="example")
    link = CompetitionCategory(competition_id=7, category_id=3)
    make_transient_to_detached(link)
    reviewer = User(id=uuid4(), is_active=True)
    session.scalar.side_effect = [competition, category, link, reviewer]
    session.scalars.return_value.all.return_value = []
    unassign_category(session, 7, "example", reviewer=reviewer, expected_revision=4)
    session.delete.assert_called_once_with(link)
    assert competition.revision == 5


def test_existing_submission_approval_enters_context_before_submission_lock(
    write_setup, monkeypatch
):
    from app.submissions import service

    session, competition = write_setup
    monkeypatch.setattr(service, "_admin_reviewer", lambda *_: object())
    monkeypatch.setattr(service, "require_coordination", lambda *a: None)

    def stop_after_lock(_session, _submission_id):
        assert writes.locked_competition(session, 7) is competition
        raise RuntimeError("stop without database")

    monkeypatch.setattr(service, "_locked_submission", stop_after_lock)
    with pytest.raises(RuntimeError, match="stop without database"):
        service.approve_submission(
            session,
            submission_id=2,
            reviewer=None,
            existing_competition_id=7,
            expected_revision=4,
        )
    assert competition.revision == 4
    session.rollback.assert_called_once()


def test_complete_migration_graph_has_one_expected_linear_head():
    directory = Path(__file__).parents[1] / "migrations/versions"
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(dir=str(directory.parent))
    heads = script.get_heads()
    assert len(heads) == 1
    assert heads == ["e7a41d8c2b93"]
    assert script.get_revision("e7a41d8c2b93").down_revision == "c2f47a91d650"
    assert script.get_revision("c2f47a91d650").down_revision == "b730e45f8c31"
    assert script.get_revision("b730e45f8c31").down_revision == "a619d34e7b20"
    assert script.get_revision("a619d34e7b20").down_revision == "f5a83b0d721c"
    assert script.get_revision("f5a83b0d721c").down_revision == "e4f72a9c610b"
    assert script.get_revision("e4f72a9c610b").down_revision == "d3a91b6f47c2"

    revisions = list(script.walk_revisions())
    children = {}
    for revision in revisions:
        parents = revision.down_revision
        if parents is None:
            continue
        parents = (parents,) if isinstance(parents, str) else parents
        assert len(parents) == 1, "the current migration history is expected to remain linear"
        for parent in parents:
            assert script.get_revision(parent) is not None
            children[parent] = children.get(parent, 0) + 1
        dependencies = revision.dependencies
        if dependencies:
            dependencies = (dependencies,) if isinstance(dependencies, str) else dependencies
            for dependency in dependencies:
                assert script.get_revision(dependency) is not None
    assert all(count == 1 for count in children.values())


def _write_test_revision(directory, revision, *, parent=None, dependency=None):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{revision}.py"
    path.write_text(
        f"revision = {revision!r}\n"
        f"down_revision = {parent!r}\n"
        "branch_labels = None\n"
        f"depends_on = {dependency!r}\n"
        "def upgrade(): pass\n"
        "def downgrade(): pass\n"
    )


def test_migration_graph_validation_exposes_multiple_heads(tmp_path):
    from alembic.script import ScriptDirectory

    versions = tmp_path / "versions"
    _write_test_revision(versions, "a1", parent=None)
    _write_test_revision(versions, "a2", parent="a1")
    _write_test_revision(versions, "a3", parent="a1")
    assert set(ScriptDirectory(dir=str(tmp_path)).get_heads()) == {"a2", "a3"}


def test_migration_graph_validation_rejects_missing_parent(tmp_path):
    from alembic.script import ScriptDirectory

    _write_test_revision(tmp_path / "versions", "a1", parent="deadbeef")
    with pytest.warns(UserWarning, match="referenced.*not present"):
        with pytest.raises(KeyError):
            ScriptDirectory(dir=str(tmp_path)).get_heads()


def test_migration_graph_validation_rejects_missing_dependency(tmp_path):
    from alembic.script import ScriptDirectory

    _write_test_revision(tmp_path / "versions", "a1", dependency="deadbeef")
    with pytest.raises(KeyError):
        ScriptDirectory(dir=str(tmp_path)).get_heads()


@pytest.mark.parametrize("published, expected", [(True, "published"), (False, "unpublished")])
def test_legacy_orm_insert_publication_default(published, expected):
    from types import SimpleNamespace

    context = SimpleNamespace(get_current_parameters=lambda: {"is_published": published})
    assert Competition.__table__.c.publication_state.default.arg(context) == expected


@pytest.mark.parametrize("state", ["cancelled", "removed"])
def test_content_correction_preserves_publication_state(write_setup, state):
    session, competition = write_setup
    from sqlalchemy.orm.attributes import set_committed_value

    set_committed_value(competition, "publication_state", state)
    set_committed_value(competition, "is_published", state == "cancelled")
    with writes.canonical_write(session, 7, expected_revision=4):
        writes.write_canonical_fields(competition, {"title": "Corrected without restoration"})
    assert competition.publication_state == state
    assert competition.revision == 5


def test_caller_cannot_change_revision_or_compatibility_flag(write_setup):
    session, competition = write_setup
    with pytest.raises(writes.CanonicalMutationError, match="revision may only"):
        with writes.canonical_write(session, 7, expected_revision=4):
            competition.revision = 99
    competition.revision = 4  # Mock savepoint does not perform actual ORM rollback.
    with pytest.raises(writes.CanonicalMutationError, match="compatibility"):
        with writes.canonical_write(session, 7, expected_revision=4):
            competition.is_published = False


def _unbound_entry(session, service):
    from app.review.service import (
        accept_evidence,
        create_category_proposal,
        reject_evidence,
        unassign_category,
    )
    from app.submissions.service import approve_submission

    if service == "proposal":
        return create_category_proposal(session, 7, "example", 9)
    if service == "reject":
        return reject_evidence(session, 3)
    if service == "context":
        with writes.canonical_write(session, 7, expected_revision=None):
            pytest.fail("pending canonical state entered context")
        return
    if service == "accept":
        return accept_evidence(session, 3, commit=False, expected_revision=4)
    if service == "unassign":
        return unassign_category(session, 7, "example", expected_revision=4)
    return approve_submission(
        session, submission_id=2, reviewer=None, existing_competition_id=7,
        expected_revision=4, commit=False,
    )


@pytest.mark.parametrize(
    "service", ["accept", "unassign", "approve", "context", "proposal", "reject"]
)
@pytest.mark.parametrize("pending", ["dirty", "new", "deleted"])
def test_entry_rejects_before_flush_and_later_commit_cannot_persist_pending_edits(
    service, pending, monkeypatch
):
    from sqlalchemy import event

    from app.models import CompetitionCategory

    # Real ORM tracking/flush events, but deliberately no bind, engine or connection.
    with Session() as session:
        competition = Competition(id=7, title="Original", revision=4)
        make_transient_to_detached(competition)
        session.add(competition)
        if pending == "dirty":
            competition.title = "Unscoped"
            value = competition
        elif pending == "new":
            value = Competition(id=8, title="Unscoped")
            session.add(value)
        else:
            value = CompetitionCategory(competition_id=7, category_id=1)
            make_transient_to_detached(value)
            session.add(value)
            session.delete(value)
        transaction = session.get_transaction()
        flush = MagicMock(side_effect=AssertionError("service attempted a flush"))
        with monkeypatch.context() as patch:
            patch.setattr(session, "flush", flush)
            with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
                _unbound_entry(session, service)
        flush.assert_not_called()
        assert session.get_transaction() is transaction
        assert value in getattr(session, pending)
        assert competition.revision == 4
        # The caller's commit is refused, rather than silently discarding their edit.
        sql_flush = MagicMock(side_effect=AssertionError("flush reached SQL execution"))
        event.listen(session, "before_flush", sql_flush)
        with pytest.raises(writes.CanonicalMutationError, match="remain pending"):
            session.commit()
        sql_flush.assert_not_called()
        assert value in getattr(session, pending)
        assert session.get_transaction() is transaction
        # Explicit caller rollback resolves the rejected work; the service never does it.
        session.rollback()
        writes.guard_canonical_entry(session)


def test_entry_allows_unrelated_and_candidate_only_pending_state():
    from uuid import uuid4

    from app.auth.models import User
    from app.models import CompetitionSource

    with Session() as session:
        user = User(id=uuid4(), email="before@example.test")
        make_transient_to_detached(user)
        session.add(user)
        user.email = "after@example.test"
        evidence = FieldEvidence(competition_id=7, review_state="candidate")
        source = CompetitionSource(competition_id=7, source_kind="official")
        session.add_all([evidence, source])
        writes.guard_canonical_entry(session)
        assert user in session.dirty
        assert evidence in session.new and source in session.new


@pytest.mark.parametrize("service", ["accept", "unassign", "approve"])
def test_service_entry_allows_unrelated_pending_work(write_setup, monkeypatch, service):
    from uuid import uuid4

    from app.auth.models import User

    monkeypatch.setattr("app.review.service.require_coordination", lambda *a: None)
    monkeypatch.setattr("app.submissions.service.require_coordination", lambda *a: None)
    session, _ = write_setup
    user = User(id=uuid4(), email="pending@example.test")
    session.new = {user}
    session.begin_nested.side_effect = RuntimeError("reached savepoint boundary")
    with pytest.raises(RuntimeError, match="reached savepoint boundary"):
        _unbound_entry(session, service)
    session.commit.assert_not_called()
    session.rollback.assert_not_called()
    assert session.new == {user}


def test_unloaded_evidence_status_fails_closed_without_lazy_loading():
    with Session() as session:
        evidence = FieldEvidence(id=3, competition_id=7)
        make_transient_to_detached(evidence)
        session.add(evidence)
        evidence.review_state = "candidate"
        with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
            writes.guard_canonical_entry(session)


@pytest.mark.parametrize("state", ["candidate", "selected"])
def test_selected_evidence_mutation_is_canonical(state):
    with Session() as session:
        evidence = FieldEvidence(id=3, competition_id=7, review_state="selected")
        make_transient_to_detached(evidence)
        session.add(evidence)
        evidence.review_state = state
        evidence.observed_value = {"title": "Unscoped"}
        with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
            writes.guard_canonical_entry(session)


def test_wrong_competition_evidence_rejected_before_query_or_changes(write_setup, monkeypatch):
    monkeypatch.setattr("app.review.service.require_coordination", lambda *a: None)
    session, competition = write_setup
    evidence = FieldEvidence(
        id=3, competition_id=8, field_name="title", field_key="",
        observed_value={"title": "Foreign"}, review_state="candidate",
    )
    with pytest.raises(writes.CanonicalMutationError, match="does not belong"):
        with writes.canonical_write(session, 7, expected_revision=4):
            session.reset_mock()
            _apply_accepted_evidence(session, evidence, competition, None)
    session.scalar.assert_not_called()
    session.scalars.assert_not_called()
    session.flush.assert_not_called()
    assert competition.title is None and competition.revision == 4
    assert evidence.review_state == "candidate" and evidence.reviewed_at is None


def test_caller_managed_approval_failure_does_not_rollback_outer(write_setup, monkeypatch):
    from app.submissions import service

    session, _ = write_setup
    monkeypatch.setattr(service, "require_coordination", lambda *a: None)
    monkeypatch.setattr(service, "_admin_reviewer", lambda *_: object())
    monkeypatch.setattr(service, "_locked_submission", MagicMock(side_effect=RuntimeError("fail")))
    with pytest.raises(RuntimeError, match="fail"):
        service.approve_submission(
            session, submission_id=2, reviewer=None, existing_competition_id=7,
            expected_revision=4, commit=False,
        )
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_resolve_a_then_change_b_cannot_commit():
    with Session() as session:
        a = Competition(id=1, title="original", revision=0)
        b = Competition(id=2, title="original", revision=0)
        for value in (a, b):
            make_transient_to_detached(value)
            session.add(value)
        a.title = "bad"
        with pytest.raises(writes.CanonicalMutationError):
            writes.guard_canonical_entry(session)
        a.title = "original"
        writes.guard_canonical_entry(session)
        b.title = "bad"
        with pytest.raises(writes.CanonicalMutationError, match="remain pending"):
            session.commit()
        assert b.revision == 0 and b in session.dirty


def test_explicit_restoration_allows_session_reuse_without_database():
    with Session() as session:
        # A pending new object can be explicitly restored by the caller expunging it.
        value = Competition(id=1, title="unscoped")
        session.add(value)
        with pytest.raises(writes.CanonicalMutationError):
            writes.guard_canonical_entry(session)
        session.expunge(value)
        session.commit()  # Real Session commit, empty unit of work, no bind or SQL.
        session.begin()
        writes.guard_canonical_entry(session)
        session.commit()


@pytest.mark.parametrize("published,state", [(False, "candidate"), (True, "selected")])
def test_existing_provenance_fails_closed_even_with_loaded_association(published, state):
    from sqlalchemy.orm.attributes import set_committed_value

    from app.models import CompetitionSource

    with Session() as session:
        competition = Competition(id=1, is_published=published,
                                  publication_state="published" if published else "unpublished")
        source = CompetitionSource(id=2, competition_id=1, source_url="https://example.org/old")
        evidence = FieldEvidence(id=3, competition_id=1, source_id=2, review_state=state)
        for value in (competition, source, evidence):
            make_transient_to_detached(value)
            session.add(value)
        set_committed_value(source, "competition", competition)
        set_committed_value(source, "evidence", [evidence])
        source.source_url = "https://example.org/new"
        with pytest.raises(writes.CanonicalMutationError):
            writes.guard_canonical_entry(session)
        with pytest.raises(writes.CanonicalMutationError):
            session.commit()


@pytest.fixture
def real_event_context(monkeypatch):
    from sqlalchemy import event, inspect
    from sqlalchemy.orm.attributes import set_committed_value

    monkeypatch.setattr(writes, "require_coordination", lambda *a: None)

    class OfflineSession(Session):
        def scalar(self, statement, **kwargs):
            return self.target  # SELECT stand-in; actual session/savepoint/events.

    with OfflineSession() as session:
        a = Competition(id=1, title="old", description="description", revision=0,
                        assessment_revision=0, publication_state="published", is_published=True)
        b = Competition(id=2, title="other", revision=0, assessment_revision=0)
        for value in (a, b):
            make_transient_to_detached(value)
            session.add(value)
        session.target = a
        flushed = []

        def consume_validated_changes(s, context, instances):
            from app.models import DuplicateAssessmentChange

            # AFTER security listener: in-memory SQL substitute, not persistence proof.
            for value in list(s.new):
                if isinstance(value, DuplicateAssessmentChange):
                    flushed.append((value.competition_id, "assessment_change", value.new_version))
                    s.expunge(value)
            for value in list(s.dirty):
                for key, attr in inspect(value).attrs.items():
                    if attr.history.has_changes():
                        flushed.append((value.id, key, getattr(value, key)))
                        set_committed_value(value, key, getattr(value, key))
                # Test-only substitute for ORM post-SQL history cleanup.
                inspect(value)._commit_all(inspect(value).dict, s.identity_map)

        event.listen(session, "before_flush", consume_validated_changes)
        yield session, a, b, flushed


@pytest.mark.parametrize("restore", [False, True])
def test_real_events_authorized_helper_and_recovery(real_event_context, restore):
    session, a, _, flushed = real_event_context
    if restore:
        a.title = "unscoped"
        with pytest.raises(writes.CanonicalMutationError):
            writes.guard_canonical_entry(session)
        a.title = "old"
    with writes.canonical_write(session, 1, expected_revision=0):
        _apply_canonical_value(
            a, FieldEvidence(field_name="title", observed_value={"title": "new"})
        )
    assert a.revision == 1 and a.title == "new"
    assert (1, "title", "new") in flushed
    assert sum(key == "revision" for _, key, _ in flushed) == 1


@pytest.mark.parametrize("edit", ["same", "different", "other_competition"])
def test_real_events_reject_direct_edits_after_helper(real_event_context, edit):
    session, a, b, flushed = real_event_context
    with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
        with writes.canonical_write(session, 1, expected_revision=0):
            _apply_canonical_value(
                a, FieldEvidence(field_name="title", observed_value={"title": "new"})
            )
            if edit == "same":
                a.title = "unauthorized"
            elif edit == "different":
                a.description = "unauthorized"
            else:
                b.title = "unauthorized"
            session.flush()
    assert flushed == []
    session.rollback()
    assert not session.in_transaction()


@pytest.mark.parametrize("unexpected", [False, True])
def test_approval_between_helpers_has_no_write_permission(
    real_event_context, monkeypatch, unexpected
):
    from types import SimpleNamespace

    from app.submissions import service

    session, competition, _, flushed = real_event_context
    submission = SimpleNamespace(id=9, status="under_review", official_url="https://example.org")
    reviewer = SimpleNamespace(id=1)
    monkeypatch.setattr(service, "require_coordination", lambda *_: None)
    monkeypatch.setattr(service, "enroll_session", lambda *_: None)
    monkeypatch.setattr(service, "_admin_reviewer", lambda *_: reviewer)
    monkeypatch.setattr(service, "_locked_submission", lambda *_: submission)
    monkeypatch.setattr(service, "_validate_approval_snapshot", lambda *_: ([], []))
    monkeypatch.setattr(service, "_approval_evidence_specs", lambda *_: [])
    monkeypatch.setattr(service, "_validate_approval_evidence_specs", lambda *_: None)
    monkeypatch.setattr(service, "_validate_existing_competition_sources", lambda *_: None)
    monkeypatch.setattr(session, "add", lambda *_: None)  # Substitute storage of new source.
    monkeypatch.setattr(session, "scalars", lambda *_: MagicMock(all=lambda: [SimpleNamespace(
        source_kind="organizer", organizer_submission_id=9)]))

    def record(*args, **kwargs):
        if unexpected:
            competition.description = "outside publication"

    monkeypatch.setattr(service, "_record_approval_event", record)
    competition.publication_state = "unpublished"
    competition.is_published = False
    session.flush()  # Fixture setup, before approval.
    flushed.clear()

    def approve():
        return service.approve_submission(session, submission_id=9, reviewer=reviewer,
            existing_competition_id=1, existing_organizer_id=1, expected_revision=0, commit=False)

    if unexpected:
        with pytest.raises(service.SubmissionStateConflictError, match="unscoped"):
            approve()
        assert not flushed
        session.rollback()
    else:
        approve()
        assert competition.publication_state == "published" and competition.revision == 1
        assert sum(key == "revision" for _, key, _ in flushed) == 1


@pytest.mark.parametrize("internal_flush", [False, True])
def test_declared_helpers_preserve_internal_flush_authorization(real_event_context, internal_flush):
    session, a, _, flushed = real_event_context
    with writes.canonical_write(session, 1, expected_revision=0):
        writes.write_canonical_fields(a, {"title": "first"})
        if internal_flush:
            session.flush()
        writes.write_canonical_fields(a, {"description": "second"})
        session.flush()
    assert a.revision == 1
    assert (1, "title", "first") in flushed
    assert (1, "description", "second") in flushed
    assert sum(key == "revision" for _, key, _ in flushed) == 1
    assert session.in_transaction()
    session.rollback()
    assert not session.in_transaction()


def test_helper_cannot_adopt_another_pending_write(real_event_context):
    session, a, _, flushed = real_event_context
    with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
        with writes.canonical_write(session, 1, expected_revision=0):
            a.description = "not declared"
            writes.write_canonical_fields(a, {"title": "legitimate"})
    assert not flushed
    session.rollback()


@pytest.mark.parametrize("other_object", [False, True])
def test_injected_mutation_during_exact_assignment_rejected(real_event_context, other_object):
    from sqlalchemy import event

    session, a, b, flushed = real_event_context

    def inject(target, value, oldvalue, initiator):
        if target is a and value == "legitimate":
            if other_object:
                b.title = "injected"
            else:
                a.description = "injected"

    event.listen(Competition.title, "set", inject)
    try:
        with pytest.raises(writes.CanonicalMutationError):
            with writes.canonical_write(session, 1, expected_revision=0):
                writes.write_canonical_fields(a, {"title": "legitimate"})
                session.flush()
        assert not flushed
        session.rollback()
    finally:
        event.remove(Competition.title, "set", inject)


@pytest.mark.parametrize("inject", [False, True])
def test_category_removal_declares_exact_rows(real_event_context, monkeypatch, inject):
    from uuid import uuid4

    from sqlalchemy import event

    from app.auth.models import User
    from app.models import Category, CompetitionCategory, EvidenceReviewEvent
    from app.review.service import unassign_category

    monkeypatch.setattr("app.review.service.require_coordination", lambda *_: None)
    monkeypatch.setattr("app.review.service.enroll_session", lambda *_: None)
    session, a, b, flushed = real_event_context
    category = Category(id=10, slug="science")
    link = CompetitionCategory(competition_id=1, category_id=10, is_primary=False)
    evidence = FieldEvidence(id=30, competition_id=1, field_name="category",
                             field_key="science", review_state="selected", reviewed_at=None)
    reviewer = User(id=uuid4(), is_active=True)
    for value in (link, evidence):
        make_transient_to_detached(value)
        session.add(value)

    def scalar(statement, **kwargs):
        model = statement.column_descriptions[0]["entity"]
        return {Competition: a, Category: category, CompetitionCategory: link,
                User: reviewer}[model]

    monkeypatch.setattr(session, "scalar", scalar)
    monkeypatch.setattr(session, "scalars", lambda *_: MagicMock(all=lambda: [evidence]))
    original_add = session.add

    def add(value, **kwargs):
        if isinstance(value, EvidenceReviewEvent):
            if inject:
                b.title = "unrelated"
            return  # SQL-free stand-in for audit record insertion only.
        original_add(value, **kwargs)

    monkeypatch.setattr(session, "add", add)
    deleted = []

    def consume_deletes(s, context, instances):
        # Runs after the real security listener. No database connection.
        for value in list(s.deleted):
            deleted.append(value)
            s.expunge(value)

    event.listen(session, "before_flush", consume_deletes)
    if inject:
        with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
            unassign_category(session, 1, "science", reviewer=reviewer, expected_revision=0)
        assert not flushed and not deleted
        session.rollback()
    else:
        unassign_category(session, 1, "science", reviewer=reviewer, expected_revision=0)
        assert deleted == [link]
        assert evidence.review_state == "superseded"
        assert {key for row, key, _ in flushed if row == 30} == {"review_state", "reviewed_at"}
        assert a.revision == 1 and b.title == "other"
        assert session.in_transaction()
        session.rollback()


def test_real_session_stale_revision_and_scope_cleanup(real_event_context):
    session, a, _, flushed = real_event_context
    with pytest.raises(writes.CanonicalMutationError, match="stale"):
        with writes.canonical_write(session, 1, expected_revision=9):
            pytest.fail("stale context entered")
    assert session.in_transaction() and not flushed
    assert writes._active.get() is None and writes._approved.get() is None
    with writes.canonical_write(session, 1, expected_revision=0):
        writes.write_canonical_fields(a, {"title": "valid"})
    assert a.revision == 1
    session.rollback()
    assert writes._active.get() is None and writes._approved.get() is None


def test_candidate_histories_cannot_be_adopted_by_selection(real_event_context):
    session, _, _, flushed = real_event_context
    evidence = FieldEvidence(id=40, competition_id=1, review_state="candidate",
                             observed_value={"title": "original"})
    make_transient_to_detached(evidence)
    session.add(evidence)
    with pytest.raises(writes.CanonicalMutationError, match="unexpected canonical field"):
        with writes.canonical_write(session, 1, expected_revision=0):
            evidence.observed_value = {"title": "unreviewed"}
            writes.write_canonical_fields(evidence, {"review_state": "selected"})
    assert not flushed
    session.rollback()


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("injection", [None, "other", "field", "initial_value"])
def test_new_approval_initial_insert_is_explicit(
    real_event_context, monkeypatch, restore, injection
):
    from types import SimpleNamespace

    from sqlalchemy import event

    from app.submissions import service

    monkeypatch.setattr(service, "require_coordination", lambda *a: None)
    session, a, b, flushed = real_event_context
    if restore:
        a.title = "rejected"
        with pytest.raises(writes.CanonicalMutationError):
            writes.guard_canonical_entry(session)
        a.title = "old"
        writes.guard_canonical_entry(session)
        assert session.info[writes._BLOCKED]
    submission = SimpleNamespace(id=9, status="under_review", official_url="https://example.org")
    reviewer = SimpleNamespace(id=1)
    monkeypatch.setattr(service, "require_coordination", lambda *_: None)
    monkeypatch.setattr(service, "enroll_session", lambda *_: None)
    monkeypatch.setattr(service, "_admin_reviewer", lambda *_: reviewer)
    monkeypatch.setattr(service, "_locked_submission", lambda *_: submission)
    monkeypatch.setattr(service, "_validate_approval_snapshot", lambda *_: ([], []))
    monkeypatch.setattr(service, "_approval_evidence_specs", lambda *_: [])
    monkeypatch.setattr(service, "_validate_approval_evidence_specs", lambda *_: None)
    monkeypatch.setattr(service, "_record_approval_event", lambda *a, **k: None)
    monkeypatch.setattr(session, "scalars", lambda *_: MagicMock(all=lambda: [SimpleNamespace(
        source_kind="organizer", organizer_submission_id=9)]))
    original_add = session.add

    def add(value, **kwargs):
        if isinstance(value, Competition):
            original_add(value, **kwargs)
        # SQL-free stand-in for ancillary source/audit insertion, not canonical writes.

    monkeypatch.setattr(session, "add", add)
    inserted = []

    def consume_insert(s, context, instances):
        # After the actual security listener; stand in for INSERT/RETURNING only.
        for value in list(s.new):
            assert isinstance(value, Competition)
            inserted.append((value, value.revision, value.publication_state, value.is_published))
            s.expunge(value)
            value.id = 50
            value.assessment_revision = 0
            make_transient_to_detached(value)
            original_add(value)
            s.target = value

    event.listen(session, "before_flush", consume_insert)
    original_flush = session.flush

    def flush(*args, **kwargs):
        initial = writes._initial_insert.get()
        if initial is not None:
            if injection == "other":
                b.title = "unrelated"
            elif injection == "field":
                initial[1].title = "undeclared"
            elif injection == "initial_value":
                initial[1].revision = 12
        return original_flush(*args, **kwargs)

    monkeypatch.setattr(session, "flush", flush)
    outer = session.get_transaction()

    def approve():
        return service.approve_submission(session, submission_id=9, reviewer=reviewer,
                                          existing_organizer_id=1, commit=False)

    if injection is not None:
        with pytest.raises(service.SubmissionStateConflictError, match="unscoped"):
            approve()
        assert not inserted and not flushed
        assert session.get_transaction() is outer
        assert writes._initial_insert.get() is None
        assert writes._active.get() is None
        session.rollback()
    else:
        result, competition = approve()
        assert result is submission and submission.status == "approved"
        assert inserted == [(competition, 0, "unpublished", False)]
        assert competition.revision == 1 and competition.is_published
        assert sum(key == "revision" for _, key, _ in flushed) == 1
        assert session.get_transaction() is outer
        assert writes._initial_insert.get() is None
        if restore:
            assert session.info[writes._BLOCKED]
            b.title = "still forbidden after recovery"
            with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
                session.commit()
            assert session.get_transaction() is outer
        session.rollback()


def test_initial_insert_failure_preserves_exception_and_blocks_later_flush(monkeypatch):
    from sqlalchemy import event

    monkeypatch.setattr(writes, "require_coordination", lambda *a: None)

    class InsertionFailure(Exception):
        pass

    with Session() as session:
        session.begin()
        with session.begin_nested():

            def fail_before_sql(s, context, instances):
                raise InsertionFailure("offline insertion failure")

            event.listen(session, "before_flush", fail_before_sql)
            with pytest.raises(InsertionFailure, match="offline insertion failure"):
                writes.insert_unpublished_competition(session)
            assert writes._initial_insert.get() is None
            assert session.info[writes._BLOCKED]
            assert len(session.new) == 1  # Caller state is not silently discarded.
            event.remove(session, "before_flush", fail_before_sql)
            with pytest.raises(writes.CanonicalMutationError, match="unscoped"):
                session.flush()
            session.expunge(next(iter(session.new)))  # Explicit caller resolution.
        assert session.in_transaction()
        session.rollback()
        assert writes._BLOCKED not in session.info


def test_initial_insert_requires_savepoint_and_rejects_nested_context(real_event_context):
    session, _, _, flushed = real_event_context
    with pytest.raises(writes.CanonicalMutationError, match="savepoint"):
        writes.insert_unpublished_competition(session)
    with writes.canonical_write(session, 1, expected_revision=0):
        with pytest.raises(writes.CanonicalMutationError, match="nested"):
            writes.insert_unpublished_competition(session)
    assert not session.new
    assert all(key == "revision" for _, key, _ in flushed)
