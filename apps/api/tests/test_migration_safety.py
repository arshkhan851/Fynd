"""Migration safety tests use fake connections and credential-free offline Alembic."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from alembic.config import Config

from app import migration_safety as safety


@pytest.mark.parametrize(
    "name",
    [
        "PGHOST",
        "PGHOSTADDR",
        "PGPORT",
        "PGDATABASE",
        "PGUSER",
        "PGPASSWORD",
        "PGPASSFILE",
        "PGSERVICE",
        "PGSERVICEFILE",
        "PGSYSCONFDIR",
        "PGOPTIONS",
        "PGSSLMODE",
        "PGSSLROOTCERT",
        "PGCONNECT_TIMEOUT",
        "PGTARGETSESSIONATTRS",
        "PGLOADBALANCEHOSTS",
        "pgHostAddr",
    ],
)
def test_ambient_override_rejected_before_engine(env, monkeypatch, name):
    env[name] = "synthetic-override"
    forbidden = MagicMock(side_effect=AssertionError("must not construct engine"))
    monkeypatch.setattr(safety, "create_engine", forbidden)
    with pytest.raises(safety.MigrationSafetyError, match="ambient PG"):
        safety.run_verified_migrations(None, None, env)
    forbidden.assert_not_called()


@pytest.fixture
def env():
    return {
        "FYND_MIGRATION_TARGET": "test",
        "FYND_MIGRATION_URL": "postgresql+psycopg://fynd_test_user:synthetic-secret@127.0.0.1:56001/fynd_test",
        "FYND_MIGRATION_EXPECTED_HOST": "127.0.0.1",
        "FYND_MIGRATION_EXPECTED_HOST_PORT": "56001",
        "FYND_MIGRATION_EXPECTED_DATABASE": "fynd_test",
        "FYND_MIGRATION_EXPECTED_USER": "fynd_test_user",
        "FYND_MIGRATION_EXPECTED_SERVER_ADDR": "172.17.0.2",
        "FYND_MIGRATION_EXPECTED_SERVER_PORT": "5432",
        "FYND_TEST_PG_HOST_PORT": "56001",
        "FYND_TEST_PG_SERVER_ADDR": "172.17.0.2",
    }


@pytest.mark.parametrize(
    "key",
    [
        "TARGET",
        "URL",
        "EXPECTED_HOST",
        "EXPECTED_HOST_PORT",
        "EXPECTED_DATABASE",
        "EXPECTED_USER",
        "EXPECTED_SERVER_ADDR",
        "EXPECTED_SERVER_PORT",
    ],
)
def test_missing_configuration_before_connection(env, monkeypatch, key):
    env.pop("FYND_MIGRATION_" + key)
    engine = MagicMock(side_effect=AssertionError("must not construct engine"))
    monkeypatch.setattr(safety, "create_engine", engine)
    with pytest.raises(safety.MigrationSafetyError):
        safety.run_verified_migrations(None, None, env)
    engine.assert_not_called()


@pytest.mark.parametrize(
    "key,value",
    [
        ("FYND_MIGRATION_TARGET", "other"),
        ("FYND_MIGRATION_URL", "bad-url"),
        ("FYND_MIGRATION_EXPECTED_DATABASE", "fynd"),
        ("FYND_MIGRATION_EXPECTED_USER", "other"),
        ("FYND_MIGRATION_EXPECTED_HOST", "localhost"),
        ("FYND_MIGRATION_EXPECTED_HOST_PORT", "5432"),
        ("FYND_TEST_PG_HOST_PORT", ""),
        ("FYND_TEST_PG_SERVER_ADDR", ""),
        ("FYND_MIGRATION_EXPECTED_HOST_PORT", "056001"),
        ("FYND_MIGRATION_EXPECTED_SERVER_ADDR", "bad"),
        ("PGSERVICE", "unexpected"),
    ],
)
def test_invalid_configuration(env, key, value):
    env[key] = value
    with pytest.raises(safety.MigrationSafetyError):
        safety.validate_configuration(env)


@pytest.mark.parametrize(
    "query",
    [
        "host=x",
        "hostaddr=192.0.2.1",
        "port=5432",
        "dbname=x",
        "user=x",
        "service=x",
        "host=x&port=5432",
    ],
)
def test_overrides_rejected(env, query):
    env["FYND_MIGRATION_URL"] += "?" + query
    with pytest.raises(safety.MigrationSafetyError):
        safety.validate_configuration(env)


@pytest.mark.parametrize("mode", ["development", "test", "production"])
def test_explicit_modes(env, mode):
    env["FYND_MIGRATION_TARGET"] = mode
    assert safety.validate_configuration(env).database == "fynd_test"


def connection(identity=None):
    result = MagicMock()
    result.execute.return_value.one.return_value = identity or (
        "fynd_test",
        "fynd_test_user",
        "172.17.0.2/32",
        5432,
        "on",
    )
    return result


@pytest.mark.parametrize(
    "index,value", [(0, "wrong"), (1, "wrong"), (2, "172.17.0.3"), (3, 9999), (4, "off")]
)
def test_identity_failure_rollback(env, index, value):
    row = ["fynd_test", "fynd_test_user", "172.17.0.2", 5432, "on"]
    row[index] = value
    conn = connection(row)
    with pytest.raises(safety.MigrationSafetyError):
        safety.verify_identity(conn, safety.validate_configuration(env))
    conn.exec_driver_sql.assert_called_once_with("BEGIN READ ONLY")
    conn.rollback.assert_called_once()


@pytest.mark.parametrize(
    "heads",
    [
        (),
        ("d3a91b6f47c2",),
        ("e4f72a9c610b",),
        ("head",),
        ("base",),
        ("e4f72",),
        ("unknown",),
        ("d3a91b6f47c2", "e4f72a9c610b"),
    ],
)
def test_verified_connection_reused_and_revision_checked(env, monkeypatch, heads):
    conn = connection()
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    factory = MagicMock(return_value=engine)
    monkeypatch.setattr(safety, "create_engine", factory)
    monkeypatch.setattr(
        safety.MigrationContext,
        "configure",
        lambda c: SimpleNamespace(get_current_heads=lambda: heads),
    )
    context = MagicMock()
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    if heads in {("head",), ("base",), ("e4f72",), ("unknown",), ("d3a91b6f47c2", "e4f72a9c610b")}:
        with pytest.raises(safety.MigrationSafetyError):
            safety.run_verified_migrations(config, context, env)
        context.run_migrations.assert_not_called()
    else:
        safety.run_verified_migrations(config, context, env)
        assert context.configure.call_args.kwargs["connection"] is conn
        context.run_migrations.assert_called_once()
    factory.assert_called_once()
    engine.connect.assert_called_once()
    engine.dispose.assert_called_once()
    conn.exec_driver_sql.assert_called_once_with("BEGIN READ ONLY")
    assert conn.rollback.called


def test_live_mismatch_prevents_execution(env, monkeypatch):
    conn = connection(("wrong", "wrong", "172.17.0.2", 5432, "on"))
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    monkeypatch.setattr(safety, "create_engine", lambda *a, **k: engine)
    context = MagicMock()
    with pytest.raises(safety.MigrationSafetyError):
        safety.run_verified_migrations(None, context, env)
    context.configure.assert_not_called()
    context.run_migrations.assert_not_called()


@pytest.mark.parametrize("args", [("heads",), ("history",), ("upgrade", "head", "--sql")])
@pytest.mark.parametrize("runner", [False, True])
def test_real_offline_commands_without_application_engine_or_secrets(args, runner):
    # Patch engine construction in-process before invoking the real CLI entry point.
    code = """
