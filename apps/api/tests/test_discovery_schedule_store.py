from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.discovery.schedule_store import Claim, ScheduleStore, StaleClaim, complete, fence


def fake_session():
    session = MagicMock()
    session.__enter__.return_value = session
    session.get_bind.return_value.dialect.name = "postgresql"
    return session


def test_claim_uses_conflict_safe_insert_and_conditional_generation_update():
    session = fake_session()
    now = datetime(2027, 1, 1, tzinfo=UTC)
    session.scalar.return_value = now
    results = [MagicMock() for _ in range(5)]
    results[3].scalar_one_or_none.return_value = None  # No expired claim recovered.
    results[4].scalar_one_or_none.return_value = 1
    session.execute.side_effect = results
    claim = ScheduleStore(lambda: session).claim("fixture", "daily", 152)
    assert claim.source_id == "fixture" and claim.generation == 1
    statements = [str(c.args[0].compile(dialect=postgresql.dialect()))
                  for c in session.execute.call_args_list]
    assert "ON CONFLICT (source_id) DO NOTHING" in statements[2]
    assert "last_attempt_at <=" in statements[4]
    assert "claim_generation +" in statements[4]
    assert "RETURNING discovery_schedule_state.claim_generation" in statements[4]
    params = session.execute.call_args_list[4].args[0].compile().params
    assert params["last_attempt_at"] == now
    assert params["lease_expires_at"] == now + timedelta(seconds=152)


def test_expired_recovery_does_not_retry_in_same_invocation():
    session = fake_session()
    session.execute.return_value.scalar_one_or_none.return_value = "fixture"
    assert ScheduleStore(lambda: session).claim("fixture", "hourly", 152) is None
    assert session.execute.call_count == 4


def test_fence_reads_live_clock_after_lock_and_rejects_expired_claim():
    session = fake_session()
    now = datetime(2027, 1, 1, tzinfo=UTC)
    session.scalar.side_effect = [SimpleNamespace(lease_expires_at=now), now]
    with pytest.raises(StaleClaim):
        fence(session, Claim("fixture", uuid4(), 2))
    sql = str(session.scalar.call_args_list[0].args[0])
    assert "FOR UPDATE" in sql
    assert "current_run_id" in sql and "claim_generation" in sql
    assert "clock_timestamp" in str(session.scalar.call_args_list[1].args[0])


def test_completion_is_fenced_and_failed_update_raises_for_outer_rollback():
    session = fake_session()
    session.execute.return_value.scalar_one_or_none.return_value = None
    with pytest.raises(StaleClaim):
        complete(session, Claim("fixture", uuid4(), 2), "succeeded")
    sql = str(session.execute.call_args.args[0])
    assert "current_run_id =" in sql and "claim_generation =" in sql
    assert "lease_expires_at > clock_timestamp()" in sql
