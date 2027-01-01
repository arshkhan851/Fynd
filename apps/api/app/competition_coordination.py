"""Opt-in competition-write coordination; importing this module acquires no locks.

Call ``enroll_session`` on a fresh Session BEFORE any query, flush or savepoint.
The caller still owns Session.commit()/rollback(). For an external Connection,
call ``begin_connection`` before beginning a transaction and retain its handle.
Only handle.commit()/rollback() are supported for that external root. Direct
Connection.commit(), RootTransaction.commit(), DBAPI calls and transaction-control
SQL are NOT intercepted or supported. No Connection commit event is installed.

External Sessions must use handle.session(), which joins with a savepoint. Their
commit releases that savepoint, not the external root or its gate. No application
writer is automatically opted in by this module.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from weakref import WeakKeyDictionary, ref

from sqlalchemy import event, text
from sqlalchemy.engine import Connection, RootTransaction
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, SessionTransaction

GATE_NAMESPACE = 0x46594E44
GATE_RESOURCE = 1
MAX_TIMEOUT_MS = 5000
_BINDING = "fynd.competition_coordination"
_connections: WeakKeyDictionary = WeakKeyDictionary()


class Failure(StrEnum):
    LATE_ENLISTMENT = "coordination_late_enlistment"
    INVALID_TRANSACTION = "coordination_invalid_transaction"
    INVALID_CONNECTION = "coordination_invalid_connection"
    UNSUPPORTED_DATABASE = "coordination_unsupported_database"
    INVALID_TIMEOUT = "coordination_invalid_timeout"
    TIMEOUT = "coordination_timeout"
    DEADLOCK = "coordination_deadlock"
    DATABASE_ERROR = "coordination_database_error"
    OWNERSHIP_LOST = "coordination_ownership_lost"
    ROLLBACK_REQUIRED = "coordination_rollback_required"
    INTERRUPTED = "coordination_interrupted"
    PRECONDITION_FAILED = "coordination_precondition_failed"
    AUTHORIZATION_EXPIRED = "coordination_authorization_expired"


class CoordinationError(RuntimeError):
    """Transaction-fatal, never a candidate-local validation error.

    ``transaction`` permits explicit caller rollback after external acquisition
    fails. Error text is a fixed category; underlying errors remain internal causes.
    """

    def __init__(self, category: Failure, transaction=None):
        if not isinstance(category, Failure):
            raise TypeError("A fixed coordination category is required")
        self.category = category
        self.transaction = transaction
        super().__init__(category.value)


def _database_failure(exc: SQLAlchemyError) -> Failure:
    state = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if state in {"55P03", "57014"}:
        return Failure.TIMEOUT
    if state == "40P01":
        return Failure.DEADLOCK
    if getattr(exc, "connection_invalidated", False):
        return Failure.INVALID_CONNECTION
    return Failure.DATABASE_ERROR


_OWNERSHIP = text("""
    SELECT pg_backend_pid(), EXISTS (
        SELECT 1 FROM pg_locks
        WHERE locktype = 'advisory' AND pid = pg_backend_pid()
          AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND classid = :namespace AND objid = :resource AND objsubid = 2
          AND mode = 'ExclusiveLock' AND granted
    )
