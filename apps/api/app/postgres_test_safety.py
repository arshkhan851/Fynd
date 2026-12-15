"""Connection safeguards shared by migrations and disposable PostgreSQL tests.

These helpers do not import the application database or read dotenv files.
"""

from collections.abc import Mapping

from sqlalchemy import event

TEST_CONNECT_SECONDS = 5
TEST_STATEMENT_MS = 30_000
TEST_LOCK_MS = 10_000
TEST_IDLE_TRANSACTION_MS = 60_000


def reject_ambient_pg(env: Mapping[str, str]) -> None:
    if any(key.upper().startswith("PG") and value for key, value in env.items()):
        raise RuntimeError("Remove ambient PG connection variables before PostgreSQL verification")


def test_connect_args() -> dict:
    return {
        "connect_timeout": TEST_CONNECT_SECONDS,
        "options": (
            f"-c statement_timeout={TEST_STATEMENT_MS} -c lock_timeout={TEST_LOCK_MS} "
            f"-c idle_in_transaction_session_timeout={TEST_IDLE_TRANSACTION_MS}"
        ),
    }


def bound_test_engine(engine) -> None:
    """Install only on a validated test engine, before its first guard connection."""
    if event.contains(engine, "do_connect", _configure_connection):
        return
    event.listen(engine, "do_connect", _configure_connection)


def _configure_connection(dialect, connection_record, args, parameters):
    import os

    reject_ambient_pg(os.environ)
    parameters.update(test_connect_args())
