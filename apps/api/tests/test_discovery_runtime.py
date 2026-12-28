from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from app.discovery import runtime
from app.discovery.parent_validation import validated_candidates
from app.discovery.persistence import DiscoverySummary
from app.discovery.registry import RegistryError
from app.discovery.supervisor import WorkerFailure
from app.discovery.worker_protocol import WorkerResponse


def source(name="fixture", method="html"):
    return SimpleNamespace(
        id=name, adapter="app.discovery.kaggle" if name == "kaggle" else "fixture",
        homepage_url="https://events.example.test/event", publisher_name="Trusted",
        source_kind="aggregator", use={"frequency": "hourly", "fields": ["title"]},
        access={"method": method, "allowed_hosts": ["example.test"]},
    )


def response(name="fixture"):
    return WorkerResponse(
        1, str(uuid4()), name, "authorized_html", "success", source_text="Demo",
        observations=({"field": "title", "value": "Demo", "evidence": "Demo"},),
    )


def test_parent_revalidates_grounding_and_derives_provenance():
    candidate, = validated_candidates(response(), source())
    assert candidate.publisher_name == "Trusted"
    assert candidate.title_excerpt == "Demo"
    assert candidate.source_url == source().homepage_url
    bad = response()
    object.__setattr__(bad, "source_text", "unrelated")
    with pytest.raises(ValueError):
        validated_candidates(bad, source())


def test_parent_rejects_structurally_valid_but_unauthorized_kaggle_host():
    data = WorkerResponse(1, str(uuid4()), "kaggle", "kaggle_official_client", "success",
                          candidates=({"title": "Demo", "source_url": "https://evil.test/x",
                                       "external_id": None},))
    with pytest.raises(ValueError):
        validated_candidates(data, source("kaggle", "official_client"))


def test_operational_enablement_and_authorization_precede_claims(monkeypatch):
    monkeypatch.setattr(runtime, "authorize_source_execution",
                        lambda *a, **k: (_ for _ in ()).throw(RegistryError("denied")))
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: pytest.fail("worker ran"))
    def factory():
        pytest.fail("database session opened")
    with pytest.raises(ValueError, match="enablement"):
        runtime.execute_discovery(factory, ["fixture"], trigger="scheduled")
    result = runtime.execute_discovery(factory, ["fixture"], trigger="scheduled",
                                       scheduled_enabled=True)
    assert result[0].status == "unauthorized"


def test_remote_work_outside_transactions_and_failure_isolation(monkeypatch):
    events = []
    active = False

    class FakeSession:
        def __enter__(self):
            events.append("session")
            return self

        def __exit__(self, *args):
            pass

        def in_transaction(self):
            return active

        def commit(self):
            nonlocal active
            active = False
            events.append("commit")

        def rollback(self):
            nonlocal active
            active = False

    def enroll(session):
        nonlocal active
        active = True

    def work(name, **kwargs):
        assert not active
        events.append("worker:" + name)
        if name == "first":
            raise WorkerFailure("timeout")
        return response(name)

    monkeypatch.setattr(runtime, "authorize_source_execution", lambda name, **k: source(name))
    monkeypatch.setattr(runtime, "run_worker", work)
    monkeypatch.setattr(runtime, "enroll_session", enroll)
    monkeypatch.setattr(runtime, "configure_transaction", lambda session: None)
    monkeypatch.setattr(runtime, "persist_candidates",
                        lambda *a, **k: DiscoverySummary(discovered=1))
    result = runtime.execute_discovery(FakeSession, ["first", "second"])
    assert [r.status for r in result] == ["failed", "succeeded"]
    assert result[0].category == "timeout"
    assert events == ["worker:first", "worker:second", "session", "commit"]


def test_revocation_after_worker_prevents_any_persistence(monkeypatch):
    calls = 0

    def authorize(name, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RegistryError("revoked")
        return source(name)

    monkeypatch.setattr(runtime, "authorize_source_execution", authorize)
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: response())
    result = runtime.execute_discovery(lambda: pytest.fail("DB opened"), ["fixture"])
    assert result[0].status == "unauthorized"


