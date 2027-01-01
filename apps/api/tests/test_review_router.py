from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    get_coordinated_current_user,
    get_current_user,
    require_duplicate_review_admin,
)
from app.auth.models import User
from app.competition_coordination import CoordinationError, Failure
from app.database import get_coordinated_db, get_db, get_duplicate_review_db
from app.discovery.registry import RegistryError
from app.main import app
from app.models import FieldEvidence
from app.review import router as review_router
from app.review import service as review_service
from app.review.service import ReviewError


def test_discovery_queue_returns_reviewed_and_unpublished_context(admin_api_client):
    client, _ = admin_api_client
    session = MagicMock(spec=Session)
    session.scalars.return_value.all.return_value = [SimpleNamespace(
        id=5, title=None, revision=7, publication_state="unpublished"
    )]
    app.dependency_overrides[get_db] = lambda: session
    response = client.get("/api/v1/admin/evidence/competitions")
    assert response.status_code == 200
    assert response.json() == {"items": [{"id": 5, "title": None,
        "revision": 7, "publication_state": "unpublished"}], "has_more": False}
    session.commit.assert_not_called()


def test_discovery_detail_routes_to_existing_review_service(admin_api_client, monkeypatch):
    client, _ = admin_api_client
    monkeypatch.setattr(review_router, "get_competition_detail", lambda *_: {
        "competition": {"id": 5, "revision": 7}, "sources": []
    })
    response = client.get("/api/v1/admin/evidence/competitions/5")
    assert response.status_code == 200
    assert response.json()["competition"]["revision"] == 7


def test_accept_endpoint_without_revision_fails_closed(admin_api_client):
    client, _ = admin_api_client
    session = MagicMock(spec=Session)
    session.new = session.dirty = session.deleted = set()
    session.info = {}
    session.get.return_value = FieldEvidence(id=12, competition_id=5)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    # Use the actual service, not a stubbed acceptance result. No SQL is executed.
    response = client.post("/api/v1/admin/evidence/12/accept")
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "missing"
    session.scalar.assert_not_called()
    session.flush.assert_not_called()


@pytest.fixture
def admin_api_client():
    previous_overrides = app.dependency_overrides.copy()
    admin = User(
        id=uuid4(),
        email=f"review-api-admin-{uuid4().hex}@example.test",
        is_active=True,
        is_admin=True,
    )
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_db] = lambda: session
    app.dependency_overrides[get_coordinated_db] = lambda: session
    app.dependency_overrides[get_duplicate_review_db] = lambda: session
    app.dependency_overrides[get_current_user] = lambda: admin
    app.dependency_overrides[get_coordinated_current_user] = lambda: admin
    app.dependency_overrides[require_duplicate_review_admin] = lambda: admin
    try:
        with TestClient(app) as client:
            yield client, admin
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous_overrides)


def test_admin_can_list_pending_evidence_with_existing_filters(monkeypatch, admin_api_client):
    client, _admin = admin_api_client
    observed = {}
    item = {
        "evidence_id": 12,
        "competition_id": 5,
        "canonical_title": "Canonical title",
        "field_name": "category",
        "field_key": "ai",
        "category_name": "AI",
        "category_slug": "ai",
        "observed_value": {"name": "AI"},
        "evidence_excerpt": "AI event",
        "observed_at": datetime(2026, 1, 1, tzinfo=UTC),
        "source_url": "https://events.example.test/ai",
        "publisher": "Example Events",
    }

    def list_evidence(session, *, limit, field_name):
        observed.update(session=session, limit=limit, field_name=field_name)
        return [item]

    monkeypatch.setattr(review_router, "list_pending_evidence", list_evidence)

    response = client.get("/api/v1/admin/evidence?limit=25&field=category")

    assert response.status_code == 200
    assert response.json() == {
        "items": [{**item, "observed_at": "2026-01-01T00:00:00Z"}],
        "limit": 25,
        "field": "category",
    }
    assert observed["limit"] == 25
    assert observed["field_name"] == "category"


