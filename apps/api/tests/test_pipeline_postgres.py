"""Real PostgreSQL acceptance; run only via the guarded pipeline suite."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from fastapi import HTTPException
from integration_database_guard import (
    finish_persistence_worker,
    guard_isolated_postgres_integration_tests,
)
from sqlalchemy import delete, event, func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.models import User
from app.database import engine
from app.models import Competition, ParticipationEvent, ParticipationRecord, SavedCompetition
from app.pipeline import service
from app.pipeline.schemas import CreateEntry, UpdateEntry

pytestmark = pytest.mark.integration
guard_isolated_postgres_integration_tests()


@pytest.fixture
def fixture():
    with Session(engine, expire_on_commit=False) as db:
        user = User(id=uuid4(), email=f"{uuid4()}@example.test", is_active=True)
        competitions = [
            Competition(title=f"Private fixture {uuid4()}", is_published=True) for _ in range(2)
        ]
        db.add(user)
        db.add_all(competitions)
        db.commit()
        yield db, user.id, [c.id for c in competitions]


def add(db, user, competition):
    return service.create(db, user, CreateEntry(competition_id=competition))


def count(db, model, **filters):
    return db.scalar(select(func.count()).select_from(model).filter_by(**filters))


def parallel(work):
    executor = ThreadPoolExecutor(max_workers=2)
    barrier = Barrier(2, timeout=10)
    futures = [executor.submit(work, barrier) for _ in range(2)]
    try:
        return [future.result(timeout=20) for future in futures]
    finally:
        for future in futures:
            finish_persistence_worker(executor, future, timeout=12)


def test_concurrent_duplicate_create(fixture):
    db, user, ids = fixture

    def work(barrier):
        with Session(engine) as worker:
            barrier.wait()
            try:
                add(worker, user, ids[0])
                return 201
            except HTTPException as exc:
                return exc.status_code

    assert sorted(parallel(work)) == [201, 409]
    assert count(db, ParticipationRecord, user_id=user, competition_id=ids[0]) == 1


def test_history_database_failure_rolls_back(fixture):
    db, user, ids = fixture
    row = add(db, user, ids[0])
    key = row.id

    def invalidate(mapper, connection, target):
        target.record_id = uuid4()  # Actual PostgreSQL FK failure, not a mock exception.

    event.listen(ParticipationEvent, "before_insert", invalidate)
    try:
        with pytest.raises(HTTPException) as exc:
            service.update(db, user, key, UpdateEntry(expected_revision=0, status="registered"))
        assert exc.value.status_code == 409
    finally:
        event.remove(ParticipationEvent, "before_insert", invalidate)
    db.expire_all()
    row = db.get(ParticipationRecord, key)
    assert (row.status, row.revision) == ("considering", 0)
    assert count(db, ParticipationEvent, record_id=key) == 1


def test_deletion_preserves_multiple_orphans_and_history(fixture):
    db, user, ids = fixture
    records = [add(db, user, cid) for cid in ids]
    keys = [r.id for r in records]
    db.execute(delete(Competition).where(Competition.id.in_(ids)))
    db.commit()
    db.expire_all()
    for key in keys:
        row = service.owned(db, user, key)
        assert row.competition_id is None
        history = db.scalars(
            select(ParticipationEvent).where(ParticipationEvent.record_id == key)
        ).all()
        assert len(history) == 1
        assert history[0].changes == {"status": {"before": None, "after": "considering"}}
        service.update(db, user, key, UpdateEntry(expected_revision=0, status="preparing"))
    assert count(db, ParticipationRecord, user_id=user, competition_id=None) == 2


def test_archive_restore_conflict_and_success(fixture):
    db, user, ids = fixture
    first = add(db, user, ids[0])
    key = first.id
    service.update(db, user, key, UpdateEntry(expected_revision=0, archived=True))
    second = add(db, user, ids[0])
    with pytest.raises(HTTPException) as exc:
        service.update(db, user, key, UpdateEntry(expected_revision=1, archived=False))
    assert exc.value.status_code == 409
    db.expire_all()
    assert db.get(ParticipationRecord, key).archived_at is not None
    assert db.get(ParticipationRecord, key).revision == 1
    assert count(db, ParticipationEvent, record_id=key) == 2
    assert db.get(ParticipationRecord, second.id).revision == 0
    service.update(db, user, second.id, UpdateEntry(expected_revision=0, archived=True))
    restored = service.update(db, user, key, UpdateEntry(expected_revision=1, archived=False))
    assert restored.archived_at is None and restored.revision == 2


def test_permanent_delete_cascades_without_affecting_saved(fixture):
    db, user, ids = fixture
    db.add(SavedCompetition(user_id=user, competition_id=ids[0]))
    db.commit()
    row = add(db, user, ids[0])
    key = row.id
    service.update(db, user, key, UpdateEntry(expected_revision=0, status="completed"))
    assert count(db, ParticipationEvent, record_id=key) == 2
    db.delete(service.owned(db, user, key, lock=True))
    service.commit(db)
    assert count(db, ParticipationRecord, id=key) == 0
    assert count(db, ParticipationEvent, record_id=key) == 0
    assert count(db, SavedCompetition, user_id=user, competition_id=ids[0]) == 1


def test_concurrent_revision_conflict_and_ownership(fixture):
    db, user, ids = fixture
    key = add(db, user, ids[0]).id

    def work(barrier):
        with Session(engine) as worker:
            barrier.wait()
            try:
                service.update(
                    worker, user, key, UpdateEntry(expected_revision=0, status="registered")
                )
                return 200
            except HTTPException as exc:
                return exc.status_code

    assert sorted(parallel(work)) == [200, 409]
    db.expire_all()
    assert db.get(ParticipationRecord, key).revision == 1
    with pytest.raises(HTTPException) as exc:
        service.owned(db, uuid4(), key)
    assert exc.value.status_code == 404


def test_schema_constraints_revision_and_downgrade_guard(fixture):
    import importlib.util
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    db, user, ids = fixture
    assert db.scalar(text("SELECT version_num FROM alembic_version")) == "b730e45f8c31"
    assert db.scalar(text("SHOW server_version")).startswith("17.6")
    schema = inspect(db.connection())
    assert {"participation_records", "participation_events"} <= set(schema.get_table_names())
    assert any(
        i["name"] == "uq_participation_active" and i["unique"]
        for i in schema.get_indexes("participation_records")
    )
    assert any(
        fk["options"].get("ondelete") == "SET NULL"
        for fk in schema.get_foreign_keys("participation_records")
    )
    db.rollback()
    for status, revision in [("invalid", 0), ("considering", -1)]:
        db.add(
            ParticipationRecord(
                user_id=user, competition_id=ids[0], status=status, revision=revision
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
    add(db, user, ids[0])
    path = (
        Path(__file__).resolve().parents[1] / "migrations/versions/b730e45f8c31_student_pipeline.py"
    )
    spec = importlib.util.spec_from_file_location("pipeline_acceptance_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(db.connection()))
    from sqlalchemy.exc import DBAPIError

    with pytest.raises(DBAPIError):
        module.downgrade()
    db.rollback()
    assert count(db, ParticipationRecord, user_id=user) == 1
