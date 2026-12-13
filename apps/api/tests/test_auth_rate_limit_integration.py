"""PostgreSQL integration tests for atomic auth rate-limit counters."""

import base64
import ipaddress
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier, Lock
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from integration_database_guard import guard_isolated_postgres_integration_tests
from sqlalchemy import (
    DateTime,
    create_engine,
    delete,
    event,
    func,
    insert,
    inspect,
    literal,
    select,
    text,
    tuple_,
)
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401 - register all ORM relationships
from app.auth.email import BaseEmailProvider, EmailDeliveryError
from app.auth.models import AuthRateLimitCounter, EmailAuthToken, User
from app.auth.rate_limit import (
    EMAIL_REQUEST_LIMIT,
    HMACKey,
    HMACKeyring,
    RateLimitStorageError,
    _database_window_start,
    cleanup_expired_rate_limit_counters,
    derive_identifier_digests,
    fixed_window_start,
    increment_request_counters,
)
from app.auth.router import get_email_provider_factory
from app.auth.router import router as auth_router
from app.database import engine, get_db

pytestmark = pytest.mark.integration
_TestSession = sessionmaker(bind=engine, class_=Session, expire_on_commit=False)
_TEST_KEYRING = HMACKeyring(HMACKey("integration1", bytes(range(32))))


class _ConcurrentCaptureProvider(BaseEmailProvider):
    def __init__(self):
        self._lock = Lock()
        self.sent: list[tuple[str, str]] = []

    def send_magic_link(self, email: str, raw_token: str) -> None:
        with self._lock:
            self.sent.append((email, raw_token))


class _RejectingCaptureProvider(BaseEmailProvider):
    def __init__(self):
        self._lock = Lock()
        self.attempts = 0

    def send_magic_link(self, email: str, raw_token: str) -> None:
        with self._lock:
            self.attempts += 1
        raise EmailDeliveryError("sanitized provider failure")


def _create_rate_limited_auth_app(
    keyring: HMACKeyring, provider: BaseEmailProvider, monkeypatch
):
    app = FastAPI()
    app.include_router(auth_router, prefix="/api/v1")

    def override_db():
        with _TestSession() as db:
            yield db

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_email_provider_factory] = lambda: lambda: provider
    monkeypatch.setenv("AUTH_RATE_LIMIT_HMAC_KEY_ID", keyring.current.key_id)
    monkeypatch.setenv(
        "AUTH_RATE_LIMIT_HMAC_KEY_B64",
        base64.b64encode(keyring.current.secret).decode("ascii"),
    )
    monkeypatch.delenv("AUTH_RATE_LIMIT_PREVIOUS_HMAC_KEY_ID", raising=False)
    monkeypatch.delenv("AUTH_RATE_LIMIT_PREVIOUS_HMAC_KEY_B64", raising=False)
    return app


def _cleanup_integrated_request_data(
    emails: list[str], client_ip: str, keyring: HMACKeyring
) -> None:
    identifiers = [
        (scope, item.key_id, item.digest)
        for scope, values in (
            ("email", emails),
            ("ip", [client_ip]),
        )
        for identifier in values
        for item in derive_identifier_digests(scope, identifier, keyring)
    ]
    with _TestSession() as db:
        db.execute(
            delete(AuthRateLimitCounter).where(
                tuple_(
                    AuthRateLimitCounter.scope,
                    AuthRateLimitCounter.key_id,
                    AuthRateLimitCounter.identifier_digest,
                ).in_(identifiers)
            )
        )
        db.execute(delete(User).where(User.email.in_(emails)))
        db.commit()


guard_isolated_postgres_integration_tests()


@pytest.fixture(scope="module", autouse=True)
def ensure_counter_table():
    existed = inspect(engine).has_table(AuthRateLimitCounter.__tablename__)
    if not existed:
        AuthRateLimitCounter.__table__.create(engine)
    try:
        yield
    finally:
        if not existed:
            AuthRateLimitCounter.__table__.drop(engine, checkfirst=True)