def test_admin_can_inspect_evidence_context_and_audit(monkeypatch, admin_api_client):
    client, _admin = admin_api_client
    detail = {
        "evidence": {
            "id": 12,
            "field_name": "title",
            "field_key": "",
            "category_name": None,
            "category_slug": None,
            "observed_value": {"title": "Candidate title"},
            "evidence_excerpt": "Candidate title",
            "confidence": None,
            "observed_at": datetime(2026, 1, 1, tzinfo=UTC),
            "review_state": "candidate",
            "reviewed_at": None,
        },
        "competition": {"id": 5, "title": "Canonical title", "is_published": False},
        "source": {
            "id": 9,
            "source_url": "https://events.example.test/event",
            "registry_source_id": "trusted-source",
        },
        "review_events": [
            {
                "id": uuid4(),
                "reviewer_user_id": uuid4(),
                "action": "accepted",
                "previous_state": "candidate",
                "new_state": "selected",
                "created_at": datetime(2026, 1, 2, tzinfo=UTC),
            }
        ],
    }
    monkeypatch.setattr(review_router, "get_evidence_detail", lambda _db, _id: detail)

    response = client.get("/api/v1/admin/evidence/12")

    assert response.status_code == 200
    assert response.json()["evidence"]["review_state"] == "candidate"
    assert response.json()["competition"]["is_published"] is False
    assert response.json()["source"]["registry_source_id"] == "trusted-source"
    assert response.json()["review_events"][0]["action"] == "accepted"


def test_review_detail_exposes_revision_for_acceptance(monkeypatch, admin_api_client):
    from app.models import Competition

    competition = Competition(
        id=5, title="Reviewed event", revision=7,
        is_published=False, publication_state="unpublished",
    )
    evidence = FieldEvidence(id=12, competition_id=5, source_id=9)
    session = MagicMock(spec=Session)
    session.get.side_effect = lambda model, identity: (
        evidence if model is FieldEvidence else competition
    )
    session.scalars.return_value.all.return_value = []
    detail = review_service.get_competition_detail(session, 5)
    assert detail["competition"]["revision"] == 7
    assert detail["competition"]["publication_state"] == "unpublished"
    # Exercise the actual evidence detail service and HTTP serialization.
    detail["sources"] = [{
        "id": 9, "source_url": "https://example.test/event", "evidence": [{
            "id": 12, "field_name": "title", "field_key": "",
            "category_name": None, "category_slug": None,
            "observed_value": {"title": "Reviewed event"},
            "evidence_excerpt": "Reviewed event", "confidence": None,
            "observed_at": datetime(2026, 1, 1, tzinfo=UTC),
            "review_state": "candidate", "reviewed_at": None,
        }],
    }]
    monkeypatch.setattr(review_service, "get_competition_detail", lambda *_: detail)
    app.dependency_overrides[get_db] = lambda: session
    client, _ = admin_api_client
    response = client.get("/api/v1/admin/evidence/12")
    assert response.status_code == 200
    assert response.json()["competition"]["revision"] == 7
    assert response.json()["competition"]["publication_state"] == "unpublished"
    session.commit.assert_not_called()
    session.flush.assert_not_called()


