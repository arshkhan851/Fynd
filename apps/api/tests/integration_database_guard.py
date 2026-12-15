"""Fail-closed target checks for PostgreSQL integration test modules."""

import ipaddress
import os
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any

from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from app.postgres_test_safety import bound_test_engine, reject_ambient_pg

EXPECTED_DATABASE_HOST = "127.0.0.1"
EXPECTED_DATABASE_NAME = "fynd_test"
EXPECTED_DATABASE_USER = "fynd_test_user"
EXPECTED_INTERNAL_SERVER_PORT = 5432
PERSISTENCE_WORKER_TIMEOUT_EXIT = 124


def finish_persistence_worker(executor, future, timeout: float = 12) -> None:
    """Exit the test process if a live DB worker cannot be stopped safely.

    Python cannot forcibly terminate a running ThreadPoolExecutor task. On timeout,
    cancel queued work and terminate this pytest process immediately. The controlled
    parent runner then reaps its process tree before disposing the isolated database.
    """
    timed_out = False
    try:
        if future is not None:
            future.result(timeout=timeout)
    except FutureTimeout:
        if future is not None and not future.done():
            timed_out = True
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            finally:
                try:
                    os.write(
                        2,
                        b"Persistence worker exceeded its deadline; terminating pytest process "
                        b"so the parent runner can dispose the isolated database.\n",
                    )
                except OSError:
                    pass
                os._exit(PERSISTENCE_WORKER_TIMEOUT_EXIT)
        # A timeout racing with completion is resolved by reading the result.
        if future is not None:
            future.result()
    finally:
        if not timed_out:
            executor.shutdown(wait=True, cancel_futures=True)


def validate_test_host_port(value: object) -> int:
    """Parse an explicitly selected canonical decimal TCP host port."""
    if (
        not isinstance(value, str)
        or not 1 <= len(value) <= 5
        or not value.isascii()
        or not value.isdigit()
    ):
        raise RuntimeError(
            "Integration tests require FYND_TEST_PG_HOST_PORT as a decimal port from 1 to 65535"
        )
    port = int(value)
    if not 1 <= port <= 65535 or str(port) != value:
        raise RuntimeError(
            "Integration tests require FYND_TEST_PG_HOST_PORT as a decimal port from 1 to 65535"
        )
    return port


def _normalize_actual_server_address(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        actual_ip = ipaddress.ip_address(value)
    except ValueError:
        interface = ipaddress.ip_interface(value)
        if interface.network.prefixlen != interface.ip.max_prefixlen:
            raise ValueError("server address CIDR must identify exactly one host") from None
        actual_ip = interface.ip
    return actual_ip.compressed


def validate_database_target(
    database_url: str | None,
    engine_url: URL | None,
    expected_server_address: str | None,
    expected_host_port: object,
) -> str:
    """Validate configured URLs and return a canonical expected server IP."""
    reject_ambient_pg(os.environ)
    host_port = validate_test_host_port(expected_host_port)
    if not database_url:
        raise RuntimeError("Integration tests require an explicit isolated DATABASE_URL")
    try:
        configured_url = make_url(database_url)
    except (ArgumentError, TypeError, ValueError):
        raise RuntimeError("Integration tests require a valid isolated DATABASE_URL") from None

    if configured_url.query:
        raise RuntimeError(
            "Integration tests refuse DATABASE_URL query parameters; remove the query string"
        )

    if configured_url.get_backend_name() != "postgresql":
        raise RuntimeError("Integration tests require the isolated PostgreSQL target")
    configured_target = (
        configured_url.host,
        configured_url.port,
        configured_url.database,
        configured_url.username,
    )
    expected_target = (
        EXPECTED_DATABASE_HOST,
        host_port,
        EXPECTED_DATABASE_NAME,
        EXPECTED_DATABASE_USER,
    )
    if configured_target != expected_target:
        raise RuntimeError("Integration tests refuse a non-isolated database target")

    if engine_url is not None:
        if engine_url.query:
            raise RuntimeError(
                "Integration tests refuse SQLAlchemy engine URL query parameters; "
                "remove the query string"
            )
        engine_target = (
            engine_url.host,
            engine_url.port,
            engine_url.database,
            engine_url.username,
        )
        if engine_url.get_backend_name() != "postgresql" or engine_target != expected_target:
            raise RuntimeError("Integration tests refuse a non-isolated SQLAlchemy engine target")

    if not expected_server_address:
        raise RuntimeError("Integration tests require the expected test PostgreSQL server address")
    try:
        return ipaddress.ip_address(expected_server_address).compressed
    except ValueError:
        raise RuntimeError(
            "Integration tests require a valid expected PostgreSQL server address"
        ) from None


def verify_live_database_identity(connectable: Any, expected_server_address: str) -> None:
    """Verify the server identity in a read-only transaction and always roll it back."""
    try:
        with connectable.connect() as connection:
            try:
                connection.exec_driver_sql("BEGIN READ ONLY")
                identity = connection.execute(
                    text(
                        "SELECT current_database(), current_user, inet_server_addr()::text, "
                        "inet_server_port(), current_setting('transaction_read_only')"
                    )
                ).one()
                # Accept host-sized CIDRs as their equivalent bare address.
                actual_address = _normalize_actual_server_address(identity[2])
                expected_identity = (
                    "fynd_test",
                    "fynd_test_user",
                    expected_server_address,
                    EXPECTED_INTERNAL_SERVER_PORT,
                    "on",
                )
                actual_identity = (*identity[:2], actual_address, *identity[3:])
                if actual_identity != expected_identity:
                    raise RuntimeError(
                        "PostgreSQL identity does not match the isolated test target"
                    )
            finally:
                connection.rollback()
    except Exception:
        raise RuntimeError("Integration tests cannot verify isolated PostgreSQL identity") from None


def guard_isolated_postgres_integration_tests() -> None:
    """Validate process configuration before importing and connecting the app engine."""
    database_url = os.environ.get("DATABASE_URL")
    expected_server_address = os.environ.get("FYND_TEST_PG_SERVER_ADDR")
    expected_host_port = os.environ.get("FYND_TEST_PG_HOST_PORT")

    # Reject absent or wrong process configuration before app.database can use
    # its development defaults to construct the engine.
    canonical_server_address = validate_database_target(
        database_url, None, expected_server_address, expected_host_port
    )

    from app.database import engine

    validate_database_target(database_url, engine.url, canonical_server_address, expected_host_port)
    # Recheck after application import: dotenv must not introduce libpq overrides.
    reject_ambient_pg(os.environ)
    bound_test_engine(engine)
    verify_live_database_identity(engine, canonical_server_address)