@pytest.fixture
def rate_limit_case():
    email = f"rate-limit-{uuid4().hex}@example.org"
    client_ip = ipaddress.IPv6Address(uuid4().int).compressed
    try:
        yield email, client_ip, _TEST_KEYRING
    finally:
        values = []
        for scope, identifier in (("email", email), ("ip", client_ip)):
            for item in derive_identifier_digests(scope, identifier, _TEST_KEYRING):
                values.append((scope, item.key_id, item.digest))
        with _TestSession() as db:
            db.execute(
                delete(AuthRateLimitCounter).where(
                    tuple_(
                        AuthRateLimitCounter.scope,
                        AuthRateLimitCounter.key_id,
                        AuthRateLimitCounter.identifier_digest,
                    ).in_(values)
                )
            )
            db.commit()


def _counter_rows(db: Session, *, scope: str, key_id: str, digest: bytes):
    return db.scalars(
        select(AuthRateLimitCounter).where(
            AuthRateLimitCounter.scope == scope,
            AuthRateLimitCounter.key_id == key_id,
            AuthRateLimitCounter.identifier_digest == digest,
        )
    ).all()


def _persisted_pair(email, client_ip, keyring):
    counts = {}
    with _TestSession() as db:
        for scope, value in (("email", email), ("ip", client_ip)):
            (item,) = derive_identifier_digests(scope, value, keyring)
            rows = _counter_rows(db, scope=scope, key_id=item.key_id, digest=item.digest)
            assert all(row.window_start == fixed_window_start(row.window_start) for row in rows)
            counts[scope] = {row.window_start: row.request_count for row in rows}
    assert counts["email"] == counts["ip"]
    return counts["email"]


def test_overlapping_updates_keep_independent_pairs_separate(rate_limit_case):
    email, client_ip, keyring = rate_limit_case
    pairs = [
        (email, client_ip),
        (f"{uuid4().hex}@example.org", ipaddress.IPv6Address(uuid4().int).compressed),
    ]
    jobs = [0] * 5 + [1] * 3
    barrier = Barrier(len(jobs))

    def increment(index):
        address, peer = pairs[index]
        with _TestSession() as db:
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            pid = db.scalar(text("SELECT pg_backend_pid()"))
            window = _database_window_start(db)
            barrier.wait(timeout=15)
            decision = increment_request_counters(
                db, email=address, client_ip=peer, keyring=keyring
            )
            assert decision.email_count == decision.ip_count
            return pid, window, decision.email_count

    try:
        expected = [{}, {}]
        for index, (address, peer) in enumerate(pairs):
            with _TestSession() as db:
                window = _database_window_start(db)
                first = increment_request_counters(
                    db, email=address, client_ip=peer, keyring=keyring
                )
                assert first.email_count == first.ip_count == 1
            expected[index][window] = 1
            assert _persisted_pair(address, peer, keyring) == expected[index]
        with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
            results = list(pool.map(increment, jobs))
        assert len({pid for pid, _, _ in results}) == len(jobs)
        for index, (address, peer) in enumerate(pairs):
            for window in {w for i, (_, w, _) in zip(jobs, results, strict=True) if i == index}:
                returned = sorted(
                    n for i, (_, w, n) in zip(jobs, results, strict=True)
                    if i == index and w == window
                )
                start = expected[index].get(window, 0)
                expected[index][window] = start + len(returned)
                assert returned == list(range(start + 1, start + len(returned) + 1))
            assert _persisted_pair(address, peer, keyring) == expected[index]
            assert sum(expected[index].values()) == 1 + jobs.count(index)
    finally:
        _cleanup_integrated_request_data([pairs[1][0]], pairs[1][1], keyring)


