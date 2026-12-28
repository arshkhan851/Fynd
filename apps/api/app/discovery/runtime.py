"""Explicit supervised manual/scheduled execution; no scheduler or automatic retries."""

import time
from dataclasses import dataclass

from app.competition_coordination import CoordinationError, enroll_session
from app.discovery.execution import _validate_source_ids
from app.discovery.parent_validation import validated_candidates
from app.discovery.persistence import persist_candidates
from app.discovery.registry import RegistryError, authorize_source_execution
from app.discovery.schedule_store import (
    ScheduleStore,
    StaleClaim,
    complete,
    configure_transaction,
    fence,
)
from app.discovery.supervisor import WorkerFailure, WorkerSettings, run_worker


@dataclass(frozen=True)
class RuntimeOutcome:
    source_id: str
    status: str
    category: str | None = None
    discovered: int = 0
    existing: int = 0


def execute_discovery(
    session_factory, source_ids, *, trigger="manual", scheduled_enabled=False, settings=None,
):
    """Run selected sources. Scheduled work needs deliberate enablement AND registry grants.

    Each claim commits before a worker starts. Each result uses a fresh transaction;
    candidate writes and fenced completion commit together. No supplied session can
    accidentally keep a transaction open across a remote call.
    """
    selected = _validate_source_ids(source_ids)
    if trigger not in {"manual", "scheduled"}:
        raise ValueError("unsupported execution trigger")
    if trigger == "scheduled" and scheduled_enabled is not True:
        raise ValueError("scheduled execution requires explicit operational enablement")
    settings = settings or WorkerSettings()
    deadline = time.monotonic() + settings.limits.batch_seconds
    store = ScheduleStore(session_factory)
    results = []
    cleanup_failed = False
    auth_env = {}
    if settings.kaggle_api_token:
        auth_env["KAGGLE_API_TOKEN"] = settings.kaggle_api_token
    for source_id in selected:
        claim = None
        stage = "execution_failed"
        try:
            if cleanup_failed:
                results.append(RuntimeOutcome(source_id, "not_started", "cleanup_failed"))
                continue
            if time.monotonic() >= deadline:
                results.append(RuntimeOutcome(source_id, "not_started", "batch_timeout"))
                continue
            source_deadline = min(deadline, time.monotonic() + settings.limits.source_seconds)
            source = authorize_source_execution(source_id, trigger=trigger, environ=auth_env)
            if trigger == "scheduled":
                claim = store.claim(source_id, source.use["frequency"],
                                    settings.limits.source_seconds + 30
                                    + settings.limits.termination_seconds)
                if claim is None:
                    results.append(RuntimeOutcome(source_id, "not_due_or_claimed"))
                    continue
            response = run_worker(source_id, trigger=trigger, settings=settings,
                                  batch_deadline=source_deadline)
            if response.outcome != "success":
                if response.outcome in {"unauthorized", "not_found"}:
                    raise RegistryError("worker authorization denied")
                raise WorkerFailure(response.failure_category)
            stage = "validation_failed"
            current = authorize_source_execution(source_id, trigger=trigger, environ=auth_env)
            if source != current:
                raise RegistryError("source configuration changed during discovery")
            candidates = validated_candidates(response, current)
            if time.monotonic() >= source_deadline:
                raise WorkerFailure("timeout")
            stage = "persistence_failed"
            with session_factory() as session:
                try:
                    enroll_session(session)
                    configure_transaction(session)
                    if claim is not None:
                        fence(session, claim)
                    # Reauthorize after obtaining the fence, immediately before persistence.
                    final = authorize_source_execution(source_id, trigger=trigger, environ=auth_env)
                    if final != current:
                        raise RegistryError("source changed before persistence")
                    summary = persist_candidates(
                        session, candidates, set(final.access["allowed_hosts"]),
                        registry_source_id=source_id,
                    )
                    if summary.failed or (
                        candidates and not (summary.discovered or summary.existing)
                    ):
                        raise ValueError("candidate persistence did not succeed")
                    status = "succeeded" if summary.discovered or not candidates else "existing"
                    if claim is not None:
                        complete(session, claim, status)
                    session.commit()
                except BaseException:
                    if session.in_transaction():
                        session.rollback()
                    raise
            results.append(RuntimeOutcome(source_id, status, discovered=summary.discovered,
                                          existing=summary.existing))
        except CoordinationError:
            if claim is not None:
                try:
                    store.fail(claim, stage)
                except Exception:
                    pass
            raise
        except StaleClaim:
            results.append(RuntimeOutcome(source_id, "stale", "interrupted"))
        except Exception as error:
            category = "authorization_denied" if isinstance(error, RegistryError) else stage
            reported_category = error.category if isinstance(error, WorkerFailure) else category
            cleanup_failed = isinstance(error, WorkerFailure) and error.category == "cleanup_failed"
            status = "unauthorized" if category == "authorization_denied" else "failed"
            if claim is not None:
                try:
                    if not store.fail(claim, category):
                        status = "stale"
                except Exception:
                    # Leave the durable claim for expiry recovery; never report success.
                    category = "failure_recording_failed"
                    reported_category = category
            results.append(RuntimeOutcome(source_id, status, reported_category))
    return tuple(results)