@pytest.mark.parametrize("stale", [False, True])
def test_fence_precedes_persistence_and_failure_record_uses_fresh_transaction(monkeypatch, stale):
    events = []
    active = False
    claim = object()

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def in_transaction(self):
            return active

        def commit(self):
            nonlocal active
            active = False
            events.append("commit")

        def rollback(self):
            nonlocal active
            active = False
            events.append("rollback")

    def enroll(session):
        nonlocal active
        active = True

    class Store:
        def __init__(self, factory):
            pass

        def claim(self, *args):
            assert not active
            return claim

        def fail(self, token, category):
            assert not active and token is claim
            events.append("record_failure")
            return True

    def fence(session, token):
        assert active and token is claim
        events.append("fence")
        if stale:
            raise runtime.StaleClaim()

    def persist(*args, **kwargs):
        events.append("persist")
        return DiscoverySummary(failed=1)

    monkeypatch.setattr(runtime, "ScheduleStore", Store)
    monkeypatch.setattr(runtime, "authorize_source_execution", lambda name, **k: source(name))
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: response())
    monkeypatch.setattr(runtime, "enroll_session", enroll)
    monkeypatch.setattr(runtime, "configure_transaction", lambda session: None)
    monkeypatch.setattr(runtime, "fence", fence)
    monkeypatch.setattr(runtime, "persist_candidates", persist)
    result, = runtime.execute_discovery(Session, ["fixture"], trigger="scheduled",
                                        scheduled_enabled=True)
    assert result.status == ("stale" if stale else "failed")
    assert events == (["fence", "rollback"] if stale else
                      ["fence", "persist", "rollback", "record_failure"])


def test_cleanup_failure_stops_remaining_workers(monkeypatch):
    calls = []

    def work(name, **kwargs):
        calls.append(name)
        raise WorkerFailure("cleanup_failed")

    monkeypatch.setattr(runtime, "authorize_source_execution", lambda name, **k: source(name))
    monkeypatch.setattr(runtime, "run_worker", work)
    results = runtime.execute_discovery(lambda: pytest.fail("DB opened"), ["first", "second"])
    assert calls == ["first"]
    assert [r.status for r in results] == ["failed", "not_started"]
    assert all(r.category == "cleanup_failed" for r in results)


def test_batch_deadline_stops_dispatch_without_claim_or_database(monkeypatch):
    ticks = iter([0, 600, 600])
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(runtime, "authorize_source_execution",
                        lambda *a, **k: pytest.fail("authorization after batch deadline"))
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: pytest.fail("worker ran"))
    results = runtime.execute_discovery(lambda: pytest.fail("DB opened"), ["first", "second"])
    assert all(r.status == "not_started" and r.category == "batch_timeout" for r in results)


def test_successful_empty_kaggle_discovery_is_not_a_persistence_failure(monkeypatch):
    session = MagicMock()
    session.__enter__.return_value = session
    data = WorkerResponse(1, str(uuid4()), "kaggle", "kaggle_official_client", "success",
                          candidates=())
    monkeypatch.setattr(runtime, "authorize_source_execution",
                        lambda *a, **k: source("kaggle", "official_client"))
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: data)
    monkeypatch.setattr(runtime, "enroll_session", lambda session: None)
    monkeypatch.setattr(runtime, "configure_transaction", lambda session: None)
    monkeypatch.setattr(runtime, "persist_candidates", lambda *a, **k: DiscoverySummary())
    outcome, = runtime.execute_discovery(lambda: session, ["kaggle"])
    assert outcome.status == "succeeded"
    assert outcome.discovered == outcome.existing == 0


def test_coordination_error_escapes_without_running_next_source(monkeypatch):
    from app.competition_coordination import CoordinationError, Failure

    calls = []
    rolled_back = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def in_transaction(self):
            return True

        def rollback(self):
            rolled_back.append(True)

    def fail_enroll(session):
        raise CoordinationError(Failure.TIMEOUT)

    def work(name, **kwargs):
        calls.append(name)
        return response(name)

    monkeypatch.setattr(runtime, "authorize_source_execution", lambda name, **k: source(name))
    monkeypatch.setattr(runtime, "run_worker", work)
    monkeypatch.setattr(runtime, "enroll_session", fail_enroll)
    with pytest.raises(CoordinationError, match=Failure.TIMEOUT):
        runtime.execute_discovery(FakeSession, ["first", "second"])
    assert calls == ["first"]
    assert rolled_back == [True]