@pytest.mark.parametrize("failure", ["constraint", "disconnect"])
def test_failed_commit_rolls_back_existing_pair_and_allows_recovery(rate_limit_case, failure):
    email, client_ip, keyring = rate_limit_case
    args = dict(email=email, client_ip=client_ip, keyring=keyring)
    with _TestSession() as db:
        increment_request_counters(db, **args)
    before = _persisted_pair(*rate_limit_case)
    assert sum(before.values()) == 1
    digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
    reached = []

    def interrupt(session):
        rows = _counter_rows(session, scope="ip", key_id=keyring.current.key_id, digest=digest)
        reached.append(sum(row.request_count for row in rows))
        if failure == "disconnect":
            session.connection().connection.driver_connection.close()
        else:
            rows[0].request_count = 0
            session.flush()

    with _TestSession() as db:
        event.listen(db, "before_commit", interrupt, once=True)
        with pytest.raises(RateLimitStorageError, match="temporarily unavailable"):
            increment_request_counters(db, **args)
        assert reached == [2]
        assert not db.in_transaction()
        assert _persisted_pair(*rate_limit_case) == before
        increment_request_counters(db, **args)
    assert sum(_persisted_pair(*rate_limit_case).values()) == 2


def test_unavailable_driver_fails_closed(rate_limit_case):
    email, client_ip, keyring = rate_limit_case
    attempts = []

    def unavailable():
        attempts.append(True)
        raise psycopg.OperationalError("synthetic unavailable database")

    isolated = create_engine(engine.url, creator=unavailable, poolclass=NullPool)
    try:
        with Session(isolated) as db:
            with pytest.raises(RateLimitStorageError, match="temporarily unavailable") as failure:
                increment_request_counters(db, email=email, client_ip=client_ip, keyring=keyring)
            assert attempts == [True]
            assert "synthetic" not in str(failure.value)
            assert not db.in_transaction()
    finally:
        isolated.dispose()


def test_atomic_increments_preserve_over_limit_attempts(rate_limit_case):
    email, client_ip, keyring = rate_limit_case
    decisions = []
    for _ in range(6):
        with _TestSession() as db:
            decisions.append(
                increment_request_counters(
                    db, email=email, client_ip=client_ip, keyring=keyring
                )
            )

    assert [decision.email_count for decision in decisions] == [1, 2, 3, 4, 5, 6]
    assert [decision.ip_count for decision in decisions] == [1, 2, 3, 4, 5, 6]
    assert [decision.allowed for decision in decisions] == [True] * 5 + [False]


def test_postgresql_second_dimension_failure_rolls_back_both_increments(
    rate_limit_case,
):
    email, client_ip, keyring = rate_limit_case
    email_digest = derive_identifier_digests("email", email, keyring)[0].digest
    ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
    suffix = uuid4().hex
    function_name = f"fail_rate_limit_ip_{suffix}"
    trigger_name = f"fail_rate_limit_ip_{suffix}"
    with engine.begin() as connection:
        connection.execute(
            text(
                f"CREATE FUNCTION {function_name}() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.scope = 'ip' THEN "
                "RAISE EXCEPTION 'simulated rate-limit write failure'; "
                "END IF; RETURN NEW; END; $$"
            )
        )
        connection.execute(
            text(
                f"CREATE TRIGGER {trigger_name} BEFORE INSERT OR UPDATE "
                "ON auth_rate_limit_counters FOR EACH ROW "
                f"EXECUTE FUNCTION {function_name}()"
            )
        )

    try:
        with _TestSession() as db:
            with pytest.raises(RateLimitStorageError, match="temporarily unavailable"):
                increment_request_counters(
                    db, email=email, client_ip=client_ip, keyring=keyring
                )

        with _TestSession() as db:
            assert _counter_rows(
                db, scope="email", key_id=keyring.current.key_id, digest=email_digest
            ) == []
            assert _counter_rows(
                db, scope="ip", key_id=keyring.current.key_id, digest=ip_digest
            ) == []
    finally:
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"DROP TRIGGER IF EXISTS {trigger_name} "
                    "ON auth_rate_limit_counters"
                )
            )
            connection.execute(text(f"DROP FUNCTION IF EXISTS {function_name}()"))


