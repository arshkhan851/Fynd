"""Guarded PostgreSQL verification. Existing guard runs before any connection.

Requires the existing scheduling migration to have been applied by an authorized operator.
These tests do not create or migrate schemas. All created data has unique fixture identities.
"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest

pytestmark = pytest.mark.integration


@pytest.fixture
def pg(monkeypatch):
    from integration_database_guard import guard_isolated_postgres_integration_tests

    guard_isolated_postgres_integration_tests()
    from sqlalchemy import delete, select

    from app.database import SessionLocal
    from app.discovery import persistence, runtime
    from app.models import (
        Competition,
        CompetitionSource,
        DiscoveryScheduleState,
        FieldEvidence,
        SourcePublisher,
    )

    source_id = "schedule-fixture-" + uuid4().hex
    source = SimpleNamespace(
        id=source_id, homepage_url=f"https://events.example.test/{source_id}",
        adapter="fixture", publisher_name=source_id, source_kind="aggregator",
        access={"method": "html", "allowed_hosts": ["example.test"]},
        use={"frequency": "hourly", "fields": ["title"]},
    )
    def authorize(requested, *args, **kwargs):
        assert requested == source_id
        return source

    monkeypatch.setattr(runtime, "authorize_source_execution", authorize)
    monkeypatch.setattr(persistence, "authorize_source_operation", authorize)
    try:
        yield SessionLocal, source
    finally:
        with SessionLocal() as session, session.begin():
            ids = list(session.scalars(select(CompetitionSource.competition_id).where(
                CompetitionSource.registry_source_id == source_id)))
            if ids:
                session.execute(delete(FieldEvidence).where(FieldEvidence.competition_id.in_(ids)))
                session.execute(delete(CompetitionSource).where(
                    CompetitionSource.registry_source_id == source_id))
                session.execute(delete(Competition).where(Competition.id.in_(ids)))
            session.execute(delete(SourcePublisher).where(SourcePublisher.name == source_id))
            session.execute(delete(DiscoveryScheduleState).where(
                DiscoveryScheduleState.source_id == source_id))


def test_concurrent_first_claim_has_one_owner(pg):
    from app.discovery.schedule_store import ScheduleStore

    sessions, source = pg
    barrier = Barrier(2)
    def claim():
        barrier.wait(timeout=5)
        return ScheduleStore(sessions).claim(source.id, "hourly", 152)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        results = [future.result(timeout=15) for future in futures]
    assert sum(result is not None for result in results) == 1
    assert next(result for result in results if result).generation == 1


def test_concurrent_existing_due_claim_has_one_new_owner(pg):
    from datetime import timedelta

    from sqlalchemy import func, update

    from app.discovery.schedule_store import ScheduleStore
    from app.models import DiscoveryScheduleState as State

    sessions, source = pg
    store = ScheduleStore(sessions)
    previous = store.claim(source.id, "hourly", 152)
    assert store.fail(previous, "execution_failed")
    with sessions() as session, session.begin():
        session.execute(update(State).where(State.source_id == source.id).values(
            last_attempt_at=func.clock_timestamp() - timedelta(hours=2)))
    barrier = Barrier(2)

    def compete():
        barrier.wait(timeout=5)
        return ScheduleStore(sessions).claim(source.id, "hourly", 152)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(compete) for _ in range(2)]
        results = [f.result(timeout=15) for f in futures]
    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert winners[0].generation == previous.generation + 1
    assert winners[0].run_id != previous.run_id
    assert store.claim(source.id, "hourly", 152) is None
    assert not store.recover(source.id)


@pytest.mark.parametrize("offset_microseconds", [-1, 0, 1])
def test_exact_lease_boundary_uses_postgres_predicates(pg, monkeypatch, offset_microseconds):
    from datetime import timedelta

    from sqlalchemy import DateTime, literal

    from app.discovery import schedule_store
    from app.models import DiscoveryScheduleState as State

    sessions, source = pg
    store = schedule_store.ScheduleStore(sessions)
    claim = store.claim(source.id, "hourly", 152)
    with sessions() as session:
        expiry = session.get(State, source.id).lease_expires_at
    instant = expiry + timedelta(microseconds=offset_microseconds)
    # Freeze only the clock expression, not the real PostgreSQL comparisons/updates.
    monkeypatch.setattr(schedule_store, "func", SimpleNamespace(
        clock_timestamp=lambda: literal(instant, type_=DateTime(timezone=True))))
    if offset_microseconds < 0:
        with sessions() as session, session.begin():
            schedule_store.fence(session, claim)
        assert not store.recover(source.id)
        assert store.claim(source.id, "hourly", 152) is None
    else:
        with pytest.raises(schedule_store.StaleClaim), sessions() as session, session.begin():
            schedule_store.fence(session, claim)
        with pytest.raises(schedule_store.StaleClaim), sessions() as session, session.begin():
            schedule_store.complete(session, claim, "succeeded")
        assert not store.fail(claim, "execution_failed")
        assert store.recover(source.id)
        with sessions() as session:
            state = session.get(State, source.id)
            assert state.status == "interrupted" and state.current_run_id is None


@pytest.mark.parametrize("revoke_after_worker", [False, True])
def test_authorization_denial_or_revocation_prevents_persistence(
    pg, monkeypatch, revoke_after_worker,
):
    from sqlalchemy import select

    from app.discovery import runtime
    from app.discovery.registry import RegistryError
    from app.discovery.worker_protocol import WorkerResponse
    from app.models import CompetitionSource, DiscoveryScheduleState

    sessions, source = pg
    worker_calls = []

    def deny(*args, **kwargs):
        raise RegistryError("fixture revoked permission")

    def worker(*args, **kwargs):
        worker_calls.append(True)
        monkeypatch.setattr(runtime, "authorize_source_execution", deny)
        return WorkerResponse(
            1, str(uuid4()), source.id, "authorized_html", "success", source_text="Demo",
            observations=({"field": "title", "value": "Demo", "evidence": "Demo"},))

    monkeypatch.setattr(runtime, "run_worker", worker)
    if not revoke_after_worker:
        monkeypatch.setattr(runtime, "authorize_source_execution", deny)
    outcome, = runtime.execute_discovery(
        sessions, [source.id], trigger="scheduled", scheduled_enabled=True)
    assert outcome.status == "unauthorized"
    assert len(worker_calls) == int(revoke_after_worker)
    with sessions() as session:
        assert session.scalar(select(CompetitionSource).where(
            CompetitionSource.registry_source_id == source.id)) is None
        state = session.get(DiscoveryScheduleState, source.id)
        if revoke_after_worker:
            assert state.status == "unauthorized" and state.last_attempt_at is not None
            assert state.current_run_id is None and state.failure_category == "authorization_denied"
        else:
            assert state is None


@pytest.mark.parametrize("commit", [False, True])
def test_manual_executor_keeps_parent_transaction_ownership(pg, monkeypatch, commit):
    from sqlalchemy import select

    from app.discovery import execution
    from app.discovery.candidates import TextObservation
    from app.discovery.orchestration import AuthorizedExtractionResult
    from app.models import CompetitionSource, DiscoveryScheduleState

    sessions, source = pg
    monkeypatch.setattr(execution, "authorize_source_execution", lambda *a, **k: source)
    with sessions() as session:
        def prepare(*args, **kwargs):
            assert not session.in_transaction()
            return AuthorizedExtractionResult(
                registry_source_id=source.id, source_url=source.homepage_url,
                publisher_name=source.publisher_name, source_kind=source.source_kind,
                allowed_hosts=("example.test",),
                observations={"title": TextObservation("Demo", "Demo")},
                source_text="Demo")

        monkeypatch.setattr(execution, "prepare_html", prepare)
        result = execution.execute_selected_sources(session, [source.id], ollama_client=object())
        assert result.outcomes[0].status == "succeeded"
        assert session.in_transaction()
        if commit:
            session.commit()
        else:
            session.rollback()
    with sessions() as session:
        persisted = session.scalar(select(CompetitionSource).where(
            CompetitionSource.registry_source_id == source.id))
        assert (persisted is not None) == commit
        assert session.get(DiscoveryScheduleState, source.id) is None


def test_recovery_frequency_and_stale_token_fencing(pg):
    from datetime import timedelta

    from sqlalchemy import func, update

    from app.discovery.schedule_store import ScheduleStore, StaleClaim, complete, fence
    from app.models import DiscoveryScheduleState as State

    sessions, source = pg
    store = ScheduleStore(sessions)
    first = store.claim(source.id, "hourly", 152)
    with sessions() as session, session.begin():
        session.execute(update(State).where(State.source_id == source.id).values(
            lease_expires_at=func.clock_timestamp() - timedelta(seconds=1)))
    assert store.recover(source.id)
    assert store.claim(source.id, "hourly", 152) is None  # Interrupted attempt counts.
    with sessions() as session, session.begin():
        session.execute(update(State).where(State.source_id == source.id).values(
            last_attempt_at=func.clock_timestamp() - timedelta(hours=2)))
    second = store.claim(source.id, "hourly", 152)
    assert second.generation == first.generation + 1
    assert second.run_id != first.run_id
    assert not store.fail(first, "execution_failed")
    with sessions() as session, session.begin(), pytest.raises(StaleClaim):
        fence(session, first)
    with sessions() as session, session.begin(), pytest.raises(StaleClaim):
        complete(session, first, "succeeded")


def test_worker_losing_lease_cannot_persist_or_overwrite_new_claim(pg, monkeypatch):
    from datetime import timedelta

    from sqlalchemy import func, select, update

    from app.discovery import runtime
    from app.discovery.schedule_store import ScheduleStore
    from app.discovery.worker_protocol import WorkerResponse
    from app.models import CompetitionSource
    from app.models import DiscoveryScheduleState as State

    sessions, source = pg
    replacement = []

    def interrupted_worker(*args, **kwargs):
        with sessions() as session, session.begin():
            session.execute(update(State).where(State.source_id == source.id).values(
                lease_expires_at=func.clock_timestamp() - timedelta(seconds=1),
                last_attempt_at=func.clock_timestamp() - timedelta(hours=2)))
        store = ScheduleStore(sessions)
        assert store.recover(source.id)
        replacement.append(store.claim(source.id, "hourly", 152))
        return WorkerResponse(
            1, str(uuid4()), source.id, "authorized_html", "success", source_text="Demo",
            observations=({"field": "title", "value": "Demo", "evidence": "Demo"},),
        )

    monkeypatch.setattr(runtime, "run_worker", interrupted_worker)
    outcome, = runtime.execute_discovery(
        sessions, [source.id], trigger="scheduled", scheduled_enabled=True,
    )
    assert outcome.status == "stale"
    with sessions() as session:
        state = session.get(State, source.id)
        assert state.current_run_id == replacement[0].run_id
        assert state.status == "running"
        assert session.scalar(select(CompetitionSource).where(
            CompetitionSource.registry_source_id == source.id)) is None


@pytest.mark.parametrize("failure_point", [None, "completion", "persistence"])
def test_candidate_and_completion_are_atomic_and_attempt_survives_rollback(
    pg, monkeypatch, failure_point,
):
    from sqlalchemy import select

    from app.discovery import runtime
    from app.discovery.worker_protocol import WorkerResponse
    from app.models import Competition, CompetitionSource, DiscoveryScheduleState, FieldEvidence

    sessions, source = pg
    response = WorkerResponse(
        1, str(uuid4()), source.id, "authorized_html", "success", source_text="Demo",
        observations=({"field": "title", "value": "Demo", "evidence": "Demo"},),
    )
    monkeypatch.setattr(runtime, "run_worker", lambda *a, **k: response)
    real_complete = runtime.complete
    if failure_point == "completion":
        def fail(*args):
            real_complete(*args)
            raise RuntimeError("fixture completion failure")
        monkeypatch.setattr(runtime, "complete", fail)
    elif failure_point == "persistence":
        real_persist = runtime.persist_candidates

        def fail_persistence(*args, **kwargs):
            summary = real_persist(*args, **kwargs)
            assert summary.discovered == 1
            raise RuntimeError("fixture failure after candidate writes")

        monkeypatch.setattr(runtime, "persist_candidates", fail_persistence)
    outcome, = runtime.execute_discovery(
        sessions, [source.id], trigger="scheduled", scheduled_enabled=True,
    )
    with sessions() as session:
        state = session.get(DiscoveryScheduleState, source.id)
        assert state.last_attempt_at is not None
        assert state.current_run_id is None
        sources = list(session.scalars(select(CompetitionSource).where(
            CompetitionSource.registry_source_id == source.id)))
        if failure_point:
            assert outcome.status == state.status == "failed"
            assert state.last_success_at is None
            assert sources == []
        else:
            assert outcome.status == state.status == "succeeded"
            assert state.last_success_at >= state.last_attempt_at
            assert len(sources) == 1
            competition = session.get(Competition, sources[0].competition_id)
            assert competition.is_published is False
            assert competition.title is None
            evidence = session.scalar(select(FieldEvidence).where(
                FieldEvidence.source_id == sources[0].id))
            assert evidence.review_state == "candidate" and evidence.evidence_excerpt == "Demo"
    if not failure_point:
        repeated, = runtime.execute_discovery(sessions, [source.id])
        assert repeated.status == "existing"