def test_evidence_detail_service_combines_context_without_database_access(monkeypatch):
    evidence = SimpleNamespace(id=12, competition_id=5, source_id=9)
    event = SimpleNamespace(
        id=uuid4(),
        reviewer_user_id=uuid4(),
        action="accepted",
        previous_state="candidate",
        new_state="selected",
        created_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    class FakeSession:
        def get(self, model, identity):
            assert identity == 12
            return evidence

        def scalars(self, _statement):
            return SimpleNamespace(all=lambda: [event])

    monkeypatch.setattr(
        review_service,
        "get_competition_detail",
        lambda _session, _competition_id: {
            "competition": {"id": 5, "title": "Canonical title"},
            "sources": [
                {
                    "id": 9,
                    "source_url": "https://events.example.test/event",
                    "registry_source_id": "trusted-source",
                    "evidence": [{"id": 12, "review_state": "selected"}],
                }
            ],
        },
    )

    detail = review_service.get_evidence_detail(FakeSession(), 12)

    assert detail["evidence"] == {"id": 12, "review_state": "selected"}
    assert detail["competition"] == {"id": 5, "title": "Canonical title"}
    assert detail["source"] == {
        "id": 9,
        "source_url": "https://events.example.test/event",
        "registry_source_id": "trusted-source",
    }
    assert detail["review_events"][0]["reviewer_user_id"] == event.reviewer_user_id


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/v1/admin/evidence"),
        ("get", "/api/v1/admin/evidence/12"),
        ("post", "/api/v1/admin/evidence/12/accept"),
        ("post", "/api/v1/admin/evidence/12/reject"),
    ],
)
@pytest.mark.parametrize("access,status_code", [("anonymous", 401), ("non_admin", 403)])
def test_evidence_review_endpoints_require_an_active_admin(
    admin_api_client, method, path, access, status_code
):
    client, _admin = admin_api_client
    if access == "anonymous":
        def anonymous_user():
            raise HTTPException(status_code=401, detail="Authentication required")

        app.dependency_overrides[get_current_user] = anonymous_user
        app.dependency_overrides[get_coordinated_current_user] = anonymous_user
    else:
        non_admin = User(
            id=uuid4(),
            email=f"review-api-user-{uuid4().hex}@example.test",
            is_active=True,
            is_admin=False,
        )
        app.dependency_overrides[get_current_user] = lambda: non_admin
        app.dependency_overrides[get_coordinated_current_user] = lambda: non_admin

    response = getattr(client, method)(path)

    assert response.status_code == status_code


@pytest.mark.parametrize("action,state", [("accept", "selected"), ("reject", "rejected")])
def test_review_mutations_use_authenticated_reviewer_not_request_data(
    monkeypatch, admin_api_client, action, state
):
    client, admin = admin_api_client
    received = {}
    evidence = SimpleNamespace(
        id=12,
        competition_id=5,
        field_name="title",
        field_key="",
        review_state=state,
        reviewed_at=datetime(2026, 1, 2, tzinfo=UTC),
    )

    def mutate(session, evidence_id, *, reviewer, expected_revision=None):
        if action == "accept":
            assert expected_revision == 3
        received.update(session=session, evidence_id=evidence_id, reviewer=reviewer)
        return evidence

    monkeypatch.setattr(review_router, f"{action}_evidence", mutate)

    response = client.post(
        f"/api/v1/admin/evidence/12/{action}",
        json={"reviewer_id": str(uuid4()), "expected_revision": 3},
    )

    assert response.status_code == 200
    assert response.json()["review_state"] == state
    assert received["evidence_id"] == 12
    assert received["reviewer"] is admin
    received["session"].commit.assert_called_once_with()
    received["session"].rollback.assert_not_called()


@pytest.mark.parametrize(
    "action,error,status_code",
    [
        ("accept", "evidence 12 was not found", 404),
        ("reject", "evidence 12 is already selected", 409),
        ("accept", "source source-1 is not registered", 403),
        ("accept", "evidence has an invalid canonical value", 422),
    ],
)
def test_review_mutations_map_service_errors(
    monkeypatch, admin_api_client, action, error, status_code
):
    client, _admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session

    def fail(*_args, **_kwargs):
        raise ReviewError(error)

    monkeypatch.setattr(review_router, f"{action}_evidence", fail)

    response = client.post(f"/api/v1/admin/evidence/12/{action}", json={"expected_revision": 3})

    assert response.status_code == status_code
    assert response.json()["detail"] == error
    session.rollback.assert_called_once_with()
    session.commit.assert_not_called()


@pytest.mark.parametrize("action", ["accept", "reject"])
def test_evidence_commit_failure_rolls_back_and_suppresses_details(
    monkeypatch, admin_api_client, action
):
    client, _ = admin_api_client
    session = MagicMock(spec=Session)
    session.commit.side_effect = RuntimeError("private exception details")
    app.dependency_overrides[get_coordinated_db] = lambda: session
    evidence = SimpleNamespace(
        id=12, competition_id=5, field_name="title", field_key="",
        review_state="selected" if action == "accept" else "rejected",
        reviewed_at=datetime(2026, 1, 2, tzinfo=UTC),
    )
    monkeypatch.setattr(review_router, f"{action}_evidence", lambda *a, **k: evidence)
    response = client.post(f"/api/v1/admin/evidence/12/{action}", json={"expected_revision": 3})
    assert response.status_code == 503
    assert response.json() == {"detail": "Evidence decision could not be recorded"}
    session.commit.assert_called_once_with()
    session.rollback.assert_called_once_with()