""")


class CoordinatedTransaction:
    """Proof bound to one physical root, never to a pooled DBAPI connection alone."""

    def __init__(self, connection: Connection, root: RootTransaction, *, external: bool):
        self.connection = connection
        self.root = root
        self.external = external
        self._failure: Failure | None = None
        self._backend: int | None = None
        self._acquired = False
        self._ended = False
        self._precommit_checks: list[Callable[[], None]] = []

    def add_precommit_check(self, check: Callable[[], None]) -> None:
        """Register trusted internal checks on this physical root, not a Session.

        Checks must return None or raise. Registration survives savepoint rollback
        and joined Session closure; only completion of this root clears them.
        """
        self.verify()
        if not callable(check):
            self._fail(Failure.PRECONDITION_FAILED)
        self._precommit_checks.append(check)

    def require_authorization_until(self, valid_until: datetime) -> None:
        """Pin a time bound; renewal cannot extend an earlier registered bound."""
        if not isinstance(valid_until, datetime) or valid_until.utcoffset() is None:
            self._fail(Failure.PRECONDITION_FAILED)
        boundary = valid_until.astimezone(UTC)

        def check() -> None:
            if datetime.now(UTC) >= boundary:
                self._fail(Failure.AUTHORIZATION_EXPIRED)

        self.add_precommit_check(check)

    def _check_precommit(self) -> None:
        self.verify()
        try:
            for check in tuple(self._precommit_checks):
                if check() is not None:
                    self._fail(Failure.PRECONDITION_FAILED)
            self.verify()
        except CoordinationError as exc:
            self.poison(exc.category)
            raise
        except Exception as exc:
            self.poison(Failure.PRECONDITION_FAILED)
            raise CoordinationError(Failure.PRECONDITION_FAILED, self) from exc
        except BaseException:
            self.poison(Failure.INTERRUPTED)
            raise

    def poison(self, category: Failure = Failure.ROLLBACK_REQUIRED) -> None:
        if not isinstance(category, Failure):
            raise TypeError("A fixed coordination category is required")
        if self._failure is None:
            self._failure = category

    def _fail(self, category: Failure):
        self.poison(category)
        raise CoordinationError(category, self)

    def _identity(self) -> None:
        if self._failure is not None:
            raise CoordinationError(self._failure, self)
        if self.connection.closed or self.connection.invalidated:
            self._fail(Failure.INVALID_CONNECTION)
        if (self._ended or not self.root.is_active
                or self.connection.get_transaction() is not self.root):
            self._fail(Failure.INVALID_TRANSACTION)

    def _acquire(self, timeout_ms: int) -> None:
        try:
            self._identity()
            connection = self.connection
            if (connection.dialect.name != "postgresql"
                    or connection.get_isolation_level() != "READ COMMITTED"):
                self._fail(Failure.UNSUPPORTED_DATABASE)
            # get_isolation_level alone does not detect DBAPI autocommit mode.
            if getattr(connection.connection.dbapi_connection, "autocommit", True):
                self._fail(Failure.UNSUPPORTED_DATABASE)
            old_timeout = connection.execute(text(
                "SELECT setting::bigint FROM pg_settings WHERE name = 'lock_timeout'"
            )).scalar_one()
            effective = min(timeout_ms, old_timeout) if old_timeout else timeout_ms
            connection.execute(text("SELECT set_config('lock_timeout', :value, true)"),
                               {"value": f"{effective}ms"})
            connection.execute(text("SELECT pg_advisory_xact_lock(:namespace, :resource)"),
                               {"namespace": GATE_NAMESPACE, "resource": GATE_RESOURCE})
            connection.execute(text("SELECT set_config('lock_timeout', :value, true)"),
                               {"value": f"{old_timeout}ms"})
            self._acquired = True
            self.verify()
        except CoordinationError:
            raise
        except SQLAlchemyError as exc:
            self.poison(_database_failure(exc))
            raise CoordinationError(self._failure, self) from exc
        except BaseException:
            self.poison(Failure.INTERRUPTED)
            raise

    def verify(self) -> None:
        """Check both early enrollment proof and current physical lock ownership."""
        self._identity()
        if not self._acquired:
            self._fail(Failure.OWNERSHIP_LOST)
        try:
            backend, granted = self.connection.execute(
                _OWNERSHIP, {"namespace": GATE_NAMESPACE, "resource": GATE_RESOURCE}
            ).one()
            if not granted or (self._backend is not None and backend != self._backend):
                self._fail(Failure.OWNERSHIP_LOST)
            self._backend = backend
        except CoordinationError:
            raise
        except SQLAlchemyError as exc:
            self.poison(_database_failure(exc))
            raise CoordinationError(self._failure, self) from exc
        except BaseException:
            self.poison(Failure.INTERRUPTED)
            raise

    def _finish(self) -> None:
        self._ended = True
        self._precommit_checks.clear()
        registered = _connections.get(self.connection)
        if registered is not None and registered() is self:
            del _connections[self.connection]

    def commit(self) -> None:
        """External owner only; validate BEFORE entering SQLAlchemy's commit path."""
        if not self.external:
            raise CoordinationError(Failure.INVALID_TRANSACTION, self)
        self.verify()
        if self.connection.in_nested_transaction():
            self._fail(Failure.INVALID_TRANSACTION)
        self._check_precommit()
        try:
            self.root.commit()
        except SQLAlchemyError as exc:
            self.poison(_database_failure(exc))
            raise CoordinationError(self._failure, self) from exc
        except BaseException:
            self.poison(Failure.INTERRUPTED)
            raise
        else:
            self._finish()

    def rollback(self) -> None:
        """Explicit external-owner decision, including after acquisition failure."""
        if not self.external or self._ended or self.connection.get_transaction() is not self.root:
            raise CoordinationError(Failure.INVALID_TRANSACTION, self)
        # Do not verify ownership or poison here: rollback must remain available.
        self.root.rollback()
        self._finish()

    def session(self) -> Session:
        """Join an external root without giving Session ownership of that root."""
        if not self.external:
            raise CoordinationError(Failure.INVALID_TRANSACTION, self)
        self.verify()
        session = Session(bind=self.connection, autoflush=False,
                          join_transaction_mode="create_savepoint")
        _install(session)
        root = session.begin()
        session.info[_BINDING] = _Binding(root, self)
        return session