def test_concurrent_email_requests_cannot_bypass_email_limit(rate_limit_case):
    email, client_ip, keyring = rate_limit_case
    workers = 12
    barrier = Barrier(workers)

    def increment():
        with _TestSession() as db:
            barrier.wait(timeout=20)
            return increment_request_counters(
                db, email=email, client_ip=client_ip, keyring=keyring
            )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        decisions = list(pool.map(lambda _: increment(), range(workers)))

    assert sum(decision.allowed for decision in decisions) == 5
    with _TestSession() as db:
        email_digest = derive_identifier_digests("email", email, keyring)[0].digest
        ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
        email_rows = _counter_rows(
            db, scope="email", key_id=keyring.current.key_id, digest=email_digest
        )
        ip_rows = _counter_rows(
            db, scope="ip", key_id=keyring.current.key_id, digest=ip_digest
        )
        assert len(email_rows) == len(ip_rows) == 1
        assert email_rows[0].request_count == ip_rows[0].request_count == workers


def test_concurrent_requests_from_one_ip_cannot_bypass_ip_limit(rate_limit_case):
    _, client_ip, keyring = rate_limit_case
    workers = 12
    emails = [f"{uuid4().hex}@example.org" for _ in range(workers)]
    barrier = Barrier(workers)

    def increment(email):
        with _TestSession() as db:
            barrier.wait(timeout=20)
            return increment_request_counters(
                db, email=email, client_ip=client_ip, keyring=keyring
            )

    with ThreadPoolExecutor(max_workers=workers) as pool:
        decisions = list(pool.map(increment, emails))

    assert sum(decision.allowed for decision in decisions) == 10
    ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
    with _TestSession() as db:
        rows = _counter_rows(
            db, scope="ip", key_id=keyring.current.key_id, digest=ip_digest
        )
        assert len(rows) == 1
        assert rows[0].request_count == workers

        email_digests = [
            derive_identifier_digests("email", email, keyring)[0].digest
            for email in emails
        ]
        db.execute(
            delete(AuthRateLimitCounter).where(
                AuthRateLimitCounter.scope == "email",
                AuthRateLimitCounter.key_id == keyring.current.key_id,
                AuthRateLimitCounter.identifier_digest.in_(email_digests),
            )
        )
        db.commit()


def test_previous_key_rotation_increments_both_key_versions(rate_limit_case):
    email, client_ip, _ = rate_limit_case
    keyring = HMACKeyring(
        current=HMACKey("current2", bytes(range(32))),
        previous=HMACKey("previous2", bytes(range(1, 33))),
    )
    digests = [
        (scope, item.key_id, item.digest)
        for scope, identifier in (("email", email), ("ip", client_ip))
        for item in derive_identifier_digests(scope, identifier, keyring)
    ]
    try:
        with _TestSession() as db:
            decision = increment_request_counters(
                db, email=email, client_ip=client_ip, keyring=keyring
            )
            assert decision.email_count == decision.ip_count == 1

        with _TestSession() as db:
            for scope, key_id, digest in digests:
                rows = _counter_rows(db, scope=scope, key_id=key_id, digest=digest)
                assert len(rows) == 1
                assert rows[0].request_count == 1
    finally:
        with _TestSession() as db:
            db.execute(
                delete(AuthRateLimitCounter).where(
                    tuple_(
                        AuthRateLimitCounter.scope,
                        AuthRateLimitCounter.key_id,
                        AuthRateLimitCounter.identifier_digest,
                    ).in_(digests)
                )
            )
            db.commit()


