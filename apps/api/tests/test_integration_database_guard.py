import sys
from types import SimpleNamespace

import pytest
from integration_database_guard import (
    EXPECTED_DATABASE_HOST,
    EXPECTED_DATABASE_NAME,
    EXPECTED_DATABASE_USER,
    guard_isolated_postgres_integration_tests,
    validate_database_target,
    validate_test_host_port,
    verify_live_database_identity,
)
from sqlalchemy.engine import make_url

from app import postgres_test_safety

PG_OVERRIDES = (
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
)


@pytest.mark.parametrize("name", PG_OVERRIDES)
def test_ambient_override_rejected_before_import_or_connection(monkeypatch, name):
    monkeypatch.setenv(name, "synthetic-override")
    monkeypatch.delitem(sys.modules, "app.database", raising=False)
    with pytest.raises(RuntimeError, match="ambient PG"):
        guard_isolated_postgres_integration_tests()
    assert "app.database" not in sys.modules


def test_empty_ambient_override_is_allowed():
    postgres_test_safety.reject_ambient_pg({"PGHOSTADDR": "", "PATH": "example"})


def test_test_engine_connection_parameters_are_bounded(monkeypatch):
    from sqlalchemy import create_engine

    engine = create_engine("postgresql+psycopg://test@127.0.0.1:56001/fynd_test")
    postgres_test_safety.bound_test_engine(engine)
    postgres_test_safety.bound_test_engine(engine)
    parameters = {}
    # Real SQLAlchemy event dispatch; no physical connection is opened.
    engine.dialect.dispatch.do_connect(engine.dialect, None, [], parameters)
    assert parameters["connect_timeout"] == 5
    assert "statement_timeout=30000" in parameters["options"]
    assert "lock_timeout=10000" in parameters["options"]
    monkeypatch.setenv("PGHOSTADDR", "unexpected")
    with pytest.raises(RuntimeError, match="ambient PG"):
        engine.dialect.dispatch.do_connect(engine.dialect, None, [], {})
    engine.dispose()


def test_application_engine_pool_checkout_timeout_is_explicit():
    from app.database import engine

    assert engine.pool.timeout() == 30


def test_stuck_worker_exits_pytest_process_before_cleanup_can_continue(tmp_path):
    import subprocess
    from pathlib import Path

    from integration_database_guard import PERSISTENCE_WORKER_TIMEOUT_EXIT

    helper = Path(__file__).with_name("integration_database_guard.py")
    script = (
        "import sys; sys.path.insert(0,'tests'); "
        "from concurrent.futures import ThreadPoolExecutor; "
        "from threading import Event; "
        "from integration_database_guard import finish_persistence_worker; "
        "e=ThreadPoolExecutor(max_workers=1); f=e.submit(Event().wait); "
        "finish_persistence_worker(e,f,timeout=0.05); print('cleanup must not run')"
    )
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=helper.parent.parent,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert result.returncode == PERSISTENCE_WORKER_TIMEOUT_EXIT
    assert "terminating pytest process" in result.stderr
    assert "cleanup must not run" not in result.stdout


@pytest.mark.parametrize(
    "database_url",
    [
        None,
        "",
        "not-a-url",
        "postgresql://fynd_test_user:secret@localhost:56000/fynd_test",
        "postgresql://fynd_test_user:secret@127.0.0.1:5432/fynd_test",
        "postgresql://fynd_test_user:secret@127.0.0.1:56000/fynd",
        "postgresql://fynd:secret@127.0.0.1:56000/fynd_test",
        "sqlite:///fynd_test.db",
    ],
)
def test_guard_rejects_missing_or_non_isolated_database_urls(database_url):
    with pytest.raises(RuntimeError, match="Integration tests"):
        validate_database_target(database_url, None, "172.17.0.2", "56001")


@pytest.mark.parametrize(
    "target",
    [
        ("127.0.0.1", 56001, "wrong", "fynd_test_user"),
        ("localhost", 56001, "fynd_test", "fynd_test_user"),
        ("127.0.0.1", 5432, "fynd_test", "fynd_test_user"),
        ("127.0.0.1", 56001, "fynd_test", "wrong_user"),
    ],
)
def test_guard_rejects_each_mismatched_identity_component(target):
    host, port, database, user = target
    url = f"postgresql://{user}:not-a-real-secret@{host}:{port}/{database}"
    with pytest.raises(RuntimeError, match="non-isolated database target"):
        validate_database_target(url, None, "172.17.0.2", "56001")