@dataclass
class _Binding:
    root: SessionTransaction
    handle: CoordinatedTransaction | None = None
    failure: Failure | None = None


def _before_commit(session: Session) -> None:
    binding = session.info.get(_BINDING)
    if binding is not None:
        handle = require_coordination(session)
        if not handle.external and session.get_nested_transaction() is None:
            handle._check_precommit()


def _after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
    binding = session.info.get(_BINDING)
    if binding is not None and transaction is binding.root:
        session.info.pop(_BINDING)
        if binding.handle is not None and not binding.handle.external:
            binding.handle._finish()


def _install(session: Session) -> None:
    if not event.contains(session, "before_commit", _before_commit):
        event.listen(session, "before_commit", _before_commit)
        event.listen(session, "after_transaction_end", _after_transaction_end)


def _reject_session(session: Session, category: Failure):
    _install(session)
    root = session.get_transaction()
    if root is not None:
        binding = session.info.get(_BINDING)
        if binding is None:
            session.info[_BINDING] = _Binding(root, failure=category)
        else:
            if binding.failure is None:
                binding.failure = category
            if binding.handle is not None:
                binding.handle.poison(category)
    raise CoordinationError(category)


def require_coordination(session: Session) -> CoordinatedTransaction:
    """Assert enrollment without late acquisition or implicit transaction creation."""
    binding = session.info.get(_BINDING)
    if binding is None:
        _reject_session(session, Failure.LATE_ENLISTMENT)
    if binding.failure is not None:
        raise CoordinationError(binding.failure, binding.handle)
    if session.get_transaction() is not binding.root or not binding.root.is_active:
        _reject_session(session, Failure.INVALID_TRANSACTION)
    handle = binding.handle
    if handle is None:
        _reject_session(session, Failure.ROLLBACK_REQUIRED)
    if session.get_bind() not in (handle.connection, handle.connection.engine):
        _reject_session(session, Failure.INVALID_CONNECTION)
    handle.verify()
    return handle


def _validate_timeout(timeout_ms: int) -> None:
    if type(timeout_ms) is not int or not 1 <= timeout_ms <= MAX_TIMEOUT_MS:
        raise CoordinationError(Failure.INVALID_TIMEOUT)


def begin_connection(connection: Connection, *, timeout_ms: int = MAX_TIMEOUT_MS
                     ) -> CoordinatedTransaction:
    """Create a fresh external root or reuse its verified, retained handle.

    On acquisition failure, CoordinationError.transaction is the poisoned handle;
    the caller must explicitly roll it back. This function never rolls back work.
    """
    _validate_timeout(timeout_ms)
    registered = _connections.get(connection)
    handle = registered() if registered is not None else None
    if handle is not None:
        if not handle.external:
            handle._fail(Failure.INVALID_TRANSACTION)
        handle.verify()
        return handle
    if connection.closed or connection.invalidated:
        raise CoordinationError(Failure.INVALID_CONNECTION)
    if connection.in_transaction() or connection.in_nested_transaction():
        raise CoordinationError(Failure.LATE_ENLISTMENT)
    handle = CoordinatedTransaction(connection, connection.begin(), external=True)
    _connections[connection] = ref(handle)
    handle._acquire(timeout_ms)
    return handle


def enroll_session(session: Session, *, timeout_ms: int = MAX_TIMEOUT_MS
                   ) -> CoordinatedTransaction:
    """Begin a coordinated Session root; NEVER commit or roll it back here.

    Repeated calls verify the same root. For external roots use handle.session(),
    not an arbitrary already-bound Session. Pending/autobegun work is rejected.
    """
    _validate_timeout(timeout_ms)
    _install(session)
    if session.info.get(_BINDING) is not None:
        return require_coordination(session)
    if (session.in_transaction() or session.new or session.dirty or session.deleted
            or isinstance(session.get_bind(), Connection)):
        _reject_session(session, Failure.LATE_ENLISTMENT)
    root = session.begin()
    binding = _Binding(root)
    session.info[_BINDING] = binding
    try:
        connection = session.connection()
        handle = CoordinatedTransaction(connection, connection.get_transaction(), external=False)
        binding.handle = handle
        _connections[connection] = ref(handle)
        handle._acquire(timeout_ms)
        return handle
    except CoordinationError as exc:
        if binding.failure is None:
            binding.failure = exc.category
        raise
    except BaseException:
        if binding.failure is None:
            binding.failure = Failure.ROLLBACK_REQUIRED
        raise
