"""PostgreSQL scheduling cursor operations, each owning a short transaction."""

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.discovery.scheduling import frequency_interval
from app.models import DiscoveryScheduleState as State


class StaleClaim(RuntimeError):
    pass


@dataclass(frozen=True)
class Claim:
    source_id: str
    run_id: UUID
    generation: int


def configure_transaction(session):
    if session.get_bind().dialect.name != "postgresql":
        raise RuntimeError("scheduling requires PostgreSQL")
    session.execute(text("SET LOCAL lock_timeout = '5s'"))
    session.execute(text("SET LOCAL statement_timeout = '10s'"))


def _token(claim):
    return (
        State.source_id == claim.source_id, State.status == "running",
        State.current_run_id == claim.run_id, State.claim_generation == claim.generation,
    )


def fence(session, claim):
    """Hold the source row lock through candidate writes AND terminal state commit."""
    row = session.scalar(select(State).where(*_token(claim)).with_for_update())
    # Fetch clock AFTER acquiring the row lock, not at transaction start.
    now = session.scalar(select(func.clock_timestamp()))
    if row is None or row.lease_expires_at <= now:
        raise StaleClaim("claim is no longer live")


def complete(session, claim, status):
    if status not in {"succeeded", "existing"}:
        raise ValueError("invalid completion state")
    changed = session.execute(
        update(State).where(*_token(claim), State.lease_expires_at > func.clock_timestamp())
        .values(status=status, current_run_id=None, lease_expires_at=None,
                failure_category=None, last_success_at=func.clock_timestamp())
        .returning(State.source_id)
    ).scalar_one_or_none()
    if changed is None:
        raise StaleClaim("claim expired during persistence")


class ScheduleStore:
    def __init__(self, session_factory):
        self.sessions = session_factory

    def claim(self, source_id, frequency, lease_seconds):
        interval = frequency_interval(frequency)
        if not 0 < lease_seconds <= 3600:
            raise ValueError("lease duration must be positive and at most one hour")
        run_id = uuid4()
        with self.sessions() as session, session.begin():
            configure_transaction(session)
            # Conflict handling serializes first-row creation without a separate advisory lock.
            session.execute(insert(State).values(source_id=source_id)
                            .on_conflict_do_nothing(index_elements=[State.source_id]))
            recovered = session.execute(
                update(State).where(State.source_id == source_id, State.status == "running",
                                    State.lease_expires_at <= func.clock_timestamp())
                .values(status="interrupted", failure_category="interrupted",
                        current_run_id=None, lease_expires_at=None)
                .returning(State.source_id)
            ).scalar_one_or_none()
            if recovered is not None:
                # Recovery never retries. A later explicit invocation may acquire a new claim.
                return None
            now = session.scalar(select(func.clock_timestamp()))
            generation = session.execute(
                update(State).where(
                    State.source_id == source_id, State.status != "running",
                    or_(State.last_attempt_at.is_(None), State.last_attempt_at <= now - interval),
                ).values(
                    status="running", current_run_id=run_id,
                    claim_generation=State.claim_generation + 1,
                    last_attempt_at=now, lease_expires_at=now + timedelta(seconds=lease_seconds),
                    failure_category=None,
                ).returning(State.claim_generation)
            ).scalar_one_or_none()
            return None if generation is None else Claim(source_id, run_id, generation)

    def fail(self, claim, category):
        if category not in {
            "authorization_denied", "execution_failed", "validation_failed", "persistence_failed"
        }:
            raise ValueError("unsupported failure category")
        status = "unauthorized" if category == "authorization_denied" else "failed"
        with self.sessions() as session, session.begin():
            configure_transaction(session)
            changed = session.execute(
                update(State).where(*_token(claim), State.lease_expires_at > func.clock_timestamp())
                .values(status=status, failure_category=category,
                        current_run_id=None, lease_expires_at=None)
                .returning(State.source_id)
            ).scalar_one_or_none()
            return changed is not None

    def recover(self, source_id):
        """Recover only an explicitly selected source; leave attempt/frequency cursor intact."""
        with self.sessions() as session, session.begin():
            configure_transaction(session)
            return session.execute(
                update(State).where(State.source_id == source_id, State.status == "running",
                                    State.lease_expires_at <= func.clock_timestamp())
                .values(status="interrupted", failure_category="interrupted",
                        current_run_id=None, lease_expires_at=None)
                .returning(State.source_id)
            ).scalar_one_or_none() is not None
