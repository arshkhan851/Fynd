import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.discovery import cli, execution
from app.discovery.candidates import DiscoveryCandidate
from app.discovery.kaggle import KaggleDiscoveryAdapter, KaggleDiscoveryError
from app.discovery.persistence import DiscoverySummary
from app.discovery.registry import RegistryError


@pytest.fixture(autouse=True)
def fake_html_preparation(monkeypatch):
    monkeypatch.setattr(execution, "prepare_html", lambda *a, **k: object())
    monkeypatch.setattr(execution, "enroll_session", lambda *a: None)


def _source(
    source_id,
    *,
    method="html",
    adapter="app.discovery.fixture",
    allowed_hosts=None,
):
    return SimpleNamespace(
        id=source_id,
        homepage_url=f"https://{source_id}.example.test/events",
        adapter=adapter,
        access={"method": method, "allowed_hosts": allowed_hosts or [f"{source_id}.example.test"]},
    )


def _install_registry(monkeypatch, source_ids):
    sources = {source_id: _source(source_id) for source_id in source_ids}
    monkeypatch.setattr(
        execution,
        "authorize_source_execution",
        lambda source_id, _path: sources[source_id],
    )
    return sources


def test_selected_source_execution_returns_structured_success(monkeypatch):
    calls = []
    sources = _install_registry(monkeypatch, ["alpha"])

    def authorize(source_id, registry_path):
        calls.append(("authorize", source_id, registry_path))
        return sources[source_id]

    monkeypatch.setattr(execution, "authorize_source_execution", authorize)

    def run(session, source, prepared, **kwargs):
        source_id, source_url = source.id, source.homepage_url
        calls.append(("pipeline", session, source_id, source_url, kwargs))
        return DiscoverySummary(discovered=1, skipped=2, skipped_fields=("format",))

    monkeypatch.setattr(execution, "_persist_source", run)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["alpha"], ollama_client=object(), registry_path="fixture.toml"
        )

    assert result.outcomes == (
        execution.SourceExecutionOutcome(
            "alpha",
            "succeeded",
            sources["alpha"].homepage_url,
            DiscoverySummary(discovered=1, skipped=2, skipped_fields=("format",)),
        ),
    )
    assert calls[1][0:1] == ("pipeline",)
    assert calls[1][2:4] == ("alpha", sources["alpha"].homepage_url)
    assert calls[1][4]["registry_path"] == "fixture.toml"
    assert calls[0] == ("authorize", "alpha", "fixture.toml")


def test_scheduled_trigger_is_forwarded_to_authorization_and_pipeline(monkeypatch):
    source = _source("alpha")
    calls = []

    def authorize(source_id, registry_path, *, trigger):
        calls.append(("authorize", source_id, registry_path, trigger))
        return source

    def run(_session, source, prepared, **kwargs):
        source_id = source.id
        calls.append(("pipeline", source_id, kwargs["trigger"]))
        return DiscoverySummary(discovered=1)

    monkeypatch.setattr(execution, "authorize_source_execution", authorize)
    monkeypatch.setattr(execution, "_persist_source", run)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["alpha"], ollama_client=object(), trigger="scheduled"
        )

    assert result.outcomes[0].status == "succeeded"
    assert calls == [
        ("authorize", "alpha", None, "scheduled"),
        ("pipeline", "alpha", "scheduled"),
    ]