@pytest.mark.parametrize(
    "registry_error,status_code",
    [
        ("cannot load registry file", 503),
        ("registry validation failed closed due to malformed data", 503),
        ("source source-1 permission must be a table", 503),
        ("source source-1 is not registered", 403),
        ("source source-1 internal_review refused: permission denied", 403),
    ],
)
def test_registry_errors_map_to_server_or_authorization_status(
    monkeypatch, admin_api_client, registry_error, status_code
):
    client, _admin = admin_api_client

    def fail(*_args, **_kwargs):
        cause = RegistryError(registry_error)
        raise ReviewError(str(cause)) from cause

    monkeypatch.setattr(review_router, "accept_evidence", fail)

    response = client.post("/api/v1/admin/evidence/12/accept", json={"expected_revision": 3})

    assert response.status_code == status_code
    if status_code == 503:
        assert response.json()["detail"] == "Evidence review authorization registry is unavailable"
    else:
        assert response.json()["detail"] == registry_error


def test_duplicate_queue_and_detail_are_admin_protected_service_reads(
    monkeypatch, admin_api_client
):
    client, _admin = admin_api_client
    session = MagicMock(spec=Session)

    def fail_if_coordinated():
        raise AssertionError("GET duplicate endpoints must not acquire the writer gate")

    app.dependency_overrides[get_duplicate_review_db] = lambda: session
    app.dependency_overrides[get_coordinated_db] = fail_if_coordinated
    monkeypatch.setattr(review_router.duplicates, "pending_candidates", lambda db, **kw: {
        "items": [{"competition_a_id": 3, "competition_b_id": 9}], "has_more": False
    })
    monkeypatch.setattr(review_router.duplicates, "candidate_detail", lambda db, **kw: {
        "candidate": {"matching_signals": {"official_domain": True}},
        "competitions": [{"id": 3}, {"id": 9}], "history": [],
    })
    queue = client.get("/api/v1/admin/duplicates?limit=10&offset=0")
    detail = client.get("/api/v1/admin/duplicates/3/9")
    assert queue.status_code == detail.status_code == 200
    assert queue.json()["items"][0]["competition_b_id"] == 9
    assert detail.json()["candidate"]["matching_signals"]["official_domain"] is True
    session.commit.assert_not_called()


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", "/api/v1/admin/duplicates", None),
        ("get", "/api/v1/admin/duplicates/3/9", None),
        ("post", "/api/v1/admin/duplicates/3/9/classify", {
            "action": "classified_distinct", "reason": "different events",
            "expected_a_revision": 4, "expected_b_revision": 7,
            "expected_review_revision": 0,
            "assessment_digest": "dup-assess-v1:" + "a" * 64,
        }),
        ("post", "/api/v1/admin/duplicates/3/9/consolidate", {
            "survivor_competition_id": 9, "reason": "same event",
            "expected_a_revision": 4, "expected_b_revision": 7,
            "expected_review_revision": 1,
            "classification_event_id": "00000000-0000-0000-0000-000000000001",
            "impact_token": "dup-impact-v1:" + "b" * 64,
        }),
        ("post", "/api/v1/admin/duplicates/3/9/decision", {
            "action": "confirmed_distinct", "reason": "different events",
            "expected_a_revision": 4, "expected_b_revision": 7,
        }),
        ("post", "/api/v1/admin/duplicates/events/00000000-0000-0000-0000-000000000001/reverse", {
            "reason": "reverse", "expected_a_revision": 5, "expected_b_revision": 8,
            "expected_review_revision": 2,
            "impact_token": "dup-reversal-impact-v1:" + "c" * 64,
        }),
    ],
)
@pytest.mark.parametrize("access,status_code", [("anonymous", 401), ("non_admin", 403)])
def test_duplicate_routes_require_active_admin(
    admin_api_client, method, path, body, access, status_code
):
    client, _admin = admin_api_client
    if access == "anonymous":
        def anonymous_user():
            raise HTTPException(status_code=401, detail="Authentication required")
        app.dependency_overrides[get_current_user] = anonymous_user
        app.dependency_overrides[get_coordinated_current_user] = anonymous_user
        app.dependency_overrides[require_duplicate_review_admin] = anonymous_user
    else:
        user = User(id=uuid4(), email="non-admin@example.test", is_active=True, is_admin=False)
        app.dependency_overrides[get_current_user] = lambda: user
        app.dependency_overrides[get_coordinated_current_user] = lambda: user

        def forbidden_admin():
            raise HTTPException(status_code=403, detail="Admin access required")

        app.dependency_overrides[require_duplicate_review_admin] = forbidden_admin
    response = (
        getattr(client, method)(path, json=body)
        if body is not None
        else getattr(client, method)(path)
    )
    assert response.status_code == status_code


