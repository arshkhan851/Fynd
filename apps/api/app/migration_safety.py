"""Explicit PostgreSQL migration configuration; no dotenv or application engine imports."""

import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass

from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import URL, make_url

from app.postgres_test_safety import reject_ambient_pg, test_connect_args


class MigrationSafetyError(RuntimeError):
    """Sanitized failure suitable for command output."""


@dataclass(frozen=True)
class MigrationTarget:
    url: URL
    database: str
    user: str
    server_address: str
    server_port: int


def _port(value):
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", value):
        raise MigrationSafetyError("Migration port must be canonical ASCII decimal")
    if int(value) > 65535:
        raise MigrationSafetyError("Migration port is outside 1..65535")
    return int(value)


def validate_configuration(env: Mapping[str, str]) -> MigrationTarget:
    mode = env.get("FYND_MIGRATION_TARGET")
    if mode not in {"development", "test", "production"}:
        raise MigrationSafetyError("Select FYND_MIGRATION_TARGET: development, test or production")
    keys = (
        "URL",
        "EXPECTED_HOST",
        "EXPECTED_HOST_PORT",
        "EXPECTED_DATABASE",
        "EXPECTED_USER",
        "EXPECTED_SERVER_ADDR",
        "EXPECTED_SERVER_PORT",
    )
    if any(not env.get("FYND_MIGRATION_" + key) for key in keys):
        raise MigrationSafetyError("Explicit migration URL and complete expected identity required")
    # Ambient libpq settings must not change connection routing or authentication.
    try:
        reject_ambient_pg(env)
    except RuntimeError:
        raise MigrationSafetyError(
            "Remove ambient PG connection variables for migration execution"
        ) from None
    try:
        url = make_url(env["FYND_MIGRATION_URL"])
        host_port = _port(env["FYND_MIGRATION_EXPECTED_HOST_PORT"])
        server_port = _port(env["FYND_MIGRATION_EXPECTED_SERVER_PORT"])
        address = ipaddress.ip_address(env["FYND_MIGRATION_EXPECTED_SERVER_ADDR"]).compressed
        expected = (
            env["FYND_MIGRATION_EXPECTED_HOST"],
            host_port,
            env["FYND_MIGRATION_EXPECTED_DATABASE"],
            env["FYND_MIGRATION_EXPECTED_USER"],
        )
        actual = (url.host, url.port, url.database, url.username)
        if (
            url.drivername not in {"postgresql", "postgresql+psycopg"}
            or url.query
            or actual != expected
            or not url.password
        ):
            raise ValueError
        if mode == "test":
            if (
                expected
                != (
                    "127.0.0.1",
                    _port(env.get("FYND_TEST_PG_HOST_PORT")),
                    "fynd_test",
                    "fynd_test_user",
                )
                or server_port != 5432
                or env.get("FYND_TEST_PG_SERVER_ADDR") != address
            ):
                raise ValueError
    except Exception:
        raise MigrationSafetyError("Invalid migration target configuration") from None
    return MigrationTarget(
        url.set(drivername="postgresql+psycopg"), expected[2], expected[3], address, server_port
    )


def verify_identity(connection, target):
    try:
        connection.exec_driver_sql("BEGIN READ ONLY")
        row = connection.execute(
            text(
                "SELECT current_database(), current_user, inet_server_addr()::text, "
                "inet_server_port(), current_setting('transaction_read_only')"
            )
        ).one()
        address = ipaddress.ip_interface(row[2])
        if address.network.prefixlen != address.ip.max_prefixlen:
            raise ValueError
        if tuple((row[0], row[1], address.ip.compressed, row[3], row[4])) != (
            target.database,
            target.user,
            target.server_address,
            target.server_port,
            "on",
        ):
            raise ValueError
    except Exception:
        raise MigrationSafetyError("Migration database identity verification failed") from None
    finally:
        connection.rollback()


def run_verified_migrations(config, context, env):
    target = validate_configuration(env)
    engine = None
    failure = None
    try:
        kwargs = (
            {"connect_args": test_connect_args()}
            if env.get("FYND_MIGRATION_TARGET") == "test"
            else {}
        )
        engine = create_engine(target.url, poolclass=pool.NullPool, hide_parameters=True, **kwargs)
        with engine.connect() as connection:
            verify_identity(connection, target)
            # Reject unknown revision stamps before running any migration operations.
            current = MigrationContext.configure(connection).get_current_heads()
            from alembic.script import ScriptDirectory

            scripts = ScriptDirectory.from_config(config)
            revision_map = scripts.revision_map
            known_revisions = {script.revision for script in scripts.walk_revisions()}
            if any(
                not isinstance(revision, str) or revision not in known_revisions
                for revision in current
            ):
                raise MigrationSafetyError("Database contains an unrecognized migration revision")
            if len(current) != len(set(current)):
                raise MigrationSafetyError("Database contains duplicate migration revision heads")
            for revision in current:
                ancestors = {
                    item.revision for item in revision_map.iterate_revisions(revision, "base")
                }
                if any(other != revision and other in ancestors for other in current):
                    raise MigrationSafetyError("Database contains an invalid migration head set")
            connection.rollback()
            context.configure(connection=connection, compare_type=True)
            with context.begin_transaction():
                context.run_migrations()
    except Exception:
        failure = MigrationSafetyError(
            "Migration execution refused or failed; credentials suppressed"
        )
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:
                if failure is None:
                    failure = MigrationSafetyError(
                        "Migration connection cleanup failed; credentials suppressed"
                    )
    if failure is not None:
        raise failure from None
