from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from app.models import CompetitionChangeEvent, CompetitionChangeRequest
from app.review import discovery_lifecycle as service


def test_strict_correction_and_consent_boundaries():
    base = dict(action="correct", expected_revision=4, reason="Corrected from review")
    for changes in ({}, {"fields": [{"op": "set", "field": "official_url", "value": "bad"}]}):
        with pytest.raises(ValidationError):
            service.DiscoveryDecision(**base, changes=changes)
    with pytest.raises(ValidationError):
        service.DiscoveryDecision(action="approve", expected_revision=4, reason="ok", consent={})


@pytest.mark.parametrize("action", ["approve", "reject", "correct"])
def test_decision_uses_canonical_context_and_existing_audit(monkeypatch, action):
    db = MagicMock()
    db.scalar.side_effect = [9, None]
    user = SimpleNamespace(id="admin", is_admin=True)
    competition = SimpleNamespace(id=5, revision=4, publication_state="unpublished")
    entered = []

    @contextmanager
    def write(session, cid, **kwargs):
        entered.append((cid, kwargs))
        yield competition
        competition.revision += 1

    monkeypatch.setattr(service, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(service, "enroll_session", lambda *_: None)
    monkeypatch.setattr(service, "require_coordination", lambda *_: None)
    monkeypatch.setattr(service, "canonical_write", write)
    actor = MagicMock()
    monkeypatch.setattr(service.changes, "actor", actor)
    monkeypatch.setattr(service.changes, "snapshot", lambda *_: {"title": "Original"})
    content = MagicMock()
    monkeypatch.setattr(service.changes, "_apply_content", content)
    payload = service.DiscoveryDecision(
        action=action,
        expected_revision=4,
        reason="Reviewed",
        **(
            {"changes": {"fields": [{"op": "set", "field": "title", "value": "Corrected"}]}}
            if action == "correct"
            else {}
        ),
    )
    service.apply(db, 5, user, payload)
    assert entered == [(5, {"expected_revision": 4, "lifecycle_action": "correct"})]
    actor.assert_called_once_with(db, user, admin=True)
    rows = [call.args[0] for call in db.add.call_args_list]
    request = next(r for r in rows if isinstance(r, CompetitionChangeRequest))
    assert request.requester_kind == "admin"
    assert request.consent_snapshot is request.originating_submission_id is None
    events = [r for r in rows if isinstance(r, CompetitionChangeEvent)]
    assert [e.new_status for e in events] == ["pending", "under_review", "applied"]
    assert events[-1].before_revision == 4 and events[-1].after_revision == 5
    assert competition.publication_state == "unpublished"
    assert content.call_count == int(action == "correct")
    db.commit.assert_not_called()


def test_discovery_migration_extends_only_action_constraint():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).parents[1] / "migrations/versions/f5a83b0d721c_discovery_review_action.py"
    spec = importlib.util.spec_from_file_location("review_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "e4f72a9c610b"
    module.op = MagicMock()
    module.upgrade()
    assert "'review'" in module.op.create_check_constraint.call_args.args[2]
    module.op.execute.assert_not_called()


def test_inactive_or_nonadmin_actor_stops_before_canonical_write(monkeypatch):
    db = MagicMock()
    monkeypatch.setattr(service, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(service, "enroll_session", lambda *_: None)
    monkeypatch.setattr(service, "require_coordination", lambda *_: None)
    monkeypatch.setattr(
        service.changes,
        "actor",
        MagicMock(side_effect=service.changes.ChangeForbidden("Active administrator required")),
    )
    write = MagicMock()
    monkeypatch.setattr(service, "canonical_write", write)
    with pytest.raises(service.changes.ChangeForbidden):
        service.apply(
            db,
            5,
            SimpleNamespace(id="user"),
            service.DiscoveryDecision(action="approve", expected_revision=4, reason="Reviewed"),
        )
    write.assert_not_called()
    db.add.assert_not_called()


@pytest.mark.parametrize(
    "state,already_decided",
    [("published", False), ("cancelled", False), ("removed", False), ("unpublished", True)],
)
def test_invalid_transition_has_no_audit_or_content_write(monkeypatch, state, already_decided):
    db = MagicMock()
    db.scalar.side_effect = [9, SimpleNamespace(after_revision=4) if already_decided else None]
    monkeypatch.setattr(service, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(service, "enroll_session", lambda *_: None)
    monkeypatch.setattr(service, "require_coordination", lambda *_: None)
    monkeypatch.setattr(service.changes, "actor", lambda *a, **kw: None)

    @contextmanager
    def write(*a, **kw):
        yield SimpleNamespace(id=5, revision=4, publication_state=state)

    monkeypatch.setattr(service, "canonical_write", write)
    with pytest.raises(service.changes.ChangeConflict):
        service.apply(
            db,
            5,
            SimpleNamespace(id="admin"),
            service.DiscoveryDecision(action="approve", expected_revision=4, reason="Reviewed"),
        )
    db.add.assert_not_called()