import sqlalchemy

def forbidden(*args, **kwargs):
    raise AssertionError('database engine must not be constructed')
sqlalchemy.create_engine = forbidden
from alembic.config import main
main()
"""
    if runner:
        code = code.replace(
            "from alembic.config import main", "from app.migration_runner import cli as main"
        )
    child_env = {
        k: v for k, v in os.environ.items() if not k.startswith(("FYND_", "PG", "POSTGRES"))
    }
    child_env["DATABASE_URL"] = "postgresql://unused:synthetic-secret@invalid.invalid/unused"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code, *args],
        cwd=Path(__file__).parents[1],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = proc.stdout + proc.stderr
    assert "synthetic-secret" not in output
    assert "postgresql://" not in output
    assert proc.returncode == 0, output


@pytest.mark.parametrize("stage", ["connect", "query"])
def test_driver_failures_redacted_and_disposed(env, monkeypatch, stage):
    conn = connection()
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    failure = RuntimeError(env["FYND_MIGRATION_URL"])
    if stage == "connect":
        engine.connect.side_effect = failure
    else:
        conn.execute.side_effect = failure
    monkeypatch.setattr(safety, "create_engine", lambda *a, **k: engine)
    context = MagicMock()
    with pytest.raises(safety.MigrationSafetyError) as caught:
        safety.run_verified_migrations(None, context, env)
    assert "synthetic-secret" not in str(caught.value)
    assert caught.value.__suppress_context__
    context.run_migrations.assert_not_called()
    engine.dispose.assert_called_once()
    if stage == "query":
        conn.rollback.assert_called_once()


def test_cleanup_failure_after_execution_is_sanitized(env, monkeypatch):
    conn = connection()
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    monkeypatch.setattr(
        safety.MigrationContext,
        "configure",
        lambda c: SimpleNamespace(get_current_heads=lambda: ("0001_initial",)),
    )
    engine.dispose.side_effect = RuntimeError("synthetic-secret disposal failure")
    monkeypatch.setattr(safety, "create_engine", lambda *a, **k: engine)
    context = MagicMock()
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    with pytest.raises(safety.MigrationSafetyError) as caught:
        safety.run_verified_migrations(config, context, env)
    assert "synthetic-secret" not in str(caught.value)
    assert caught.value.__suppress_context__
    context.run_migrations.assert_called_once()


def test_execution_and_cleanup_failures_preserve_sanitized_diagnostic(env, monkeypatch):
    engine = MagicMock()
    conn = connection()
    engine.connect.return_value.__enter__.return_value = conn
    conn.execute.side_effect = RuntimeError("synthetic-secret execution failure")
    engine.dispose.side_effect = RuntimeError("synthetic-secret cleanup failure")
    monkeypatch.setattr(safety, "create_engine", lambda *a, **k: engine)
    with pytest.raises(safety.MigrationSafetyError) as caught:
        safety.run_verified_migrations(None, None, env)
    assert str(caught.value) == "Migration execution refused or failed; credentials suppressed"
    assert "synthetic-secret" not in str(caught.value)
    assert caught.value.__suppress_context__
    assert "cleanup failure" not in str(caught.value)


def test_migration_execution_failure_precedes_disposal_failure(env, monkeypatch):
    events = []
    conn = connection()
    conn.rollback.side_effect = lambda: events.append("identity_rollback")
    engine = MagicMock()
    engine.connect.return_value.__enter__.return_value = conn
    engine.dispose.side_effect = lambda: (
        events.append("dispose"),
        (_ for _ in ()).throw(RuntimeError("cleanup-marker")),
    )
    monkeypatch.setattr(safety, "create_engine", lambda *a, **k: engine)
    monkeypatch.setattr(
        safety.MigrationContext,
        "configure",
        lambda *_a, **_kw: SimpleNamespace(get_current_heads=lambda: ("0001_initial",)),
    )
    context = MagicMock()
    context.run_migrations.side_effect = lambda: (
        events.append("migration"),
        (_ for _ in ()).throw(RuntimeError(env["FYND_MIGRATION_URL"] + " execution-marker")),
    )
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))

    with pytest.raises(safety.MigrationSafetyError) as caught:
        safety.run_verified_migrations(config, context, env)

    assert events.index("identity_rollback") < events.index("migration")
    assert events.index("migration") < events.index("dispose")
    context.run_migrations.assert_called_once()
    engine.dispose.assert_called_once()
    assert str(caught.value) == ("Migration execution refused or failed; credentials suppressed")
    assert caught.value.__suppress_context__
    assert "synthetic-secret" not in str(caught.value)
    assert "execution-marker" not in str(caught.value)
    assert "cleanup-marker" not in str(caught.value)
    assert "127.0.0.1" not in str(caught.value)


@pytest.mark.parametrize(
    "args",
    [
        ("check",),
        ("-c", "alembic.ini", "check"),
        ("--config", "alembic.ini", "check"),
        ("revision", "--autogenerate"),
        ("-c", "alembic.ini", "--config", "alembic.ini", "check"),
    ],
)
def test_runner_cli_autogeneration_rejected_before_engine(args):
    code = f"""