def test_previous_key_at_limit_keeps_dual_key_request_rate_limited(rate_limit_case):
    email, client_ip, _ = rate_limit_case
    keyring = HMACKeyring(
        current=HMACKey("rotation_new", bytes(range(32))),
        previous=HMACKey("rotation_old", bytes(range(1, 33))),
    )
    email_digests = derive_identifier_digests("email", email, keyring)
    ip_digests = derive_identifier_digests("ip", client_ip, keyring)
    previous_email = next(item for item in email_digests if item.key_id == "rotation_old")
    window_start = fixed_window_start(datetime.now(UTC))
    adjacent_window_start = window_start + timedelta(seconds=900)
    cleanup_keys = [
        ("email", item.key_id, item.digest) for item in email_digests
    ] + [("ip", item.key_id, item.digest) for item in ip_digests]

    try:
        with _TestSession() as db:
            db.add_all(
                [
                    AuthRateLimitCounter(
                        scope="email",
                        key_id=previous_email.key_id,
                        identifier_digest=previous_email.digest,
                        window_start=seed_window,
                        request_count=EMAIL_REQUEST_LIMIT,
                    )
                    for seed_window in (window_start, adjacent_window_start)
                ]
            )
            db.commit()

        with _TestSession() as db:
            decision = increment_request_counters(
                db, email=email, client_ip=client_ip, keyring=keyring
            )
        assert decision.email_count == EMAIL_REQUEST_LIMIT + 1
        assert decision.allowed is False

        with _TestSession() as db:
            for scope, digests in (("email", email_digests), ("ip", ip_digests)):
                for item in digests:
                    rows = _counter_rows(
                        db,
                        scope=scope,
                        key_id=item.key_id,
                        digest=item.digest,
                    )
                    if scope == "email" and item.key_id == "rotation_old":
                        assert sorted(row.request_count for row in rows) == [
                            EMAIL_REQUEST_LIMIT,
                            EMAIL_REQUEST_LIMIT + 1,
                        ]
                    else:
                        assert len(rows) == 1
                        assert rows[0].request_count == 1
    finally:
        with _TestSession() as db:
            db.execute(
                delete(AuthRateLimitCounter).where(
                    tuple_(
                        AuthRateLimitCounter.scope,
                        AuthRateLimitCounter.key_id,
                        AuthRateLimitCounter.identifier_digest,
                    ).in_(cleanup_keys)
                )
            )
            db.commit()


@pytest.mark.parametrize(
    ("instant", "expected"),
    [
        (
            datetime(2026, 11, 13, 10, 14, 59, 999999, tzinfo=UTC),
            datetime(2026, 11, 13, 10, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 11, 13, 10, 15, tzinfo=UTC),
            datetime(2026, 11, 13, 10, 15, tzinfo=UTC),
        ),
        (
            datetime(2026, 11, 13, 10, 15, 0, 1, tzinfo=UTC),
            datetime(2026, 11, 13, 10, 15, tzinfo=UTC),
        ),
    ],
)
def test_postgresql_database_window_bucket_at_boundary(instant, expected):
    with _TestSession() as db:
        actual = _database_window_start(
            db, timestamp=literal(instant, type_=DateTime(timezone=True))
        )
    assert actual == expected