def test_guard_rejects_engine_target_mismatch():
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    wrong_engine = make_url("postgresql://fynd:secret@127.0.0.1:5432/fynd")

    with pytest.raises(RuntimeError, match="SQLAlchemy engine target"):
        validate_database_target(configured, wrong_engine, "172.17.0.2", "56001")


@pytest.mark.parametrize(
    "value",
    [None, "", " 56001", "56001 ", "+56001", "56 001", "56001\n", "５６００１", 56001],
)
def test_guard_rejects_missing_or_malformed_host_port(value):
    with pytest.raises(RuntimeError, match="FYND_TEST_PG_HOST_PORT"):
        validate_test_host_port(value)


@pytest.mark.parametrize("value", ["0", "-1", "65536", "999999"])
def test_guard_rejects_host_ports_outside_valid_range(value):
    with pytest.raises(RuntimeError, match="from 1 to 65535"):
        validate_test_host_port(value)


def test_guard_accepts_canonical_explicit_host_port():
    assert validate_test_host_port("56001") == 56001


def test_guard_rejects_configured_url_port_mismatch():
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56002/fynd_test"

    with pytest.raises(RuntimeError, match="non-isolated database target"):
        validate_database_target(configured, None, "172.17.0.2", "56001")


def test_guard_rejects_engine_url_port_mismatch():
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    wrong_engine = make_url("postgresql://fynd_test_user:secret@127.0.0.1:56002/fynd_test")

    with pytest.raises(RuntimeError, match="SQLAlchemy engine target"):
        validate_database_target(configured, wrong_engine, "172.17.0.2", "56001")


@pytest.mark.parametrize(
    "query",
    [
        "host=example.invalid",
        "hostaddr=192.0.2.10",
        "port=5432",
        "dbname=production",
        "user=production_user",
        "service=production",
        "host=example.invalid&hostaddr=192.0.2.10&port=5432",
    ],
)
def test_guard_rejects_configured_url_query_parameters(query):
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test?" + query

    with pytest.raises(RuntimeError, match="DATABASE_URL query parameters"):
        validate_database_target(configured, None, "172.17.0.2", "56001")


def test_guard_rejects_engine_url_query_parameters():
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    engine_url = make_url(configured + "?hostaddr=192.0.2.10")

    with pytest.raises(RuntimeError, match="engine URL query parameters"):
        validate_database_target(configured, engine_url, "172.17.0.2", "56001")


@pytest.mark.parametrize("expected_address", [None, "", "not-an-ip"])
def test_guard_rejects_missing_or_invalid_expected_server_address(expected_address):
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"

    with pytest.raises(RuntimeError, match="expected .*server address"):
        validate_database_target(configured, None, expected_address, "56001")