def test_duplicate_decision_requires_canonical_selection_before_service(
    monkeypatch, admin_api_client
):
    client, _admin = admin_api_client
    called = []
    monkeypatch.setattr(review_router.duplicates, "decide", lambda *_a, **_k: called.append(True))
    response = client.post("/api/v1/admin/duplicates/3/9/decision", json={
        "action": "confirmed_same", "reason": "same opportunity",
        "expected_a_revision": 4, "expected_b_revision": 7,
    })
    assert response.status_code == 422
    assert called == []


def test_deprecated_duplicate_decision_returns_409_and_rolls_back(
    monkeypatch, admin_api_client
):
    client, _admin = admin_api_client
    session = MagicMock(spec=Session)
    session.info = {}
    session.in_transaction.return_value = True
    monkeypatch.setattr(review_router.duplicates, "guard_canonical_entry", lambda *_: None)
    monkeypatch.setattr(review_router.duplicates, "require_coordination", lambda *_: None)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    response = client.post("/api/v1/admin/duplicates/3/9/decision", json={
        "action": "confirmed_same",
        "reason": "reviewed source identity and dates",
        "expected_a_revision": 4,
        "expected_b_revision": 7,
        "canonical_competition_id": 9,
    })
    assert response.status_code == 409
    assert "deprecated" in response.json()["detail"].lower()
    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_duplicate_classify_forwards_contract_and_commits(monkeypatch, admin_api_client):
    client, admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    observed = {}
    prior_event_id = uuid4()
    event = SimpleNamespace(id=uuid4(), action="classified_same", pair_review_revision=2)
    digest = "dup-assess-v1:" + "d" * 64

    def classify(db, **kwargs):
        observed.update(db=db, **kwargs)
        return event

    monkeypatch.setattr(review_router.duplicates, "classify", classify)
    response = client.post("/api/v1/admin/duplicates/3/9/classify", json={
        "action": "classified_same",
        "reason": "same edition and official target",
        "expected_a_revision": 4,
        "expected_b_revision": 7,
        "expected_review_revision": 1,
        "expected_classification_event_id": str(prior_event_id),
        "assessment_digest": digest,
    })
    assert response.status_code == 200
    assert response.json() == {
        "status": "recorded",
        "event_id": str(event.id),
        "action": "classified_same",
        "pair_review_revision": 2,
    }
    assert observed["admin"] is admin
    assert observed["expected_a"] == 4
    assert observed["expected_b"] == 7
    assert observed["expected_review_revision"] == 1
    assert observed["expected_classification_event_id"] == prior_event_id
    assert observed["assessment_digest"] == digest
    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_duplicate_consolidate_forwards_contract_and_commits(monkeypatch, admin_api_client):
    client, admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    observed = {}
    classification_id = uuid4()
    event = SimpleNamespace(id=uuid4(), action="consolidated", pair_review_revision=3)
    impact_token = "dup-impact-v1:" + "e" * 64

    def consolidate(db, **kwargs):
        observed.update(db=db, **kwargs)
        return event

    monkeypatch.setattr(review_router.duplicates, "consolidate", consolidate)
    response = client.post("/api/v1/admin/duplicates/3/9/consolidate", json={
        "survivor_competition_id": 9,
        "reason": "keep published canonical entry",
        "expected_a_revision": 4,
        "expected_b_revision": 7,
        "expected_review_revision": 2,
        "classification_event_id": str(classification_id),
        "impact_token": impact_token,
    })
    assert response.status_code == 200
    assert response.json() == {
        "status": "recorded",
        "event_id": str(event.id),
        "action": "consolidated",
        "pair_review_revision": 3,
    }
    assert observed["admin"] is admin
    assert observed["survivor_id"] == 9
    assert observed["expected_a"] == 4
    assert observed["expected_b"] == 7
    assert observed["expected_review_revision"] == 2
    assert observed["classification_event_id"] == classification_id
    assert observed["impact_token"] == impact_token
    session.commit.assert_called_once()
    session.rollback.assert_not_called()


