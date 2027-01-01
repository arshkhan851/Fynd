"""Real PostgreSQL coordination tests; conftest verifies the isolated DB first.

No module-level application database import, fallback target, or service startup.
Direct external commits appear ONLY in the explicitly unsupported-path test.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, sleep

import pytest
from integration_database_guard import finish_persistence_worker
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import Session

from app.competition_coordination import (
    GATE_NAMESPACE,
    GATE_RESOURCE,
    CoordinationError,
    Failure,
    begin_connection,
    enroll_session,
    require_coordination,
)
from app.postgres_test_safety import bound_test_engine

pytestmark = pytest.mark.integration


@pytest.fixture
def pg_engine():
    # pytest_runtest_setup in conftest completes identity verification first.
    from app.database import engine

    return engine


def available(engine):
    with engine.connect() as observer:
        return observer.execute(text("SELECT pg_try_advisory_xact_lock(:a, :b)"),
                                {"a": GATE_NAMESPACE, "b": GATE_RESOURCE}).scalar_one()


def test_precommit_check_survives_joined_session_close_and_savepoint_rollback(pg_engine):
    calls = []
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        with handle.session() as session:
            handle.add_precommit_check(lambda: calls.append("physical-root"))
            with session.begin_nested() as savepoint:
                session.execute(text("SELECT 1"))
                savepoint.rollback()
            session.commit()
        assert calls == []
        assert handle.root.is_active and not available(pg_engine)
        handle.commit()
        assert calls == ["physical-root"]
        replacement = begin_connection(connection)
        replacement.commit()
        assert calls == ["physical-root"]
    assert available(pg_engine)


@pytest.mark.parametrize("external", [False, True])
def test_expired_authorization_blocks_physical_commit_until_owner_rollback(pg_engine, external):
    with pg_engine.connect() as connection, Session(pg_engine) as session:
        handle = begin_connection(connection) if external else enroll_session(session)
        handle.require_authorization_until(datetime.now(UTC) - timedelta(seconds=1))
        owner = handle if external else session
        with pytest.raises(CoordinationError, match=Failure.AUTHORIZATION_EXPIRED):
            owner.commit()
        assert handle.root.is_active and not available(pg_engine)
        owner.rollback()
    assert available(pg_engine)


def test_root_preconditions_do_not_run_on_candidate_savepoint_commit(pg_engine):
    calls = []
    with Session(pg_engine) as session:
        handle = enroll_session(session)
        handle.add_precommit_check(lambda: calls.append("checked"))
        with session.begin_nested():
            session.execute(text("SELECT 1"))
        assert calls == []
        session.commit()
        assert calls == ["checked"]


def test_duplicate_read_snapshot_is_ungated_readonly_and_pool_settings_reset(pg_engine):
    from sqlalchemy.exc import DBAPIError

    from app.duplicate_detection.read_session import duplicate_read_session

    with Session(pg_engine) as writer:
        enroll_session(writer)
        with duplicate_read_session(pg_engine) as reader:
            assert reader.scalar(text("SHOW transaction_isolation")) == "repeatable read"
            assert reader.scalar(text("SHOW transaction_read_only")) == "on"
            assert not available(pg_engine)  # Reader has not needed the writer's gate.
            with pytest.raises(DBAPIError) as failure:
                reader.execute(text("DELETE FROM duplicate_candidates WHERE false"))
            assert failure.value.orig.sqlstate == "25006"
        writer.rollback()
    with pg_engine.connect() as ordinary:
        assert ordinary.scalar(text("SHOW transaction_isolation")) == "read committed"
        assert ordinary.scalar(text("SHOW transaction_read_only")) == "off"


def test_duplicate_read_snapshot_does_not_observe_concurrent_committed_insert(pg_engine):
    from uuid import uuid4

    from app.duplicate_detection.read_session import duplicate_read_session

    # A separately committed probe is isolated to this guarded disposable database.
    name = "duplicate_snapshot_" + uuid4().hex
    with pg_engine.begin() as setup:
        setup.execute(text(f"CREATE TABLE {name} (id integer PRIMARY KEY)"))
    try:
        with duplicate_read_session(pg_engine) as reader:
            assert reader.scalar(text(f"SELECT count(*) FROM {name}")) == 0
            with pg_engine.begin() as writer:
                writer.execute(text(f"INSERT INTO {name} VALUES (1)"))
            assert reader.scalar(text(f"SELECT count(*) FROM {name}")) == 0
        with duplicate_read_session(pg_engine) as reader:
            assert reader.scalar(text(f"SELECT count(*) FROM {name}")) == 1
    finally:
        with pg_engine.begin() as cleanup:
            cleanup.execute(text(f"DROP TABLE {name}"))


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_session_enrollment_reuse_and_root_release(pg_engine, finish):
    with Session(pg_engine) as session:
        handle = enroll_session(session)
        assert enroll_session(session) is handle
        assert require_coordination(session) is handle
        assert not available(pg_engine)
        getattr(session, finish)()
        assert available(pg_engine)
        with pytest.raises(CoordinationError):
            handle.verify()
        replacement = enroll_session(session)
        assert replacement is not handle
        session.rollback()


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_external_root_and_joined_session_ownership(pg_engine, finish):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        assert begin_connection(connection) is handle
        with handle.session() as session:
            assert enroll_session(session) is handle
            session.execute(text("SELECT 1"))
            session.commit()
        assert handle.root.is_active
        assert not available(pg_engine)
        with handle.session() as session:
            session.execute(text("SELECT 1"))
            session.rollback()
        handle.verify()
        assert not available(pg_engine)
        getattr(handle, finish)()
        assert available(pg_engine)


def test_savepoint_rollback_retains_gate_and_recoverable_work(pg_engine):
    with Session(pg_engine) as session:
        handle = enroll_session(session)
        session.execute(text("CREATE TEMP TABLE coord_probe (id integer CHECK (id > 0))"))
        session.execute(text("INSERT INTO coord_probe VALUES (1)"))
        from sqlalchemy.exc import IntegrityError

        with pytest.raises(IntegrityError), session.begin_nested():
            session.execute(text("INSERT INTO coord_probe VALUES (-1)"))
        handle.verify()
        assert not available(pg_engine)
        session.execute(text("INSERT INTO coord_probe VALUES (2)"))
        assert session.scalar(text("SELECT count(*) FROM coord_probe")) == 2
        session.rollback()
    assert available(pg_engine)


def test_poisoned_session_commit_preserves_root_until_owner_rollback(pg_engine):
    with Session(pg_engine) as session:
        handle = enroll_session(session)
        session.execute(text("CREATE TEMP TABLE coord_poison (id integer) ON COMMIT DROP"))
        session.execute(text("INSERT INTO coord_poison VALUES (1)"))
        commits = []
        event.listen(handle.connection, "commit", lambda conn: commits.append(True))
        handle.poison()
        with pytest.raises(CoordinationError):
            session.commit()
        assert commits == []
        assert handle.root.is_active
        assert session.scalar(text("SELECT count(*) FROM coord_poison")) == 1
        assert not available(pg_engine)
        session.rollback()
    assert available(pg_engine)


def test_poisoned_external_commit_rejects_before_sqlalchemy_commit(pg_engine):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        connection.execute(text("CREATE TEMP TABLE coord_external (id integer) ON COMMIT DROP"))
        connection.execute(text("INSERT INTO coord_external VALUES (1)"))
        commits = []
        event.listen(connection, "commit", lambda conn: commits.append(True))
        handle.poison()
        with pytest.raises(CoordinationError):
            handle.commit()
        assert commits == [] and handle.root.is_active
        assert connection.scalar(text("SELECT count(*) FROM coord_external")) == 1
        handle.rollback()
        assert not connection.in_transaction()
    assert available(pg_engine)


@pytest.mark.parametrize("direct", ["connection", "root"])
def test_direct_external_commit_is_explicitly_unsupported_not_intercepted(pg_engine, direct):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        handle.poison()
        # This deliberately bypasses the supported handle and is NOT protected.
        (connection if direct == "connection" else handle.root).commit()
        assert available(pg_engine)
        with pytest.raises(CoordinationError):
            handle.verify()


@pytest.mark.parametrize("nested", [False, True])
def test_late_session_enrollment_rejected_without_rollback(pg_engine, nested):
    with Session(pg_engine) as session:
        session.execute(text("SELECT 1"))
        root = session.get_transaction()
        savepoint = session.begin_nested() if nested else None
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            enroll_session(session)
        assert session.get_transaction() is root and root.is_active
        if savepoint is not None:
            savepoint.rollback()
        with pytest.raises(CoordinationError):
            session.commit()
        assert root.is_active
        session.rollback()


def test_unregistered_external_root_rejected(pg_engine):
    with pg_engine.connect() as connection:
        root = connection.begin()
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            begin_connection(connection)
        assert connection.get_transaction() is root and root.is_active
        root.rollback()


def test_connection_invalidation_fails_closed(pg_engine):
    with Session(pg_engine) as session:
        handle = enroll_session(session)
        handle.connection.invalidate()
        with pytest.raises(CoordinationError, match=Failure.INVALID_CONNECTION):
            handle.verify()
        with pytest.raises(CoordinationError):
            session.commit()
        session.rollback()


def test_physical_transaction_replacement_cannot_reuse_enrollment(pg_engine):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        connection.rollback()  # Intentional unsupported bypass to challenge identity checks.
        replacement = connection.begin()
        with pytest.raises(CoordinationError, match=Failure.INVALID_TRANSACTION):
            handle.verify()
        assert connection.get_transaction() is replacement
        replacement.rollback()


def test_server_ownership_loss_poisoned_even_if_python_root_active(pg_engine):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        connection.exec_driver_sql("ROLLBACK")  # Unsupported SQL bypass, injected for this test.
        assert handle.root.is_active
        with pytest.raises(CoordinationError, match=Failure.OWNERSHIP_LOST):
            handle.verify()
        with pytest.raises(CoordinationError):
            handle.commit()
        handle.rollback()


def test_pool_reuse_does_not_inherit_enrollment(pg_engine):
    engine = create_engine(pg_engine.url, pool_size=1, max_overflow=0, pool_timeout=5)
    bound_test_engine(engine)
    try:
        with engine.connect() as connection:
            old = begin_connection(connection)
            backend = connection.connection.dbapi_connection.info.backend_pid
            old.commit()
        with engine.connect() as connection:
            assert connection.connection.dbapi_connection.info.backend_pid == backend
            with pytest.raises(CoordinationError):
                old.verify()
            fresh = begin_connection(connection)
            assert fresh is not old
            fresh.rollback()
    finally:
        engine.dispose()


def test_timeout_preserves_stricter_limit_and_requires_owner_rollback(pg_engine):
    with pg_engine.connect() as first, pg_engine.connect() as second:
        owner = begin_connection(first)
        try:
            second.execute(text("SET lock_timeout = '100ms'"))
            second.commit()  # Configuration before the coordinated root exists.
            with pytest.raises(CoordinationError, match=Failure.TIMEOUT) as failure:
                begin_connection(second)
            poisoned = failure.value.transaction
            assert poisoned.root.is_active
            with pytest.raises(CoordinationError):
                poisoned.commit()
            poisoned.rollback()
            assert second.scalar(text("SHOW lock_timeout")) == "100ms"
            second.rollback()
        finally:
            owner.rollback()
            second.execute(text("RESET lock_timeout"))
            second.commit()


@pytest.mark.parametrize("finish", ["commit", "rollback"])
def test_independent_connection_really_blocks_until_root_finishes(pg_engine, finish):
    ready, acquired = Event(), Event()
    backend = []
    executor = ThreadPoolExecutor(max_workers=1)
    future = None
    with pg_engine.connect() as connection:
        owner = begin_connection(connection)

        def contender():
            with pg_engine.connect() as other:
                backend.append(other.connection.dbapi_connection.info.backend_pid)
                ready.set()
                handle = begin_connection(other)
                acquired.set()
                handle.rollback()

        try:
            future = executor.submit(contender)
            assert ready.wait(2)
            deadline = monotonic() + 3
            waiting = False
            while monotonic() < deadline:
                with pg_engine.connect() as observer:
                    waiting = observer.execute(text(
                        "SELECT wait_event_type = 'Lock' AND wait_event = 'advisory' "
                        "FROM pg_stat_activity WHERE pid = :pid"
                    ), {"pid": backend[0]}).scalar_one()
                if waiting:
                    break
                sleep(0.01)
            assert waiting and not acquired.is_set()
            getattr(owner, finish)()
            future.result(timeout=5)
            assert acquired.is_set()
        finally:
            if owner.root.is_active:
                owner.rollback()
            finish_persistence_worker(executor, future)


def test_timeout_caps_looser_session_limit_and_restores_it(pg_engine):
    with pg_engine.connect() as first, pg_engine.connect() as second:
        owner = begin_connection(first)
        try:
            second.execute(text("SET lock_timeout = '10000ms'"))
            second.commit()
            started = monotonic()
            with pytest.raises(CoordinationError, match=Failure.TIMEOUT) as failure:
                begin_connection(second, timeout_ms=100)
            elapsed = monotonic() - started
            assert elapsed < 3.0
            poisoned = failure.value.transaction
            assert poisoned.root.is_active
            poisoned.rollback()
            assert second.scalar(text("SHOW lock_timeout")) == "10s"
            second.rollback()
            owner.rollback()
            acquired = begin_connection(second, timeout_ms=100)
            assert second.scalar(text("SHOW lock_timeout")) == "10s"
            acquired.rollback()
        finally:
            if owner.root.is_active:
                owner.rollback()
            second.execute(text("RESET lock_timeout"))
            second.commit()


def test_joined_session_savepoint_rollback_and_poison_keep_external_root_active(pg_engine):
    from sqlalchemy.exc import IntegrityError

    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        connection.execute(text("CREATE TEMP TABLE coord_join (id integer CHECK (id > 0))"))
        with handle.session() as session:
            session.execute(text("INSERT INTO coord_join VALUES (1)"))
            with pytest.raises(IntegrityError), session.begin_nested():
                session.execute(text("INSERT INTO coord_join VALUES (-1)"))
            handle.verify()
            assert not available(pg_engine)
            session.execute(text("INSERT INTO coord_join VALUES (2)"))
            session.commit()
        assert connection.scalar(text("SELECT count(*) FROM coord_join")) == 2
        assert not available(pg_engine)
        with handle.session() as session:
            session.execute(text("INSERT INTO coord_join VALUES (3)"))
            handle.poison()
            with pytest.raises(CoordinationError):
                session.commit()
        assert handle.root.is_active
        assert connection.scalar(text("SELECT count(*) FROM coord_join")) == 2
        assert not available(pg_engine)
        handle.rollback()
    assert available(pg_engine)


def test_external_commit_rejects_open_joined_session_savepoint(pg_engine):
    with pg_engine.connect() as connection:
        handle = begin_connection(connection)
        with handle.session() as session:
            session.execute(text("SELECT 1"))
            with pytest.raises(CoordinationError, match=Failure.INVALID_TRANSACTION):
                handle.commit()
            assert handle.root.is_active
        handle.rollback()
    assert available(pg_engine)


def test_discovery_and_review_writers_serialize_and_reuse_enrollment(pg_engine, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy import delete, select

    from app.auth.models import User
    from app.database import SessionLocal
    from app.discovery import DiscoveryCandidate, persistence
    from app.models import (
        Competition,
        CompetitionSource,
        EvidenceReviewEvent,
        FieldEvidence,
        SourcePublisher,
    )
    from app.review import service as review_service

    suffix = uuid4().hex
    source_id = f"coord-writer-{suffix}"
    source_url = f"https://example.test/coord-{suffix}"
    source_record = SimpleNamespace(
        id=source_id,
        publisher_name=source_id,
        source_kind="aggregator",
        access={"allowed_hosts": ["example.test"]},
        use={"fields": ["title"]},
    )
    monkeypatch.setattr(persistence, "authorize_source_operation", lambda *a, **kw: source_record)
    monkeypatch.setattr(
        review_service, "authorize_source_operation", lambda *a, **kw: source_record
    )

    with SessionLocal() as seed:
        enroll_session(seed)
        reviewer = User(id=uuid4(), email=f"coord-rev-{suffix}@example.test", is_active=True)
        reviewer_id = reviewer.id
        seed.add(reviewer)
        seed.flush()
        summary = persistence.persist_candidates(
            seed,
            [DiscoveryCandidate("Coord Event", source_url, source_id)],
            {"example.test"},
            registry_source_id=source_id,
        )
        assert summary.discovered == 1
        # Reuse of the same enrolled Session does not acquire a second handle or release early.
        comp_id = seed.scalar(
            select(CompetitionSource.competition_id).where(
                CompetitionSource.normalized_url == source_url
            )
        )
        evidence_id = seed.scalar(
            select(FieldEvidence.id).where(FieldEvidence.competition_id == comp_id)
        )
        seed.commit()

    ready, finished = Event(), Event()
    review_pid = []
    executor = ThreadPoolExecutor(max_workers=1)
    future = None
    try:
        with SessionLocal() as discovery_session:
            enroll_session(discovery_session)
            assert not available(pg_engine)
            persistence.persist_candidates(
                discovery_session,
                [DiscoveryCandidate("Coord Event Refresh", source_url, source_id)],
                {"example.test"},
                registry_source_id=source_id,
            )

            def accept_in_worker():
                with SessionLocal() as review_session:
                    handle = enroll_session(review_session)
                    rev = review_session.get(User, reviewer_id)
                    comp = review_session.get(Competition, comp_id)
                    ev = review_service.accept_evidence(
                        review_session,
                        evidence_id,
                        reviewer=rev,
                        expected_revision=comp.revision,
                    )
                    assert require_coordination(review_session) is handle
                    review_session.commit()
                    finished.set()
                    return ev.review_state

            def capture_wait(conn, cursor, statement, parameters, context, executemany):
                if "pg_advisory_xact_lock(" in statement and not review_pid:
                    pid = conn.connection.dbapi_connection.info.backend_pid
                    if pid != discovery_pid:
                        review_pid.append(pid)
                        ready.set()

            discovery_pid = (
                discovery_session.connection()
                .exec_driver_sql("SELECT pg_backend_pid()")
                .scalar_one()
            )
            event.listen(pg_engine, "before_cursor_execute", capture_wait)
            try:
                future = executor.submit(accept_in_worker)
                assert ready.wait(timeout=3)
                deadline = monotonic() + 3
                waiting = False
                while monotonic() < deadline:
                    with pg_engine.connect() as observer:
                        waiting = observer.execute(
                            text(
                                "SELECT wait_event_type = 'Lock' AND wait_event = 'advisory' "
                                "FROM pg_stat_activity WHERE pid = :pid"
                            ),
                            {"pid": review_pid[0]},
                        ).scalar_one()
                    if waiting:
                        break
                    sleep(0.01)
                assert waiting and not finished.is_set()
                discovery_session.commit()
                assert future.result(timeout=5) == "selected"
                assert finished.is_set()
            finally:
                event.remove(pg_engine, "before_cursor_execute", capture_wait)
    finally:
        finish_persistence_worker(executor, future)
        with SessionLocal.begin() as cleanup:
            cleanup.execute(
                delete(EvidenceReviewEvent).where(
                    EvidenceReviewEvent.evidence_id.in_(
                        select(FieldEvidence.id).where(FieldEvidence.competition_id == comp_id)
                    )
                )
            )
            cleanup.execute(delete(FieldEvidence).where(FieldEvidence.competition_id == comp_id))
            cleanup.execute(
                delete(CompetitionSource).where(CompetitionSource.competition_id == comp_id)
            )
            has_audit = cleanup.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM duplicate_assessment_changes "
                    "WHERE competition_id = :cid)"
                ),
                {"cid": comp_id},
            )
            if not has_audit:
                cleanup.execute(delete(Competition).where(Competition.id == comp_id))
                cleanup.execute(delete(SourcePublisher).where(SourcePublisher.name == source_id))
                cleanup.execute(delete(User).where(User.id == reviewer_id))


def test_fresh_session_persist_candidates_commits_and_releases_gate(pg_engine, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from sqlalchemy import delete, select

    from app.database import SessionLocal
    from app.discovery import DiscoveryCandidate, persistence
    from app.models import Competition, CompetitionSource, FieldEvidence, SourcePublisher

    suffix = uuid4().hex
    source_id = f"coord-fresh-{suffix}"
    source_url = f"https://example.test/fresh-{suffix}"
    source_record = SimpleNamespace(
        id=source_id,
        publisher_name=source_id,
        source_kind="aggregator",
        access={"allowed_hosts": ["example.test"]},
        use={"fields": ["title"]},
    )
    monkeypatch.setattr(persistence, "authorize_source_operation", lambda *a, **kw: source_record)
    comp_id = None
    try:
        with SessionLocal() as fresh:
            summary = persistence.persist_candidates(
                fresh,
                [DiscoveryCandidate("Fresh Event", source_url, source_id)],
                {"example.test"},
                registry_source_id=source_id,
            )
            assert summary.discovered == 1
            assert not fresh.in_transaction()
        assert available(pg_engine)
        with SessionLocal() as check:
            comp_id = check.scalar(
                select(CompetitionSource.competition_id).where(
                    CompetitionSource.normalized_url == source_url
                )
            )
            assert comp_id is not None
    finally:
        if comp_id is not None:
            with SessionLocal.begin() as cleanup:
                cleanup.execute(
                    delete(FieldEvidence).where(FieldEvidence.competition_id == comp_id)
                )
                cleanup.execute(
                    delete(CompetitionSource).where(CompetitionSource.competition_id == comp_id)
                )
                cleanup.execute(delete(Competition).where(Competition.id == comp_id))
                cleanup.execute(delete(SourcePublisher).where(SourcePublisher.name == source_id))


def test_persist_candidates_rejects_unregistered_active_pg_transaction(pg_engine, monkeypatch):
    from types import SimpleNamespace
    from uuid import uuid4

    from app.database import SessionLocal
    from app.discovery import DiscoveryCandidate, persistence

    suffix = uuid4().hex
    source_id = f"coord-late-{suffix}"
    source_record = SimpleNamespace(
        id=source_id,
        publisher_name=source_id,
        source_kind="aggregator",
        access={"allowed_hosts": ["example.test"]},
        use={"fields": ["title"]},
    )
    monkeypatch.setattr(persistence, "authorize_source_operation", lambda *a, **kw: source_record)
    with SessionLocal() as session:
        session.execute(text("SELECT 1"))
        root = session.get_transaction()
        with pytest.raises(CoordinationError, match=Failure.LATE_ENLISTMENT):
            persistence.persist_candidates(
                session,
                [DiscoveryCandidate("Late Event", f"https://example.test/{suffix}", source_id)],
                {"example.test"},
                registry_source_id=source_id,
            )
        assert session.get_transaction() is root and root.is_active
        session.rollback()