def test_module_guard_rejects_missing_url_before_application_database_import(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.setenv("FYND_TEST_PG_HOST_PORT", "56001")

    with pytest.raises(RuntimeError, match="explicit isolated DATABASE_URL"):
        guard_isolated_postgres_integration_tests()


def test_module_guard_rejects_invalid_url_before_importing_database(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "not-a-valid-url")
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.setenv("FYND_TEST_PG_HOST_PORT", "56001")
    monkeypatch.delitem(sys.modules, "app.database", raising=False)

    with pytest.raises(RuntimeError, match="valid isolated DATABASE_URL"):
        guard_isolated_postgres_integration_tests()
    assert "app.database" not in sys.modules


def test_module_guard_rejects_missing_host_port_before_importing_database(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    )
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.delenv("FYND_TEST_PG_HOST_PORT", raising=False)
    monkeypatch.delitem(sys.modules, "app.database", raising=False)

    with pytest.raises(RuntimeError, match="FYND_TEST_PG_HOST_PORT"):
        guard_isolated_postgres_integration_tests()
    assert "app.database" not in sys.modules


@pytest.mark.parametrize("invalid_port", ["not-a-number", " 56001", "65536"])
def test_module_guard_rejects_invalid_host_port_before_importing_database(
    monkeypatch, invalid_port
):
    monkeypatch.setenv(
        "DATABASE_URL", "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    )
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.setenv("FYND_TEST_PG_HOST_PORT", invalid_port)
    monkeypatch.delitem(sys.modules, "app.database", raising=False)

    with pytest.raises(RuntimeError, match="FYND_TEST_PG_HOST_PORT"):
        guard_isolated_postgres_integration_tests()
    assert "app.database" not in sys.modules


def test_module_guard_rejects_configured_query_before_importing_database(monkeypatch):
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test?hostaddr=192.0.2.10",
    )
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.setenv("FYND_TEST_PG_HOST_PORT", "56001")
    monkeypatch.delitem(sys.modules, "app.database", raising=False)

    with pytest.raises(RuntimeError, match="DATABASE_URL query parameters"):
        guard_isolated_postgres_integration_tests()
    assert "app.database" not in sys.modules


def test_module_guard_rejects_engine_query_before_connecting(monkeypatch):
    import app.database

    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"
    engine_url = make_url(configured + "?service=unexpected")

    class ConnectionForbiddenEngine:
        url = engine_url

        def connect(self):
            pytest.fail("identity validation attempted a connection before rejecting URL query")

    monkeypatch.setenv("DATABASE_URL", configured)
    monkeypatch.setenv("FYND_TEST_PG_SERVER_ADDR", "172.17.0.2")
    monkeypatch.setenv("FYND_TEST_PG_HOST_PORT", "56001")
    monkeypatch.setattr(app.database, "engine", ConnectionForbiddenEngine())

    with pytest.raises(RuntimeError, match="engine URL query parameters"):
        guard_isolated_postgres_integration_tests()


def test_guard_accepts_only_the_expected_test_target_and_canonicalizes_server_ip():
    configured = "postgresql://fynd_test_user:secret@127.0.0.1:56001/fynd_test"

    assert validate_database_target(configured, make_url(configured), "172.17.0.2", "56001") == (
        "172.17.0.2"
    )
    assert (EXPECTED_DATABASE_HOST, EXPECTED_DATABASE_NAME, EXPECTED_DATABASE_USER) == (
        "127.0.0.1",
        "fynd_test",
        "fynd_test_user",
    )


class _FakeConnection:
    def __init__(self, identity):
        self.identity = identity
        self.rolled_back = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def exec_driver_sql(self, statement):
        assert statement == "BEGIN READ ONLY"

    def execute(self, _statement):
        return SimpleNamespace(one=lambda: self.identity)

    def rollback(self):
        self.rolled_back = True


class _FakeEngine:
    def __init__(self, connection):
        self.connection = connection

    def connect(self):
        return self.connection


def test_live_identity_check_uses_read_only_transaction_and_rolls_back():
    connection = _FakeConnection(("fynd_test", "fynd_test_user", "172.17.0.2", 5432, "on"))

    verify_live_database_identity(_FakeEngine(connection), "172.17.0.2")

    assert connection.rolled_back is True


def test_live_identity_accepts_host_cidr_form_of_expected_server_address():
    connection = _FakeConnection(("fynd_test", "fynd_test_user", "172.17.0.2/32", 5432, "on"))

    verify_live_database_identity(_FakeEngine(connection), "172.17.0.2")

    assert connection.rolled_back is True


def test_live_identity_rejects_a_different_server_address():
    connection = _FakeConnection(("fynd_test", "fynd_test_user", "172.17.0.3", 5432, "on"))

    with pytest.raises(RuntimeError, match="cannot verify isolated PostgreSQL identity"):
        verify_live_database_identity(_FakeEngine(connection), "172.17.0.2")

    assert connection.rolled_back is True


def test_live_identity_mismatch_fails_closed_and_rolls_back():
    connection = _FakeConnection(("fynd", "fynd", "127.0.0.1", 5432, "off"))

    with pytest.raises(RuntimeError, match="cannot verify isolated PostgreSQL identity"):
        verify_live_database_identity(_FakeEngine(connection), "172.17.0.2")

    assert connection.rolled_back is True
