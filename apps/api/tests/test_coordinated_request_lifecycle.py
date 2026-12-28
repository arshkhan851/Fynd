"""Dependency ordering tests, without PostgreSQL or an authentication redesign."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import database
from app.auth.dependencies import require_admin, require_coordinated_admin
from app.auth.models import User
from app.database import get_coordinated_db, get_db


def test_mutation_authentication_and_endpoint_share_early_enrollment(monkeypatch):
    events = []
    admin = User(id=uuid4(), email="coordination@example.test", is_active=True, is_admin=True)
    session = MagicMock(spec=Session)

    @contextmanager
    def sessions():
        events.append("open")
        try:
            yield session
        finally:
            events.append("close")

    def auth_read(*args):
        events.append("auth_read")
        return SimpleNamespace(user_id=admin.id, is_revoked=False,
                               expires_at=datetime.now(UTC) + timedelta(hours=1))

    session.scalar.side_effect = auth_read
    session.get.return_value = admin
    session.commit.side_effect = lambda: events.append("commit")
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(database, "enroll_session", lambda db: events.append("enroll"))
    app = FastAPI()

    @app.post("/write")
    def write(db: Annotated[Session, Depends(get_coordinated_db)],
              user: Annotated[User, Depends(require_coordinated_admin)]):
        assert db is session and user is admin
        events.append("endpoint")
        db.commit()
        return {"ok": True}

    with TestClient(app) as client:
        client.cookies.set("fynd_session", "test-token")
        response = client.post("/write")
    assert response.status_code == 200
    assert events == ["open", "enroll", "auth_read", "endpoint", "commit", "close"]
    session.rollback.assert_not_called()


def test_read_only_authentication_does_not_enroll(monkeypatch):
    admin = User(id=uuid4(), email="readonly@example.test", is_active=True, is_admin=True)
    session = MagicMock(spec=Session)
    session.__enter__.return_value = session
    session.scalar.return_value = SimpleNamespace(
        user_id=admin.id, is_revoked=False,
        expires_at=datetime.now(UTC) + timedelta(hours=1))
    session.get.return_value = admin
    monkeypatch.setattr(database, "SessionLocal", lambda: session)
    enroll = MagicMock()
    monkeypatch.setattr(database, "enroll_session", enroll)
    app = FastAPI()

    @app.get("/read")
    def read(db: Annotated[Session, Depends(get_db)],
             user: Annotated[User, Depends(require_admin)]):
        assert db is session and user is admin
        return {"ok": True}

    with TestClient(app) as client:
        client.cookies.set("fynd_session", "test-token")
        assert client.get("/read").status_code == 200
    enroll.assert_not_called()
    session.commit.assert_not_called()


def test_coordinated_auth_failure_closes_without_commit(monkeypatch):
    events = []
    non_admin = User(id=uuid4(), email="user@example.test", is_active=True, is_admin=False)
    session = MagicMock(spec=Session)

    @contextmanager
    def sessions():
        events.append("open")
        try:
            yield session
        finally:
            events.append("close")

    def auth_read(*args):
        events.append("auth_read")
        return SimpleNamespace(
            user_id=non_admin.id,
            is_revoked=False,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

    session.scalar.side_effect = auth_read
    session.get.return_value = non_admin
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(database, "enroll_session", lambda db: events.append("enroll"))
    app = FastAPI()

    @app.post("/write")
    def write(
        db: Annotated[Session, Depends(get_coordinated_db)],
        user: Annotated[User, Depends(require_coordinated_admin)],
    ):
        events.append("endpoint")
        db.commit()
        return {"ok": True}

    with TestClient(app) as client:
        assert client.post("/write").status_code == 401
        assert events == ["open", "enroll", "close"]
        events.clear()
        client.cookies.set("fynd_session", "test-token")
        assert client.post("/write").status_code == 403
        assert events == ["open", "enroll", "auth_read", "close"]
    session.commit.assert_not_called()


def test_enrollment_failure_blocks_auth_and_endpoint_while_closing_session(monkeypatch):
    from app.competition_coordination import CoordinationError, Failure

    events = []
    session = MagicMock(spec=Session)

    @contextmanager
    def sessions():
        events.append("open")
        try:
            yield session
        finally:
            events.append("close")

    def fail_enroll(db):
        events.append("enroll_fail")
        raise CoordinationError(Failure.TIMEOUT)

    session.scalar.side_effect = lambda *args: events.append("auth_read")
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(database, "enroll_session", fail_enroll)
    app = FastAPI()

    @app.post("/write")
    def write(
        db: Annotated[Session, Depends(get_coordinated_db)],
        user: Annotated[User, Depends(require_coordinated_admin)],
    ):
        events.append("endpoint")
        return {"ok": True}

    with TestClient(app, raise_server_exceptions=False) as client:
        client.cookies.set("fynd_session", "test-token")
        response = client.post("/write")
    assert response.status_code == 500
    assert events == ["open", "enroll_fail", "close"]
    session.commit.assert_not_called()


def test_poisoned_coordinated_session_commit_fails_closed(monkeypatch):
    from app.competition_coordination import CoordinationError, Failure

    events = []
    admin = User(id=uuid4(), email="poison@example.test", is_active=True, is_admin=True)
    session = MagicMock(spec=Session)

    @contextmanager
    def sessions():
        events.append("open")
        try:
            yield session
        finally:
            events.append("close")

    session.scalar.return_value = SimpleNamespace(
        user_id=admin.id,
        is_revoked=False,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    session.get.return_value = admin

    def fail_commit():
        events.append("commit_rejected")
        raise CoordinationError(Failure.OWNERSHIP_LOST)

    session.commit.side_effect = fail_commit
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(database, "enroll_session", lambda db: events.append("enroll"))
    app = FastAPI()

    @app.post("/write")
    def write(
        db: Annotated[Session, Depends(get_coordinated_db)],
        user: Annotated[User, Depends(require_coordinated_admin)],
    ):
        events.append("endpoint")
        db.commit()
        return {"ok": True}

    with TestClient(app, raise_server_exceptions=False) as client:
        client.cookies.set("fynd_session", "test-token")
        response = client.post("/write")
    assert response.status_code == 500
    assert "ownership" not in response.text.lower()
    assert events == ["open", "enroll", "endpoint", "commit_rejected", "close"]


def test_change_request_streams_body_before_acquiring_coordination_gate(monkeypatch):
    from app.competition_changes import router as change_router

    events = []
    owner = User(id=uuid4(), email="owner@example.test", is_active=True, is_admin=False)
    session = MagicMock(spec=Session)
    session.new = session.dirty = session.deleted = set()
    session.info = {}

    @contextmanager
    def sessions():
        events.append("open")
        try:
            yield session
        finally:
            events.append("close")

    def auth_read(*args):
        events.append("auth_read")
        return SimpleNamespace(
            user_id=owner.id,
            is_revoked=False,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

    session.scalar.side_effect = auth_read
    session.get.return_value = owner
    session.commit.side_effect = lambda: events.append("commit")
    monkeypatch.setattr(database, "SessionLocal", sessions)
    monkeypatch.setattr(database, "enroll_session", lambda db: events.append("enroll"))
    original_parse = change_router.parse_change_request

    def trace_parse(raw, *, owner):
        events.append("parse_body")
        return original_parse(raw, owner=owner)

    monkeypatch.setattr(change_router, "parse_change_request", trace_parse)
    monkeypatch.setattr(
        change_router.service,
        "create_request",
        lambda db, cid, user, payload: (events.append("create_request"), SimpleNamespace())[1],
    )
    monkeypatch.setattr(change_router, "response", lambda db, row: {"ok": True})

    app = FastAPI()
    app.include_router(change_router.router, prefix="/api/v1")
    with TestClient(app) as client:
        client.cookies.set("fynd_session", "test-token")
        # Oversized request rejected with 413 without opening or enrolling a DB session.
        oversized = client.post(
            "/api/v1/competitions/1/change-requests", content=b"x" * 65537
        )
        assert oversized.status_code == 413
        assert events == []
        # Valid request parses body strictly BEFORE session open/enroll/auth_read.
        response = client.post(
            "/api/v1/competitions/1/change-requests",
            json={
                "schema_version": 1,
                "action": "cancel",
                "base_revision": 0,
                "reason": "Cancelled event",
                "changes": {},
            },
        )
    assert response.status_code == 201
    assert events == [
        "parse_body",
        "open",
        "enroll",
        "auth_read",
        "create_request",
        "commit",
        "close",
    ]