def test_duplicate_mutation_maps_coordination_error_to_503(monkeypatch, admin_api_client):
    client, _admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session

    def fail_coord(*_args, **_kwargs):
        raise CoordinationError(Failure.TIMEOUT)

    monkeypatch.setattr(review_router.duplicates, "classify", fail_coord)
    response = client.post("/api/v1/admin/duplicates/3/9/classify", json={
        "action": "classified_distinct",
        "reason": "separate tracks",
        "expected_a_revision": 4,
        "expected_b_revision": 7,
        "expected_review_revision": 0,
        "assessment_digest": "dup-assess-v1:" + "f" * 64,
    })
    assert response.status_code == 503
    assert response.json() == {"detail": Failure.TIMEOUT.value}
    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_duplicate_stale_conflict_rolls_back_without_retry(monkeypatch, admin_api_client):
    client, _admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    calls = []

    def stale(*_args, **_kwargs):
        calls.append(True)
        raise review_router.duplicates.DuplicateConflict(
            "one or both competition revisions are stale"
        )

    monkeypatch.setattr(review_router.duplicates, "classify", stale)
    response = client.post("/api/v1/admin/duplicates/3/9/classify", json={
        "action": "classified_same",
        "reason": "same",
        "expected_a_revision": 4,
        "expected_b_revision": 7,
        "expected_review_revision": 0,
        "assessment_digest": "dup-assess-v1:" + "a" * 64,
    })
    assert response.status_code == 409
    assert calls == [True]
    session.rollback.assert_called_once()
    session.commit.assert_not_called()


def test_duplicate_reversal_forwards_revisions_and_commits(monkeypatch, admin_api_client):
    client, admin = admin_api_client
    session = MagicMock(spec=Session)
    app.dependency_overrides[get_coordinated_db] = lambda: session
    observed = {}
    event_id = uuid4()
    event = SimpleNamespace(id=uuid4(), action="reversed", pair_review_revision=4)
    impact_token = "dup-reversal-impact-v1:" + "1" * 64

    def reverse(db, **kwargs):
        observed.update(db=db, **kwargs)
        return event

    monkeypatch.setattr(review_router.duplicates, "reverse", reverse)
    response = client.post(f"/api/v1/admin/duplicates/events/{event_id}/reverse", json={
        "reason": "restore separate listings",
        "expected_a_revision": 5,
        "expected_b_revision": 8,
        "expected_review_revision": 3,
        "impact_token": impact_token,
    })
    assert response.status_code == 200
    assert response.json()["pair_review_revision"] == 4
    assert observed["event_id"] == event_id and observed["admin"] is admin
    assert observed["expected_a"] == 5 and observed["expected_b"] == 8
    assert observed["expected_review_revision"] == 3
    assert observed["impact_token"] == impact_token
    session.commit.assert_called_once()


def test_duplicate_reversal_requires_impact_token(admin_api_client):
    client, _admin = admin_api_client
    event_id = uuid4()
    response = client.post(f"/api/v1/admin/duplicates/events/{event_id}/reverse", json={
        "reason": "restore separate listings",
        "expected_a_revision": 5,
        "expected_b_revision": 8,
        "expected_review_revision": 3,
    })
    assert response.status_code == 422