def test_concurrent_requests_through_auth_route_cannot_exceed_email_limit(
    rate_limit_case, monkeypatch
):
    email, client_ip, _ = rate_limit_case
    keyring = HMACKeyring(HMACKey(f"route_email_{uuid4().hex[:8]}", bytes(range(32))))
    provider = _ConcurrentCaptureProvider()
    app = _create_rate_limited_auth_app(keyring, provider, monkeypatch)
    workers = 14
    barrier = Barrier(workers)

    def request_link(_index: int) -> int:
        barrier.wait(timeout=20)
        with TestClient(app, client=(client_ip, 50000)) as client:
            return client.post(
                "/api/v1/auth/request-link", json={"email": email}
            ).status_code

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(request_link, range(workers)))

        assert statuses == [202] * workers
        assert len(provider.sent) == 5
        email_digest = derive_identifier_digests("email", email, keyring)[0].digest
        ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
        with _TestSession() as db:
            email_rows = _counter_rows(
                db,
                scope="email",
                key_id=keyring.current.key_id,
                digest=email_digest,
            )
            ip_rows = _counter_rows(
                db,
                scope="ip",
                key_id=keyring.current.key_id,
                digest=ip_digest,
            )
            user = db.scalar(select(User).where(User.email == email))
            token_count = db.scalar(
                select(func.count())
                .select_from(EmailAuthToken)
                .where(EmailAuthToken.user_id == user.id)
            )
            assert len(email_rows) == len(ip_rows) == 1
            assert email_rows[0].request_count == ip_rows[0].request_count == workers
            assert token_count == 5
    finally:
        _cleanup_integrated_request_data([email], client_ip, keyring)


def test_concurrent_requests_through_auth_route_cannot_exceed_ip_limit(monkeypatch):
    workers = 13
    emails = [f"rate-route-{uuid4().hex}@example.org" for _ in range(workers)]
    client_ip = ipaddress.IPv6Address(uuid4().int).compressed
    keyring = HMACKeyring(HMACKey(f"route_ip_{uuid4().hex[:8]}", bytes(range(32))))
    provider = _ConcurrentCaptureProvider()
    app = _create_rate_limited_auth_app(keyring, provider, monkeypatch)
    barrier = Barrier(workers)

    def request_link(email: str) -> int:
        barrier.wait(timeout=20)
        with TestClient(app, client=(client_ip, 50000)) as client:
            return client.post(
                "/api/v1/auth/request-link", json={"email": email}
            ).status_code

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(request_link, emails))

        assert statuses == [202] * workers
        assert len(provider.sent) == 10
        ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
        email_digests = [
            derive_identifier_digests("email", email, keyring)[0].digest
            for email in emails
        ]
        with _TestSession() as db:
            ip_rows = _counter_rows(
                db,
                scope="ip",
                key_id=keyring.current.key_id,
                digest=ip_digest,
            )
            email_rows = db.scalars(
                select(AuthRateLimitCounter).where(
                    AuthRateLimitCounter.scope == "email",
                    AuthRateLimitCounter.key_id == keyring.current.key_id,
                    AuthRateLimitCounter.identifier_digest.in_(email_digests),
                )
            ).all()
            assert len(ip_rows) == 1
            assert ip_rows[0].request_count == workers
            assert len(email_rows) == workers
            assert all(row.request_count == 1 for row in email_rows)
    finally:
        _cleanup_integrated_request_data(emails, client_ip, keyring)


def test_failed_delivery_attempts_consume_both_rate_limits(rate_limit_case, monkeypatch):
    email, client_ip, _ = rate_limit_case
    keyring = HMACKeyring(HMACKey(f"route_fail_{uuid4().hex[:8]}", bytes(range(32))))
    provider = _RejectingCaptureProvider()
    app = _create_rate_limited_auth_app(keyring, provider, monkeypatch)

    try:
        with TestClient(app, client=(client_ip, 50000)) as client:
            responses = [
                client.post(
                    "/api/v1/auth/request-link", json={"email": email}
                )
                for _ in range(6)
            ]

        assert [response.status_code for response in responses] == [503] * 5 + [202]
        assert responses[-1].json() == {
            "message": "If the email is valid, a login link has been sent."
        }
        assert provider.attempts == 5
        email_digest = derive_identifier_digests("email", email, keyring)[0].digest
        ip_digest = derive_identifier_digests("ip", client_ip, keyring)[0].digest
        with _TestSession() as db:
            email_rows = _counter_rows(
                db,
                scope="email",
                key_id=keyring.current.key_id,
                digest=email_digest,
            )
            ip_rows = _counter_rows(
                db,
                scope="ip",
                key_id=keyring.current.key_id,
                digest=ip_digest,
            )
            assert len(email_rows) == len(ip_rows) == 1
            assert email_rows[0].request_count == ip_rows[0].request_count == 6
    finally:
        _cleanup_integrated_request_data([email], client_ip, keyring)