def test_scheduled_authorization_denial_precedes_pipeline(monkeypatch):
    calls = []

    def authorize(source_id, _registry_path, *, trigger):
        calls.append(("authorize", source_id, trigger))
        raise RegistryError("source alpha fetch refused: scheduled trigger not authorized")

    monkeypatch.setattr(execution, "authorize_source_execution", authorize)
    monkeypatch.setattr(
        execution,
        "_persist_source",
        lambda *_args, **_kwargs: pytest.fail("denied scheduled source reached pipeline"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["alpha"], ollama_client=object(), trigger="scheduled"
        )

    assert calls == [("authorize", "alpha", "scheduled")]
    assert result.outcomes[0].status == "unauthorized"


def test_scheduled_denial_precedes_kaggle_adapter_construction(monkeypatch):
    monkeypatch.setattr(
        execution,
        "authorize_source_execution",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RegistryError("source kaggle fetch refused: scheduled grant denied")
        ),
    )
    monkeypatch.setattr(
        execution,
        "KaggleDiscoveryAdapter",
        lambda **_kwargs: pytest.fail("denied scheduled source constructed adapter"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["kaggle"], ollama_client=object(), trigger="scheduled"
        )

    assert result.outcomes[0].status == "unauthorized"


def test_scheduled_trigger_reaches_kaggle_adapter_reauthorization(monkeypatch):
    source = _source(
        "kaggle",
        method="official_client",
        adapter="app.discovery.kaggle",
        allowed_hosts=["kaggle.com"],
    )
    events = []

    def authorize_executor(source_id, _path, *, trigger):
        events.append(("executor_authorization", source_id, trigger))
        return source

    def authorize_adapter(source_id, _path, *, trigger):
        events.append(("adapter_authorization", source_id, trigger))
        return source

    class FakeApi:
        def authenticate(self):
            events.append(("authenticate",))

        def competitions_list(self, **_kwargs):
            events.append(("request",))
            return SimpleNamespace(competitions=[], next_page_token=None)

    monkeypatch.setattr(execution, "authorize_source_execution", authorize_executor)
    monkeypatch.setattr(
        "app.discovery.kaggle.authorize_source_execution", authorize_adapter
    )
    monkeypatch.setattr(
        KaggleDiscoveryAdapter,
        "_default_api",
        staticmethod(lambda: (events.append(("client",)) or FakeApi())),
    )
    monkeypatch.setattr(
        execution,
        "persist_candidates",
        lambda *_args, **_kwargs: (events.append(("persist",)) or DiscoverySummary()),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["kaggle"], ollama_client=object(), trigger="scheduled"
        )

    assert result.outcomes[0].status == "failed"
    assert events == [
        ("executor_authorization", "kaggle", "scheduled"),
        ("adapter_authorization", "kaggle", "scheduled"),
        ("client",),
        ("authenticate",),
        ("request",),
        ("executor_authorization", "kaggle", "scheduled"),
        ("persist",),
    ]


def test_unsupported_execution_trigger_fails_before_authorization(monkeypatch):
    monkeypatch.setattr(
        execution,
        "authorize_source_execution",
        lambda *_args, **_kwargs: pytest.fail("authorization ran for unsupported trigger"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session, pytest.raises(ValueError, match="trigger must be"):
        execution.execute_selected_sources(
            session, ["alpha"], ollama_client=object(), trigger="automatic"
        )


def test_unauthorized_and_missing_sources_have_outcomes_without_pipeline(monkeypatch):
    sources = {"denied": _source("denied")}

    def authorize(source_id, _path):
        if source_id not in sources:
            raise RegistryError(f"source {source_id} is not registered")
        raise RegistryError(f"source {source_id} fetch refused: permission denied")

    monkeypatch.setattr(execution, "authorize_source_execution", authorize)
    monkeypatch.setattr(
        execution,
        "_persist_source",
        lambda *_args, **_kwargs: pytest.fail("pipeline ran for unavailable source"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["denied", "missing"], ollama_client=object()
        )

    assert [(item.source_id, item.status) for item in result.outcomes] == [
        ("denied", "unauthorized"),
        ("missing", "not_found"),
    ]
    assert "fetch refused" in result.outcomes[0].reason
    assert result.outcomes[1].reason == "source missing is not registered"


@pytest.mark.parametrize(
    "source_ids, error",
    [
        (["a", "b", "c", "d", "e", "f"], "at most 5"),
        (["a", "a"], "duplicate source IDs"),
        ([], "at least one"),
        (["a", ""], "non-empty strings"),
    ],
)
def test_selection_validation_happens_before_authorization_or_pipeline(
    monkeypatch, source_ids, error
):
    monkeypatch.setattr(
        execution,
        "authorize_source_execution",
        lambda *_args: pytest.fail("authorization ran for invalid selection"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session, pytest.raises(ValueError, match=error):
        execution.execute_selected_sources(
            session, source_ids, ollama_client=object()
        )


def test_source_failure_rolls_back_its_savepoint_and_later_source_succeeds(monkeypatch):
    _install_registry(monkeypatch, ["first", "second"])
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE execution_rows (source_id TEXT NOT NULL)"))

    def run(session, source, prepared, **_kwargs):
        source_id = source.id
        session.execute(
            text("INSERT INTO execution_rows (source_id) VALUES (:source_id)"),
            {"source_id": source_id},
        )
        if source_id == "first":
            raise RuntimeError("simulated pipeline failure")
        return DiscoverySummary(discovered=1)

    monkeypatch.setattr(execution, "_persist_source", run)
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["first", "second"], ollama_client=object()
        )
        persisted = session.scalars(text("SELECT source_id FROM execution_rows")).all()

    assert [(item.source_id, item.status) for item in result.outcomes] == [
        ("first", "failed"),
        ("second", "succeeded"),
    ]
    assert result.outcomes[0].reason == "execution failed (RuntimeError)"
    assert persisted == ["second"]


def test_persistence_failure_summary_is_not_reported_as_success(monkeypatch):
    _install_registry(monkeypatch, ["alpha"])
    monkeypatch.setattr(
        execution,
        "_persist_source",
        lambda *_args, **_kwargs: DiscoverySummary(failed=1),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["alpha"], ollama_client=object()
        )
    assert result.outcomes[0].status == "failed"
    assert result.outcomes[0].persistence == DiscoverySummary(failed=1)
    assert result.outcomes[0].reason == "persistence reported a candidate failure"


def test_all_sources_are_prepared_before_any_database_transaction(monkeypatch):
    _install_registry(monkeypatch, ["first", "second"])
    events = []
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        def prepare(source, **kwargs):
            assert not session.in_transaction()
            events.append("prepare:" + source.id)
            return object()

        def persist(_session, source, prepared, **kwargs):
            assert session.in_transaction()
            events.append("persist:" + source.id)
            return DiscoverySummary(discovered=1)

        monkeypatch.setattr(execution, "_prepare_source", prepare)
        monkeypatch.setattr(execution, "_persist_source", persist)
        execution.execute_selected_sources(session, ["first", "second"], ollama_client=object())
    assert events == ["prepare:first", "prepare:second", "persist:first", "persist:second"]


def test_active_caller_transaction_is_refused_before_discovery(monkeypatch):
    monkeypatch.setattr(execution, "_prepare_source", lambda *a, **k: pytest.fail("remote work"))
    with Session(create_engine("sqlite+pysqlite:///:memory:")) as session, session.begin():
        with pytest.raises(ValueError, match="active transaction"):
            execution.execute_selected_sources(session, ["first"], ollama_client=object())


def test_kaggle_source_routes_to_official_client_and_shared_persistence(monkeypatch):
    source = _source(
        "kaggle",
        method="official_client",
        adapter="app.discovery.kaggle",
        allowed_hosts=["kaggle.com"],
    )
    monkeypatch.setattr(execution, "authorize_source_execution", lambda *_args: source)
    calls = []

    class FakeAdapter:
        def __init__(self, *, registry_path):
            calls.append(("adapter", registry_path))

        def discover(self):
            calls.append(("discover",))
            return SimpleNamespace(
                registry_source_id="kaggle",
                candidates=(
                    DiscoveryCandidate(
                        "Kaggle fixture competition",
                        "https://www.kaggle.com/competitions/fixture",
                        "Kaggle",
                        external_id="fixture",
                    ),
                ),
            )

    monkeypatch.setattr(execution, "KaggleDiscoveryAdapter", FakeAdapter)
    monkeypatch.setattr(
        execution,
        "prepare_html",
        lambda *_args, **_kwargs: pytest.fail("HTML pipeline ran for an official-client source"),
    )

    def persist(session, candidates, allowed_hosts, *, registry_source_id):
        calls.append(("persist", session, candidates, allowed_hosts, registry_source_id))
        return DiscoverySummary(discovered=1)

    monkeypatch.setattr(execution, "persist_candidates", persist)
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(
            session, ["kaggle"], ollama_client=object(), registry_path="fixture.toml"
        )

    assert result.outcomes[0].status == "succeeded"
    assert calls[0:2] == [("adapter", "fixture.toml"), ("discover",)]
    assert calls[2][0] == "persist"
    assert calls[2][3:] == ({"kaggle.com"}, "kaggle")


def test_official_client_adapter_identity_mismatch_fails_before_persistence(monkeypatch):
    source = _source(
        "kaggle",
        method="official_client",
        adapter="app.discovery.kaggle",
        allowed_hosts=["kaggle.com"],
    )
    monkeypatch.setattr(execution, "authorize_source_execution", lambda *_args: source)
    monkeypatch.setattr(
        execution,
        "KaggleDiscoveryAdapter",
        lambda **_kwargs: SimpleNamespace(
            discover=lambda: SimpleNamespace(registry_source_id="spoofed", candidates=())
        ),
    )
    monkeypatch.setattr(
        execution,
        "persist_candidates",
        lambda *_args, **_kwargs: pytest.fail("spoofed adapter result reached persistence"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(session, ["kaggle"], ollama_client=object())

    assert result.outcomes[0].status == "failed"
    assert result.outcomes[0].reason == "execution failed (RegistryError)"


def test_unsupported_adapter_configuration_fails_closed_without_execution(monkeypatch):
    source = _source("alpha", method="official_api", adapter="app.discovery.unreviewed")
    monkeypatch.setattr(execution, "authorize_source_execution", lambda *_args: source)
    monkeypatch.setattr(
        execution,
        "_persist_source",
        lambda *_args, **_kwargs: pytest.fail("unsupported source reached HTML pipeline"),
    )
    monkeypatch.setattr(
        execution,
        "KaggleDiscoveryAdapter",
        lambda **_kwargs: pytest.fail("unsupported source constructed an adapter"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(session, ["alpha"], ollama_client=object())

    assert result.outcomes[0] == execution.SourceExecutionOutcome(
        "alpha", "failed", source.homepage_url, reason="execution failed (RegistryError)"
    )


def test_unauthorized_kaggle_never_constructs_adapter(monkeypatch):
    monkeypatch.setattr(
        execution,
        "authorize_source_execution",
        lambda *_args: (_ for _ in ()).throw(RegistryError("source kaggle fetch refused: denied")),
    )
    monkeypatch.setattr(
        execution,
        "KaggleDiscoveryAdapter",
        lambda **_kwargs: pytest.fail("unauthorized source constructed an adapter"),
    )
    engine = create_engine("sqlite+pysqlite:///:memory:")
    with Session(engine) as session:
        result = execution.execute_selected_sources(session, ["kaggle"], ollama_client=object())

    assert result.outcomes[0].status == "unauthorized"


def test_cli_refuses_before_adapter_or_request(monkeypatch):
    called = []
    def deny(*args, **kwargs):
        raise RegistryError("denied")

    monkeypatch.setattr(cli, "authorize_source_execution", deny)
    monkeypatch.setattr(
        cli.KaggleDiscoveryAdapter,
        "discover",
        lambda self: called.append("discover"),
    )
    monkeypatch.setattr(sys, "argv", ["fynd", "--kaggle"])

    assert cli.main() == 1
    assert called == []


def test_direct_adapter_refuses_before_authentication_or_request(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "app.discovery.kaggle.authorize_source_execution",
        lambda *a, **k: (_ for _ in ()).throw(RegistryError("denied")),
    )
    api = type("FakeApi", (), {})()
    api.authenticate = lambda: calls.append("authenticate")
    api.competitions_list = lambda **kwargs: calls.append("request")

    with pytest.raises(KaggleDiscoveryError, match="denied"):
        KaggleDiscoveryAdapter(api=api).discover()
    assert calls == []


def test_missing_registry_stops_direct_adapter_before_client(monkeypatch, tmp_path: Path):
    calls = []
    api = type("FakeApi", (), {})()
    api.authenticate = lambda: calls.append("authenticate")
    def deny(*args, **kwargs):
        raise RegistryError("cannot load registry")

    monkeypatch.setattr("app.discovery.kaggle.authorize_source_execution", deny)

    with pytest.raises(KaggleDiscoveryError, match="cannot load registry"):
        KaggleDiscoveryAdapter(api=api, registry_path=tmp_path / "missing.toml").discover()
    assert calls == []


def test_guard_precedes_authentication_when_guard_allows(monkeypatch):
    order = []
    monkeypatch.setattr(
        "app.discovery.kaggle.authorize_source_execution",
        lambda *a, **k: order.append("guard") or object(),
    )
    api = type("FakeApi", (), {})()
    api.authenticate = lambda: order.append("authenticate")
    api.competitions_list = lambda **kwargs: type(
        "Response", (), {"competitions": [], "next_page_token": None}
    )()

    KaggleDiscoveryAdapter(api=api).discover()
    assert order == ["guard", "authenticate"]


def test_cli_passes_adapter_registry_identity_separately_to_persistence(monkeypatch, capsys):
    captured = {}

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class FakeAdapter:
        def __init__(self, **_kwargs):
            pass

        def discover(self):
            return SimpleNamespace(
                candidates=(),
                skipped=2,
                registry_source_id="kaggle",
            )

    monkeypatch.setattr(sys, "argv", ["fynd-discovery", "--kaggle"])
    monkeypatch.setattr(cli, "authorize_source_execution", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "KaggleDiscoveryAdapter", FakeAdapter)
    monkeypatch.setattr(cli, "SessionLocal", FakeSession)

    def persist(_session, candidates, allowed_hosts, *, registry_source_id):
        captured.update(
            candidates=candidates,
            allowed_hosts=allowed_hosts,
            registry_source_id=registry_source_id,
        )
        return SimpleNamespace(
            discovered=0,
            skipped=1,
            skipped_fields=("format",),
            existing=0,
            failed=0,
        )

    monkeypatch.setattr(cli, "persist_candidates", persist)

    assert cli.main() == 0
    assert captured == {
        "candidates": [],
        "allowed_hosts": {"kaggle.com"},
        "registry_source_id": "kaggle",
    }
    assert json.loads(capsys.readouterr().out) == {
        "discovered": 0,
        "skipped": 2,
        "skipped_observations": 1,
        "skipped_fields": ["format"],
        "existing": 0,
        "failed": 0,
    }
