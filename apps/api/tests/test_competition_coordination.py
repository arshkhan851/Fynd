"""Offline boundary tests. PostgreSQL guarantees live in the companion PG suite."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.competition_coordination import (
    CoordinationError,
    Failure,
    begin_connection,
    enroll_session,
    require_coordination,
)


@pytest.fixture
def local_engine():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    yield engine
    engine.dispose()


@pytest.mark.parametrize("timeout", [0, -1, 5001, True, None, "100"])
def test_invalid_timeout_does_not_begin_work(local_engine, timeout):
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError, match=Failure.INVALID_TIMEOUT):
            enroll_session(session, timeout_ms=timeout)
        assert not session.in_transaction()


def test_late_session_enrollment_preserves_caller_work_and_blocks_commit(local_engine):
    with Session(local_engine) as session:
        session.execute(text("CREATE TABLE probe (id integer)"))
        session.commit()
        session.execute(text("INSERT INTO probe VALUES (1)"))
        root = session.get_transaction()
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            enroll_session(session)
        assert session.get_transaction() is root and root.is_active
        assert session.scalar(text("SELECT count(*) FROM probe")) == 1
        with pytest.raises(CoordinationError):
            session.commit()
        assert root.is_active
        session.rollback()
        assert session.scalar(text("SELECT count(*) FROM probe")) == 0
        # Ordinary uncoordinated transactions are unaffected after explicit rollback.
        session.commit()


def test_late_external_transaction_is_not_rolled_back(local_engine):
    with local_engine.connect() as connection:
        root = connection.begin()
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            begin_connection(connection)
        assert connection.get_transaction() is root and root.is_active
        root.rollback()


def test_unsupported_database_poison_requires_explicit_session_rollback(local_engine):
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            enroll_session(session)
        root = session.get_transaction()
        assert root is not None and root.is_active
        with pytest.raises(CoordinationError):
            session.commit()
        assert root.is_active
        session.rollback()
        assert not session.in_transaction()


def test_external_acquisition_failure_exposes_handle_for_owner_rollback(local_engine):
    with local_engine.connect() as connection:
        with pytest.raises(CoordinationError) as failure:
            begin_connection(connection)
        handle = failure.value.transaction
        assert handle.root.is_active
        with pytest.raises(CoordinationError):
            handle.commit()
        assert handle.root.is_active
        handle.rollback()
        assert not connection.in_transaction()


def test_unenrolled_require_does_not_start_transaction(local_engine):
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            require_coordination(session)
        assert not session.in_transaction()


def test_error_messages_accept_only_fixed_categories():
    with pytest.raises(TypeError, match="fixed coordination category"):
        CoordinationError("arbitrary sensitive text")
    assert str(CoordinationError(Failure.TIMEOUT)) == "coordination_timeout"


def test_persistence_does_not_swallow_coordination_failure(monkeypatch):
    from app.discovery import persistence
    from app.discovery.candidates import DiscoveryCandidate

    source = SimpleNamespace(id="fixture", publisher_name="Fixture", source_kind="aggregator",
                             access={"allowed_hosts": ["example.test"]}, use={"fields": ["title"]})
    monkeypatch.setattr(persistence, "authorize_source_operation", lambda *a, **kw: source)
    monkeypatch.setattr(persistence, "require_coordination", lambda *a: None)
    calls = []
    failure = CoordinationError(Failure.TIMEOUT)

    def fail(*args):
        calls.append(args)
        raise failure

    monkeypatch.setattr(persistence, "_acquire_source_url_lock", fail)
    session = MagicMock(spec=Session)
    session.get_bind.return_value.dialect.name = "postgresql"
    session.in_transaction.return_value = True
    candidates = [DiscoveryCandidate("Event", f"https://example.test/{i}", "Fixture")
                  for i in (1, 2)]
    with pytest.raises(CoordinationError) as raised:
        persistence.persist_candidates(session, candidates, {"example.test"},
                                       registry_source_id="fixture")
    assert raised.value is failure
    assert len(calls) == 1
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_source_executor_does_not_swallow_coordination_failure(local_engine, monkeypatch):
    from app.discovery import execution

    calls = []
    failure = CoordinationError(Failure.DEADLOCK)

    def fail(*args, **kwargs):
        calls.append(args)
        raise failure

    monkeypatch.setattr(execution, "_persist_source", fail)
    monkeypatch.setattr(execution, "enroll_session", lambda *a: None)
    prepared = [(SimpleNamespace(id=i, homepage_url="https://example.test"), None, [])
                for i in ("first", "second")]
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError) as raised:
            execution._persist_prepared_sources(session, prepared)
        assert raised.value is failure
        assert len(calls) == 1
        assert session.in_transaction()
        session.rollback()


def test_source_executor_does_not_swallow_prepare_coordination_failure(local_engine, monkeypatch):
    from app.discovery import execution

    source = SimpleNamespace(id="first", homepage_url="https://example.test")
    monkeypatch.setattr(execution, "_resolve_authorized_source", lambda *a: (source, None))
    failure = CoordinationError(Failure.TIMEOUT)
    monkeypatch.setattr(
        execution,
        "_prepare_source",
        lambda *a, **kw: (_ for _ in ()).throw(failure),
    )
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError) as raised:
            execution.execute_selected_sources(session, ["first"], ollama_client=None)
        assert raised.value is failure
        assert not session.in_transaction()


def test_enroll_failure_preserves_original_category(local_engine):
    with Session(local_engine) as session:
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            enroll_session(session)
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            require_coordination(session)
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            session.commit()
        session.rollback()


def test_enroll_unexpected_exception_marks_rollback_required(local_engine, monkeypatch):
    from app.competition_coordination import CoordinatedTransaction

    def boom(self, timeout_ms):
        raise RuntimeError("unexpected acquisition error")

    monkeypatch.setattr(CoordinatedTransaction, "_acquire", boom)
    with Session(local_engine) as session:
        with pytest.raises(RuntimeError, match="unexpected acquisition error"):
            enroll_session(session)
        with pytest.raises(CoordinationError, match=Failure.ROLLBACK_REQUIRED):
            require_coordination(session)
        with pytest.raises(CoordinationError, match=Failure.ROLLBACK_REQUIRED):
            session.commit()
        session.rollback()


def test_reject_session_preserves_first_failure_category(local_engine):
    from app.competition_coordination import _reject_session

    with Session(local_engine) as session:
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            enroll_session(session)
        with pytest.raises(CoordinationError, match=Failure.INVALID_TRANSACTION):
            _reject_session(session, Failure.INVALID_TRANSACTION)
        with pytest.raises(CoordinationError, match=Failure.UNSUPPORTED_DATABASE):
            require_coordination(session)
        session.rollback()


def test_external_rollback_rejects_after_ended(local_engine):
    with local_engine.connect() as connection:
        with pytest.raises(CoordinationError) as failure:
            begin_connection(connection)
        handle = failure.value.transaction
        handle.rollback()
        with pytest.raises(CoordinationError, match=Failure.INVALID_TRANSACTION):
            handle.rollback()
    with local_engine.connect() as connection:
        with pytest.raises(CoordinationError) as failure:
            begin_connection(connection)
        handle = failure.value.transaction
        handle._ended = True
        with pytest.raises(CoordinationError, match=Failure.INVALID_TRANSACTION):
            handle.rollback()
        assert handle.root.is_active
        handle.root.rollback()


def test_verify_preserves_ownership_lost_category(local_engine):
    with local_engine.connect() as connection:
        with pytest.raises(CoordinationError) as failure:
            begin_connection(connection)
        handle = failure.value.transaction
        handle._failure = None
        handle._acquired = False
        with pytest.raises(CoordinationError, match=Failure.OWNERSHIP_LOST):
            handle.verify()
        assert handle._failure is Failure.OWNERSHIP_LOST
        handle.rollback()


def test_poisoned_autoflush_session_rejects_before_flush(local_engine):
    from sqlalchemy import Column, Integer, String, event
    from sqlalchemy.orm import DeclarativeBase

    class Base(DeclarativeBase):
        pass

    class Probe(Base):
        __tablename__ = "autoflush_probe"
        id = Column(Integer, primary_key=True)
        name = Column(String, nullable=False)

    Base.metadata.create_all(local_engine)
    sql_log = []

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        sql_log.append(statement)

    event.listen(local_engine, "before_cursor_execute", record_sql)
    try:
        with Session(local_engine, autoflush=True) as session:
            session.add(Probe(id=1, name="initial"))
            session.commit()
            item = session.get(Probe, 1)
            with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
                enroll_session(session)
            item.name = "mutated"
            sql_log.clear()
            with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
                session.commit()
            assert not any("UPDATE" in stmt.upper() for stmt in sql_log)
            session.rollback()
            assert session.get(Probe, 1).name == "initial"
    finally:
        event.remove(local_engine, "before_cursor_execute", record_sql)


def test_persistence_preserves_candidate_local_savepoint_isolation(monkeypatch):
    from contextlib import contextmanager

    from app.discovery import persistence
    from app.discovery.candidates import DiscoveryCandidate

    source = SimpleNamespace(
        id="fixture",
        publisher_name="Fixture",
        source_kind="aggregator",
        access={"allowed_hosts": ["example.test"]},
        use={"fields": ["title"]},
    )
    monkeypatch.setattr(persistence, "authorize_source_operation", lambda *a, **kw: source)
    monkeypatch.setattr(persistence, "require_coordination", lambda *a: None)
    monkeypatch.setattr(persistence, "_acquire_source_url_lock", lambda *a: None)
    nested_events = []
    attempt = 0

    session = MagicMock(spec=Session)
    session.get_bind.return_value.dialect.name = "postgresql"
    session.in_transaction.return_value = True

    @contextmanager
    def begin_nested():
        nonlocal attempt
        attempt += 1
        current = attempt
        nested_events.append(f"enter_{current}")
        try:
            yield
        except Exception:
            nested_events.append(f"rollback_{current}")
            raise
        else:
            nested_events.append(f"release_{current}")

    session.begin_nested.side_effect = begin_nested
    scalars_calls = 0

    def scalars_side_effect(*args, **kwargs):
        nonlocal scalars_calls
        scalars_calls += 1
        if scalars_calls == 1:
            raise ValueError("candidate-local failure")
        result = MagicMock()
        result.all.return_value = []
        return result

    session.scalars.side_effect = scalars_side_effect
    session.scalar.return_value = SimpleNamespace(id=7)
    candidates = [
        DiscoveryCandidate("Event 1", "https://example.test/1", "Fixture"),
        DiscoveryCandidate("Event 2", "https://example.test/2", "Fixture"),
    ]
    summary = persistence.persist_candidates(
        session, candidates, {"example.test"}, registry_source_id="fixture"
    )
    assert summary.failed == 1
    assert summary.discovered == 1
    assert nested_events == ["enter_1", "rollback_1", "enter_2", "release_2"]
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_all_participating_writers_reject_unregistered_active_transaction(
    local_engine, monkeypatch
):
    from uuid import uuid4

    from app import competition_mutations as writes
    from app.auth.models import User
    from app.competition_changes import service as change_service
    from app.competition_changes.schemas import AdminChangeRequest
    from app.discovery import execution
    from app.review import discovery_lifecycle, duplicates
    from app.review import service as review_service
    from app.submissions import service as submission_service

    user = User(id=uuid4(), email="admin@example.test", is_active=True, is_admin=True)
    payload = AdminChangeRequest.model_validate(
        {
            "schema_version": 1,
            "action": "correct",
            "base_revision": 0,
            "reason": "test",
            "changes": {"fields": [{"op": "set", "field": "title", "value": "Updated"}]},
        }
    )
    discovery_payload = discovery_lifecycle.DiscoveryDecision(
        action="approve", expected_revision=0, reason="Reviewed"
    )

    calls = [
        lambda s: execution._persist_prepared_sources(
            s, [(SimpleNamespace(id="fixture", homepage_url="https://example.test"), None, [])]
        ),
        lambda s: review_service.accept_evidence(s, 1, reviewer=user, expected_revision=0),
        lambda s: review_service.reject_evidence(s, 1, reviewer=user),
        lambda s: review_service.create_category_proposal(s, 1, "ai", 1),
        lambda s: review_service.unassign_category(s, 1, "ai", reviewer=user, expected_revision=0),
        lambda s: review_service.accept_submission_evidence(
            s,
            1,
            submission_id=1,
            source_id=1,
            competition_id=1,
            validated_evidence_specs={},
            reviewer=user,
        ),
        lambda s: submission_service.approve_submission(
            s, submission_id=1, reviewer=user, commit=False
        ),
        lambda s: change_service.create_request(s, 1, user, payload),
        lambda s: change_service.decide(s, uuid4(), user, "start-review", reason="test"),
        lambda s: duplicates.decide(
            s,
            a_id=1,
            b_id=2,
            admin=user,
            action="confirmed_distinct",
            reason="distinct",
            expected_a=0,
            expected_b=0,
        ),
        lambda s: duplicates.reverse(
            s,
            event_id=uuid4(),
            admin=user,
            reason="reverse",
            expected_a=1,
            expected_b=1,
            impact_token="dup-reversal-impact-v1:test",
        ),
        lambda s: discovery_lifecycle.apply(s, 1, user, discovery_payload),
        lambda s: writes.canonical_write(s, 1, expected_revision=0).__enter__(),
        lambda s: writes.canonical_write_pair(
            s, (1, 2), expected_revisions={1: 0, 2: 0}, operation="confirm_distinct"
        ).__enter__(),
    ]
    for call in calls:
        with Session(local_engine) as session:
            session.execute(text("SELECT 1"))
            root = session.get_transaction()
            with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
                call(session)
            assert session.get_transaction() is root and root.is_active
            session.rollback()


def test_approve_submission_propagates_coordination_error_without_outer_rollback(monkeypatch):
    from uuid import uuid4

    from app.auth.models import User
    from app.submissions import service as submission_service

    session = MagicMock(spec=Session)
    session.in_transaction.return_value = True
    session.new = session.dirty = session.deleted = set()
    failure = CoordinationError(Failure.OWNERSHIP_LOST)
    monkeypatch.setattr(submission_service, "require_coordination", lambda *a: None)
    monkeypatch.setattr(
        submission_service,
        "_admin_reviewer",
        lambda *a: (_ for _ in ()).throw(failure),
    )
    with pytest.raises(CoordinationError) as raised:
        submission_service.approve_submission(
            session,
            submission_id=1,
            reviewer=User(id=uuid4(), is_active=True, is_admin=True),
            commit=False,
        )
    assert raised.value is failure
    session.commit.assert_not_called()
    session.rollback.assert_not_called()


def test_read_only_admin_routes_do_not_invoke_coordinated_db():
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from app.auth.dependencies import get_current_user, require_duplicate_review_admin
    from app.auth.models import User
    from app.database import get_coordinated_db, get_db, get_duplicate_review_db
    from app.main import app

    admin = User(id=uuid4(), email="r@e.test", is_active=True, is_admin=True)
    session = MagicMock(spec=Session)
    session.scalars.return_value.all.return_value = []
    session.scalar.return_value = 0

    def forbid_coordinated():
        raise AssertionError("read-only route acquired coordinated DB")

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_duplicate_review_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[require_duplicate_review_admin] = lambda: admin
    app.dependency_overrides[get_coordinated_db] = forbid_coordinated
    try:
        with TestClient(app) as client:
            for path in (
                "/api/v1/admin/evidence",
                "/api/v1/admin/evidence/competitions",
                "/api/v1/admin/duplicates",
                "/api/v1/admin/competition-changes",
                "/api/v1/competition-changes/managed",
                "/api/v1/competition-changes/me",
                "/api/v1/admin/submissions",
            ):
                assert client.get(path).status_code == 200, path
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