def _cleanup_test_rows(db: Session, key_id: str, count: int, window_start):
    db.add_all(
        AuthRateLimitCounter(
            scope="email",
            key_id=key_id,
            identifier_digest=index.to_bytes(32, "big"),
            window_start=window_start,
            request_count=1,
        )
        for index in range(count)
    )


def _delete_cleanup_test_rows(key_id: str) -> None:
    with _TestSession() as db:
        db.execute(
            delete(AuthRateLimitCounter).where(AuthRateLimitCounter.key_id == key_id)
        )
        db.commit()


def _drain_expired_cleanup_rows() -> None:
    """Start cleanup integration cases without stale rows from earlier test runs."""
    for _ in range(1000):
        with _TestSession() as db:
            deleted = cleanup_expired_rate_limit_counters(db)
        if deleted < 500:
            return
    raise AssertionError("test database contains an unexpectedly large stale counter backlog")


def test_cleanup_handles_empty_table_and_fewer_than_one_batch():
    small_key_id = f"cleansmall_{uuid4().hex[:8]}"
    stale_window = fixed_window_start(datetime.now(UTC) - timedelta(days=2))
    current_window = fixed_window_start(datetime.now(UTC))
    try:
        _drain_expired_cleanup_rows()
        with _TestSession() as db:
            assert cleanup_expired_rate_limit_counters(db) == 0

        with _TestSession() as db:
            _cleanup_test_rows(db, small_key_id, 3, stale_window)
            db.add(
                AuthRateLimitCounter(
                    scope="ip",
                    key_id=small_key_id,
                    identifier_digest=(3).to_bytes(32, "big"),
                    window_start=current_window,
                    request_count=1,
                )
            )
            db.commit()
            assert cleanup_expired_rate_limit_counters(db) == 3
            assert cleanup_expired_rate_limit_counters(db) == 0
            assert db.scalar(
                select(func.count())
                .select_from(AuthRateLimitCounter)
                .where(AuthRateLimitCounter.key_id == small_key_id)
            ) == 1
    finally:
        _delete_cleanup_test_rows(small_key_id)


def test_cleanup_deletes_at_most_500_rows_per_invocation_until_empty():
    key_id = f"cleanmulti_{uuid4().hex[:8]}"
    stale_window = fixed_window_start(datetime.now(UTC) - timedelta(days=2))
    try:
        _drain_expired_cleanup_rows()
        with _TestSession() as db:
            _cleanup_test_rows(db, key_id, 1001, stale_window)
            db.commit()

        batches = []
        for _ in range(4):
            with _TestSession() as db:
                batches.append(cleanup_expired_rate_limit_counters(db))

        assert batches == [500, 500, 1, 0]
        assert all(0 <= deleted <= 500 for deleted in batches)
    finally:
        _delete_cleanup_test_rows(key_id)


def test_cleanup_uses_one_exact_strict_retention_cutoff_per_transaction():
    key_id = f"cleancutoff_{uuid4().hex[:8]}"
    cutoff_boundary_digest = (0).to_bytes(32, "big")
    older_digest = (1).to_bytes(32, "big")
    try:
        _drain_expired_cleanup_rows()
        with _TestSession() as db:
            # Both values and cleanup's cutoff use the same transaction timestamp;
            # use a non-UTC session zone to verify comparison remains instant-based.
            db.execute(text("SET LOCAL TIME ZONE 'Asia/Kolkata'"))
            db.execute(
                insert(AuthRateLimitCounter).values(
                    [
                        {
                            "scope": "email",
                            "key_id": key_id,
                            "identifier_digest": cutoff_boundary_digest,
                            "window_start": func.transaction_timestamp()
                            - text("INTERVAL '24 hours'"),
                            "request_count": 1,
                        },
                        {
                            "scope": "email",
                            "key_id": key_id,
                            "identifier_digest": older_digest,
                            "window_start": func.transaction_timestamp()
                            - text("INTERVAL '24 hours 1 microsecond'"),
                            "request_count": 1,
                        },
                    ]
                )
            )
            assert cleanup_expired_rate_limit_counters(db) == 1
            remaining = db.scalars(
                select(AuthRateLimitCounter).where(
                    AuthRateLimitCounter.key_id == key_id
                )
            ).all()
            assert len(remaining) == 1
            assert remaining[0].identifier_digest == cutoff_boundary_digest
    finally:
        _delete_cleanup_test_rows(key_id)


