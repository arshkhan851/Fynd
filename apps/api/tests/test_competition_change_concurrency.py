"""PostgreSQL lifecycle race tests.

Keep this module import-free with respect to the application database engine so
pytest collection is safe when no dedicated test database has been configured.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date
from threading import Event
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, event, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

_POSTGRES_URL = os.environ.get("FYND_TEST_DATABASE_URL")
_POSTGRES_REQUIRED = pytest.mark.skipif(
    not _POSTGRES_URL,
    reason="requires an isolated PostgreSQL target configured by FYND_TEST_DATABASE_URL",
)
TIMEOUT = 15


def _validated_url(raw):
    try:
        url = make_url(raw)
        valid = (
            url.drivername in {"postgresql", "postgresql+psycopg"}
            and url.host in {"127.0.0.1", "::1"}
            and url.port is not None
            and 1 <= url.port <= 65535
            and bool(url.database)
            and url.database.startswith("fynd_test")
            and url.username == "fynd_test_user"
            and bool(url.password)
            and not url.query
            and not any(k.startswith("PG") and v for k, v in os.environ.items())
        )
    except Exception:
        valid = False
    if not valid:
        raise ValueError("Explicit isolated PostgreSQL test URL required") from None
    return url.set(drivername="postgresql+psycopg")


@pytest.fixture
def lifecycle_case(monkeypatch):
    url = _validated_url(_POSTGRES_URL)
    raw_port = os.environ.get("FYND_TEST_PG_SERVER_PORT", "")
    if not raw_port.isascii() or not raw_port.isdecimal() or not 1 <= int(raw_port) <= 65535:
        raise ValueError("Explicit FYND_TEST_PG_SERVER_PORT required")
    server_port = int(raw_port)
    # Base lives in app.database. Block dotenv and set its legacy configuration
    # explicitly before lazy model imports. Its engine/session factory is never used.
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    import sqlalchemy

    def forbidden_connection(*args, **kwargs):
        raise AssertionError("Application imports must not connect to a database")

    with monkeypatch.context() as imports:
        imports.setattr(sqlalchemy.engine.Engine, "connect", forbidden_connection)
        from app import database
        from app.competition_changes import service
    monkeypatch.setattr(database.engine, "connect", forbidden_connection)
    monkeypatch.setattr(database.engine, "raw_connection", forbidden_connection)
    from app import models as m
    from app.auth.models import User
    from app.competition_changes import service
    from app.competition_changes.schemas import OwnerChangeRequest
    from app.competition_coordination import enroll_session
    from app.submissions.consent import (
        CURRENT_CONSENT_DECLARATION_TEXT,
        CURRENT_CONSENT_DECLARATION_VERSION,
    )

    engines = []

    def new_engine():
        engine = create_engine(
            url,
            poolclass=NullPool,
            hide_parameters=True,
            connect_args={
                "connect_timeout": 5,
                "options": "-c statement_timeout=20000 -c lock_timeout=18000",
            },
        )
        engines.append(engine)
        return engine

    control = new_engine()
    owner, admin_a, admin_b = uuid4(), uuid4(), uuid4()
    cid = sid = None
    try:
        with control.connect() as connection:
            connection.exec_driver_sql("BEGIN READ ONLY")
            identity = connection.execute(
                text(
                    "SELECT current_database(), current_user, inet_server_port(), "
                    "current_setting('transaction_read_only')"
                )
            ).one()
            assert tuple(identity) == (url.database, url.username, server_port, "on")
            connection.rollback()
        with control.begin() as connection:
            connection.execute(
                User.__table__.insert(),
                [
                    dict(
                        id=uid,
                        email=f"lifecycle-{uid}@example.test",
                        is_admin=uid != owner,
                        is_active=True,
                    )
                    for uid in (owner, admin_a, admin_b)
                ],
            )
            cid = connection.execute(
                m.Competition.__table__.insert()
                .values(
                    title="Original race title",
                    revision=0,
                    publication_state="published",
                    is_published=True,
                )
                .returning(m.Competition.id)
            ).scalar_one()
            sid = connection.execute(
                m.OrganizerSubmission.__table__.insert()
                .values(
                    submitter_user_id=owner,
                    status="approved",
                    approved_competition_id=cid,
                    title="Original race title",
                    description="Committed race fixture",
                    organizer_name="Race organizer",
                    organizer_email="race@example.test",
                    official_url="https://example.test/event",
                    registration_url="https://example.test/register",
                    registration_deadline_on=date(2027, 1, 1),
                    event_starts_on=date(2027, 2, 1),
                    event_ends_on=date(2027, 2, 2),
                    format="online",
                    registration_price_status="free",
                )
                .returning(m.OrganizerSubmission.id)
            ).scalar_one()
        case = SimpleNamespace(
            m=m,
            User=User,
            service=service,
            enroll_session=enroll_session,
            control=control,
            new_engine=new_engine,
            cid=cid,
            sid=sid,
            owner=owner,
            admins=(admin_a, admin_b),
        )
        consent = dict(
            declaration_version=CURRENT_CONSENT_DECLARATION_VERSION,
            declaration_text=CURRENT_CONSENT_DECLARATION_TEXT,
        )

        def request(title, *, additional=False):
            with Session(control) as db:
                try:
                    enroll_session(db)
                    payload = OwnerChangeRequest.model_validate(
                        dict(
                            schema_version=1,
                            action="correct",
                            base_revision=0,
                            reason="Concurrency acceptance",
                            changes={"fields": [dict(field="title", op="set", value=title)]},
                            consent=consent,
                        )
                    )
                    if not additional:
                        row = service.create_request(db, cid, db.get(User, owner), payload)
                    else:
                        # Creation forbids two open requests. Explicitly seed a schema-valid
                        # historical competing state to test approval's revision protection.
                        row = m.CompetitionChangeRequest(
                            id=uuid4(),
                            competition_id=cid,
                            requester_user_id=owner,
                            requester_kind="owner",
                            originating_submission_id=sid,
                            action="correct",
                            status="pending",
                            base_revision=0,
                            base_values=service.snapshot(db, db.get(m.Competition, cid)),
                            changes=payload.changes.model_dump(mode="json", exclude_unset=True),
                            reason=payload.reason,
                            consent_snapshot=consent,
                        )
                        db.add(row)
                        db.flush()
                        service.event(db, row, db.get(User, owner), None, "pending", row.reason)
                    request_id = row.id
                    db.commit()
                    return request_id
                except BaseException:
                    if db.in_transaction():
                        db.rollback()
                    raise

        case.request = request
        yield case
    finally:
        try:
            if cid is not None:
                with control.begin() as connection:
                    evidence = select(m.FieldEvidence.id).where(
                        m.FieldEvidence.competition_id == cid
                    )
                    connection.execute(
                        delete(m.EvidenceReviewEvent).where(
                            m.EvidenceReviewEvent.evidence_id.in_(evidence)
                        )
                    )
                    for model in (
                        m.FieldEvidence,
                        m.CompetitionSource,
                        m.CompetitionChangeEvent,
                        m.CompetitionChangeRequest,
                    ):
                        connection.execute(delete(model).where(model.competition_id == cid))
                    connection.execute(
                        delete(m.OrganizerSubmission).where(m.OrganizerSubmission.id == sid)
                    )
                    has_audit = bool(
                        connection.scalar(
                            text(
                                "SELECT EXISTS (SELECT 1 FROM duplicate_assessment_changes "
                                "WHERE competition_id = :cid)"
                            ),
                            {"cid": cid},
                        )
                    )
                    if not has_audit:
                        connection.execute(delete(m.Competition).where(m.Competition.id == cid))
                        connection.execute(
                            delete(User).where(User.id.in_((owner, admin_a, admin_b)))
                        )
                with control.connect() as connection:
                    if not has_audit:
                        assert (
                            connection.scalar(
                                select(m.Competition.id).where(m.Competition.id == cid)
                            )
                            is None
                        )
                        assert not connection.execute(
                            select(User.id).where(User.id.in_((owner, admin_a, admin_b)))
                        ).all()
        finally:
            for engine in engines:
                engine.dispose()


def _state(case):
    m = case.m
    with Session(case.control) as db:
        c = db.get(m.Competition, case.cid)
        requests = db.scalars(
            select(m.CompetitionChangeRequest).where(
                m.CompetitionChangeRequest.competition_id == case.cid
            )
        ).all()
        events = db.scalars(
            select(m.CompetitionChangeEvent).where(
                m.CompetitionChangeEvent.competition_id == case.cid
            )
        ).all()
        evidence = db.scalars(
            select(m.FieldEvidence)
            .where(m.FieldEvidence.competition_id == case.cid)
            .order_by(m.FieldEvidence.id)
        ).all()
        sources = db.scalars(
            select(m.CompetitionSource)
            .where(m.CompetitionSource.competition_id == case.cid)
            .order_by(m.CompetitionSource.id)
        ).all()
        reviews = db.scalars(
            select(m.EvidenceReviewEvent)
            .where(m.EvidenceReviewEvent.evidence_id.in_([e.id for e in evidence]))
            .order_by(m.EvidenceReviewEvent.id)
        ).all()
        return dict(
            canonical=(c.title, c.revision, c.publication_state, c.is_published),
            requests={r.id: r.status for r in requests},
            events=sorted(
                (str(e.id), str(e.request_id), e.new_status, e.before_revision, e.after_revision)
                for e in events
            ),
            evidence=[(e.id, e.review_state, e.observed_value) for e in evidence],
            sources=[s.id for s in sources],
            reviews=[str(r.id) for r in reviews],
        )


def _race(case, requests, *, start_review):
    locked, release, b_ready = Event(), Event(), Event()
    pids = {}
    engines = [case.new_engine(), case.new_engine()]

    def hold_lock(conn, cursor, statement, parameters, context, executemany):
        sql = " ".join(statement.lower().split())
        if "from competitions" in sql and "for update" in sql and not locked.is_set():
            locked.set()
            assert release.wait(TIMEOUT), "Observer never released production lock"

    def capture_worker_pid(conn, cursor, statement, parameters, context, executemany):
        if "pg_advisory_xact_lock(" in statement:
            pid = conn.connection.dbapi_connection.info.backend_pid
            if 1 not in pids and pid != pids.get(0):
                pids[1] = pid
                b_ready.set()

    event.listen(engines[0], "after_cursor_execute", hold_lock)
    event.listen(engines[1], "before_cursor_execute", capture_worker_pid)

    def worker(index):
        with Session(engines[index]) as db:
            try:
                case.enroll_session(db)
                if index == 0:
                    pids[0] = db.scalar(text("SELECT pg_backend_pid()"))
                user = db.get(case.User, case.admins[index])
                if start_review:
                    case.service.decide(
                        db, requests[index], user, "start-review", reason="Race review"
                    )
                case.service.decide(
                    db,
                    requests[index],
                    user,
                    "approve",
                    expected_revision=0,
                    reason="Race approval",
                )
                db.commit()
                return "applied"
            except case.service.ChangeConflict as exc:
                if db.in_transaction():
                    db.rollback()
                return str(exc)
            except BaseException:
                if db.in_transaction():
                    db.rollback()
                raise

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(worker, 0)
        b = None
        try:
            assert locked.wait(TIMEOUT), "First operation never acquired competition lock"
            b = pool.submit(worker, 1)
            assert b_ready.wait(TIMEOUT), "Second physical connection not established"
            with case.control.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
                observer_pid = observer.scalar(text("SELECT pg_backend_pid()"))
                assert len({observer_pid, pids[0], pids[1]}) == 3
                deadline = monotonic() + TIMEOUT / 2
                while True:
                    row = observer.execute(
                        text(
                            "SELECT wait_event_type, wait_event, pg_blocking_pids(pid) AS blockers "
                            "FROM pg_stat_activity WHERE pid = :pid"
                        ),
                        {"pid": pids[1]},
                    ).one()
                    if (
                        row.wait_event_type == "Lock"
                        and row.wait_event == "advisory"
                        and pids[0] in row.blockers
                    ):
                        break
                    assert monotonic() < deadline, "No coordination advisory lock contention"
                    # Poll actual lock state; elapsed waiting is never proof of overlap.
                    release.wait(0.01)
                assert not a.done() and not b.done()
        finally:
            release.set()
        results = [a.result(timeout=TIMEOUT), b.result(timeout=TIMEOUT)]
    assert results[0] == "applied"
    assert results[1] != "applied"
    return results


def _assert_one_application(case, request_id, title):
    state = _state(case)
    assert state["canonical"] == (title, 1, "published", True)
    applied = [e for e in state["events"] if e[2] == "applied"]
    assert len(applied) == 1 and applied[0][1:] == (str(request_id), "applied", 0, 1)
    assert len(state["sources"]) == len(state["reviews"]) == len(state["evidence"]) == 1
    assert state["evidence"][0][1:] == ("selected", {"title": title})
    return state


@_POSTGRES_REQUIRED
def test_concurrent_admin_decisions_on_same_change_request(lifecycle_case):
    case = lifecycle_case
    request = case.request("First approved title")
    before = _state(case)
    assert before["requests"] == {request: "pending"}
    assert before["canonical"][1] == 0 and len(before["events"]) == 1
    outcomes = _race(case, (request, request), start_review=True)
    assert "already changed" in outcomes[1]
    after = _assert_one_application(case, request, "First approved title")
    assert after["requests"] == {request: "applied"}
    assert sorted(e[2] for e in after["events"]) == ["applied", "pending", "under_review"]


@_POSTGRES_REQUIRED
def test_competing_change_approvals_reject_stale_revision(lifecycle_case):
    case = lifecycle_case
    requests = (case.request("Winning title"), case.request("Losing title", additional=True))
    with Session(case.control) as db:
        case.enroll_session(db)
        for request in requests:
            case.service.decide(
                db,
                request,
                db.get(case.User, case.admins[0]),
                "start-review",
                reason="Prepare competing reviews",
            )
        db.commit()
    before = _state(case)
    assert set(before["requests"].values()) == {"under_review"}
    assert before["canonical"][1] == 0 and len(before["events"]) == 4
    outcomes = _race(case, requests, start_review=False)
    assert "stale" in outcomes[1]
    after = _assert_one_application(case, requests[0], "Winning title")
    assert after["requests"] == {requests[0]: "applied", requests[1]: "under_review"}
    assert len(after["events"]) == 5


@_POSTGRES_REQUIRED
def test_mid_approval_failure_rolls_back_all_lifecycle_writes(lifecycle_case, monkeypatch):
    case = lifecycle_case
    request = case.request("Must roll back")
    with Session(case.control) as db:
        case.enroll_session(db)
        case.service.decide(
            db,
            request,
            db.get(case.User, case.admins[0]),
            "start-review",
            reason="Prepare rollback",
        )
        db.commit()
    before = _state(case)
    reached = Event()
    real_write = case.service.canonical_write

    class InjectedFailure(RuntimeError):
        pass

    @contextmanager
    def fail_after_canonical_flush(*args, **kwargs):
        with real_write(*args, **kwargs) as competition:
            yield competition
        # Real context exit has flushed canonical state, revision, request and audit.
        db = args[0]
        row = db.execute(
            text("SELECT title, revision FROM competitions WHERE id=:id"), {"id": case.cid}
        ).one()
        assert tuple(row) == ("Must roll back", 1)
        assert db.get(case.m.CompetitionChangeRequest, request).status == "applied"
        assert (
            db.scalar(
                select(case.m.CompetitionChangeEvent.id).where(
                    case.m.CompetitionChangeEvent.request_id == request,
                    case.m.CompetitionChangeEvent.new_status == "applied",
                )
            )
            is not None
        )
        reached.set()
        raise InjectedFailure("Test-only failure after real canonical flush")

    monkeypatch.setattr(case.service, "canonical_write", fail_after_canonical_flush)
    with Session(case.new_engine()) as db:
        with pytest.raises(InjectedFailure):
            try:
                case.enroll_session(db)
                case.service.decide(
                    db,
                    request,
                    db.get(case.User, case.admins[0]),
                    "approve",
                    expected_revision=0,
                    reason="Rollback acceptance",
                )
                db.commit()
            except BaseException:
                if db.in_transaction():
                    db.rollback()
                raise
        assert not db.in_transaction()
    assert reached.is_set()
    assert _state(case) == before
