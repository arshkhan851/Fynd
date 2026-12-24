from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from app.auth.dependencies import get_current_user
from app.models import ParticipationEvent, ParticipationRecord
from app.pipeline import service
from app.pipeline.router import pipeline_db, router
from app.pipeline.schemas import CreateEntry, UpdateEntry


def record():
    return ParticipationRecord(
        id=uuid4(),
        user_id=uuid4(),
        competition_id=1,
        status="considering",
        revision=0,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
        note=None,
        archived_at=None,
    )


@pytest.mark.parametrize(
    "status",
    ["considering", "preparing", "registered", "participating", "completed", "not_pursuing"],
)
def test_status_and_noop(status):
    row = record()
    row.status = "completed" if status == "considering" else "considering"
    db = MagicMock()
    db.scalar.return_value = row
    service.update(db, row.user_id, row.id, UpdateEntry(expected_revision=0, status=status))
    assert row.status == status
    assert row.revision == 1
    event = db.add.call_args.args[0]
    assert isinstance(event, ParticipationEvent)
    db.add.reset_mock()
    service.update(db, row.user_id, row.id, UpdateEntry(expected_revision=1, status=status))
    db.add.assert_not_called()
    assert row.revision == 1


def test_conflict_and_owner_filter():
    row = record()
    db = MagicMock()
    db.scalar.return_value = row
    with pytest.raises(HTTPException) as exc:
        service.update(
            db, row.user_id, row.id, UpdateEntry(expected_revision=2, status="registered")
        )
    assert exc.value.status_code == 409
    assert "user_id" in str(db.scalar.call_args.args[0])
    db.add.assert_not_called()
    db.scalar.return_value = None
    with pytest.raises(HTTPException) as exc:
        service.owned(db, uuid4(), row.id)
    assert exc.value.status_code == 404


@pytest.mark.parametrize("already_saved", [False, True])
def test_create_independent_of_bookmarks(already_saved):
    db = MagicMock()
    db.scalar.return_value = SimpleNamespace(id=4)
    row = service.create(db, uuid4(), CreateEntry(competition_id=4))
    assert row.status == "considering"
    assert db.scalar.call_count == 1
    assert "saved_competitions" not in str(db.scalar.call_args.args[0])
    assert [type(c.args[0]) for c in db.add.call_args_list] == [
        ParticipationRecord,
        ParticipationEvent,
    ]
    db.commit.assert_called_once()


def test_duplicate_create_rolls_back():
    db = MagicMock()
    db.scalar.return_value = SimpleNamespace(id=4)
    db.flush.side_effect = IntegrityError("", {}, Exception())
    with pytest.raises(HTTPException) as exc:
        service.create(db, uuid4(), CreateEntry(competition_id=4))
    assert exc.value.status_code == 409
    db.rollback.assert_called_once()
    db.commit.assert_not_called()


def test_archive_restore_and_note_history():
    row = record()
    db = MagicMock()
    db.scalar.return_value = row
    service.update(
        db, row.user_id, row.id, UpdateEntry(expected_revision=0, archived=True, note="Prepare")
    )
    assert row.archived_at is not None
    assert db.add.call_args.args[0].changes["note"]["after"] == "Prepare"
    service.update(
        db, row.user_id, row.id, UpdateEntry(expected_revision=1, archived=False, note=None)
    )
    assert row.archived_at is None and row.note is None
    assert row.revision == 2


def test_history_failure_rolls_back():
    row = record()
    db = MagicMock()
    db.scalar.return_value = row
    db.commit.side_effect = IntegrityError("", {}, Exception())
    with pytest.raises(HTTPException):
        service.update(
            db, row.user_id, row.id, UpdateEntry(expected_revision=0, status="registered")
        )
    db.rollback.assert_called_once()


def test_api_ownership_listing_history_delete_and_validation():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    row = record()
    db = MagicMock()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=row.user_id)
    app.dependency_overrides[pipeline_db] = lambda: db
    with TestClient(app) as client:
        db.scalar.return_value = row
        assert client.get(f"/api/v1/me/pipeline/{row.id}").status_code == 200
        db.scalars.return_value.all.return_value = []
        assert client.get(f"/api/v1/me/pipeline/{row.id}/history").json()["items"] == []
        db.scalar.return_value = 0
        assert client.get("/api/v1/me/pipeline").json()["total"] == 0
        db.scalar.return_value = None
        for method, suffix, data in [
            ("get", "", None),
            ("get", "/history", None),
            ("patch", "", {"expected_revision": 0, "status": "preparing"}),
            ("delete", "?expected_revision=0", None),
        ]:
            kwargs = {"json": data} if data else {}
            assert (
                client.request(
                    method, f"/api/v1/me/pipeline/{row.id}{suffix}", **kwargs
                ).status_code
                == 404
            )
        db.scalar.return_value = row
        assert client.delete(f"/api/v1/me/pipeline/{row.id}?expected_revision=0").status_code == 204
        db.delete.assert_called_once_with(row)
        assert (
            client.post(
                "/api/v1/me/pipeline", json={"competition_id": 1, "user_id": str(uuid4())}
            ).status_code
            == 422
        )
        assert (
            client.patch(
                f"/api/v1/me/pipeline/{row.id}", json={"expected_revision": 0, "status": "fake"}
            ).status_code
            == 422
        )


def test_foreign_keys_and_active_uniqueness_preserve_orphans():
    fk = next(iter(ParticipationRecord.__table__.c.competition_id.foreign_keys))
    assert fk.ondelete == "SET NULL"
    assert ParticipationRecord.__table__.c.competition_id.nullable
    index = next(
        i for i in ParticipationRecord.__table__.indexes if i.name == "uq_participation_active"
    )
    assert index.unique
    assert "competition_id IS NOT NULL" in str(index.dialect_options["postgresql"]["where"])
    assert next(iter(ParticipationEvent.__table__.c.record_id.foreign_keys)).ondelete == "CASCADE"


def test_all_routes_require_authentication():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    db = MagicMock()
    from app.database import get_db

    app.dependency_overrides[get_db] = lambda: db
    with TestClient(app) as client:
        key = uuid4()
        for method, path, body in [
            ("GET", "", None),
            ("GET", f"/{key}", None),
            ("GET", f"/{key}/history", None),
            ("POST", "", {"competition_id": 1}),
            ("PATCH", f"/{key}", {"expected_revision": 0}),
            ("DELETE", f"/{key}?expected_revision=0", None),
        ]:
            response = client.request(
                method, "/api/v1/me/pipeline" + path, **({"json": body} if body else {})
            )
            assert response.status_code == 401
    db.scalar.assert_not_called()


def test_migration_graph_and_offline_upgrade_downgrade():
    import importlib.util
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    api = Path(__file__).resolve().parents[1]
    config = Config()
    config.set_main_option("script_location", str(api / "migrations"))
    scripts = ScriptDirectory.from_config(config)
    assert scripts.get_heads() == ["b730e45f8c31"]
    assert scripts.get_revision("b730e45f8c31").down_revision == "a619d34e7b20"
    spec = importlib.util.spec_from_file_location(
        "pipeline_migration", api / "migrations/versions/b730e45f8c31_student_pipeline.py"
    )
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    migration.op = MagicMock()
    migration.upgrade()
    assert migration.op.create_table.call_count == 2
    migration.downgrade()
    assert "Refusing to discard" in migration.op.execute.call_args.args[0]
    assert [c.args[0] for c in migration.op.drop_table.call_args_list] == [
        "participation_events",
        "participation_records",
    ]