def test_concurrent_cleanup_skips_locked_rows_then_cleans_them_later():
    key_id = f"cleanskip_{uuid4().hex[:8]}"
    stale_window = fixed_window_start(datetime.now(UTC) - timedelta(days=2))
    locker = _TestSession()
    try:
        _drain_expired_cleanup_rows()
        with _TestSession() as db:
            _cleanup_test_rows(db, key_id, 5, stale_window)
            db.commit()

        locked = locker.scalars(
            select(AuthRateLimitCounter)
            .where(AuthRateLimitCounter.key_id == key_id)
            .order_by(AuthRateLimitCounter.identifier_digest)
            .limit(2)
            .with_for_update()
        ).all()
        assert len(locked) == 2

        # This second session runs while the first still holds row locks. SKIP LOCKED
        # must let it remove the other eligible rows rather than waiting on them.
        with _TestSession() as db:
            assert cleanup_expired_rate_limit_counters(db, batch_size=5) == 3

        locker.rollback()
        with _TestSession() as db:
            assert cleanup_expired_rate_limit_counters(db, batch_size=5) == 2
            assert cleanup_expired_rate_limit_counters(db, batch_size=5) == 0
    finally:
        locker.rollback()
        locker.close()
        _delete_cleanup_test_rows(key_id)


def test_cleanup_database_failure_rolls_back_the_delete():
    suffix = uuid4().hex[:10]
    key_id = f"cleanfail_{suffix}"
    function_name = f"fail_cleanup_delete_{suffix}"
    trigger_name = f"fail_cleanup_delete_{suffix}"
    stale_window = fixed_window_start(datetime.now(UTC) - timedelta(days=2))
    _drain_expired_cleanup_rows()
    with _TestSession() as db:
        _cleanup_test_rows(db, key_id, 4, stale_window)
        db.commit()

    try:
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"CREATE FUNCTION {function_name}() RETURNS trigger "
                    "LANGUAGE plpgsql AS $$ BEGIN "
                    f"IF OLD.key_id = '{key_id}' THEN "
                    "RAISE EXCEPTION 'simulated cleanup failure'; "
                    "END IF; RETURN OLD; END; $$"
                )
            )
            connection.execute(
                text(
                    f"CREATE TRIGGER {trigger_name} AFTER DELETE "
                    "ON auth_rate_limit_counters FOR EACH ROW "
                    f"EXECUTE FUNCTION {function_name}()"
                )
            )

        with _TestSession() as db:
            with pytest.raises(RateLimitStorageError, match="temporarily unavailable"):
                cleanup_expired_rate_limit_counters(db)

        with _TestSession() as db:
            assert db.scalar(
                select(func.count())
                .select_from(AuthRateLimitCounter)
                .where(AuthRateLimitCounter.key_id == key_id)
            ) == 4
    finally:
        with engine.begin() as connection:
            connection.execute(
                text(
                    f"DROP TRIGGER IF EXISTS {trigger_name} "
                    "ON auth_rate_limit_counters"
                )
            )
            connection.execute(text(f"DROP FUNCTION IF EXISTS {function_name}()"))
        _delete_cleanup_test_rows(key_id)