import os
import runpy
import sys
import sqlalchemy
import psycopg
import app.migration_safety as safety
def forbidden(*args, **kwargs):
    raise AssertionError('FORBIDDEN_DATABASE_ACCESS')
safety.create_engine = forbidden
sqlalchemy.create_engine = forbidden
sqlalchemy.engine.Engine.connect = forbidden
psycopg.connect = forbidden
safety.validate_configuration(os.environ)
sys.argv = ['app.migration_runner', *{args!r}]
runpy.run_module('app.migration_runner', run_name='__main__')
"""
    child_env = {
        k: v for k, v in os.environ.items() if not k.startswith(("FYND_", "PG", "POSTGRES"))
    }
    child_env.update(
        {
            "FYND_MIGRATION_TARGET": "test",
            "FYND_MIGRATION_URL": "postgresql+psycopg://fynd_test_user:synthetic@127.0.0.1:56001/fynd_test",
            "FYND_MIGRATION_EXPECTED_HOST": "127.0.0.1",
            "FYND_MIGRATION_EXPECTED_HOST_PORT": "56001",
            "FYND_MIGRATION_EXPECTED_DATABASE": "fynd_test",
            "FYND_MIGRATION_EXPECTED_USER": "fynd_test_user",
            "FYND_MIGRATION_EXPECTED_SERVER_ADDR": "172.17.0.2",
            "FYND_MIGRATION_EXPECTED_SERVER_PORT": "5432",
            "FYND_TEST_PG_HOST_PORT": "56001",
            "FYND_TEST_PG_SERVER_ADDR": "172.17.0.2",
        }
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=Path(__file__).parents[1],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=20,
    )
    output = proc.stdout + proc.stderr
    assert proc.returncode != 0
    assert "Autogeneration requires" in output
    assert "FORBIDDEN_DATABASE_ACCESS" not in output


@pytest.mark.parametrize("entrypoint", ["check", "revision"])
def test_runner_programmatic_autogeneration_rejected(env, monkeypatch, entrypoint):
    import sqlalchemy

    from app import migration_runner

    safety.validate_configuration(env)
    forbidden = MagicMock(side_effect=AssertionError("database access forbidden"))
    monkeypatch.setattr(safety, "create_engine", forbidden)
    monkeypatch.setattr(sqlalchemy.engine.Engine, "connect", forbidden)
    monkeypatch.setattr(migration_runner.command, entrypoint, forbidden)
    config = Config(str(Path(__file__).parents[1] / "alembic.ini"))
    with pytest.raises(safety.MigrationSafetyError, match="Autogeneration requires"):
        if entrypoint == "check":
            migration_runner.check(config)
        else:
            migration_runner.revision(config, autogenerate=True)
    forbidden.assert_not_called()


@pytest.mark.parametrize("operation,revision", [("upgrade", "head"), ("downgrade", "base")])
def test_runner_online_commands_reach_verified_preflight(monkeypatch, operation, revision):
    from app import migration_runner

    # Alembic fileConfig otherwise disables application loggers for subsequent tests.
    monkeypatch.setattr("logging.config.fileConfig", lambda *args, **kwargs: None)
    preflight = MagicMock()
    forbidden = MagicMock(side_effect=AssertionError("engine forbidden"))
    monkeypatch.setattr(safety, "run_verified_migrations", preflight)
    monkeypatch.setattr(safety, "create_engine", forbidden)
    config_path = str(Path(__file__).parents[1] / "alembic.ini")
    migration_runner.cli(["-c", config_path, operation, revision])
    preflight.assert_called_once()
    forbidden.assert_not_called()


def test_application_defaults_and_database_url_are_not_migration_configuration():
    with pytest.raises(safety.MigrationSafetyError):
        safety.validate_configuration(
            {"DATABASE_URL": "postgresql://unused:unused@localhost/fynd", "POSTGRES_DB": "fynd"}
        )
