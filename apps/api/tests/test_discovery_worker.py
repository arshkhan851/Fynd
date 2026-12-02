import ast
import io
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.discovery import worker
from app.discovery.candidates import TextObservation
from app.discovery.orchestration import AuthorizedExtractionResult
from app.discovery.registry import RegistryError
from app.discovery.worker_protocol import parse_response


def _request(source_id="fixture-source"):
    return {
        "protocol_version": 1,
        "request_id": str(uuid4()),
        "source_id": source_id,
        "trigger": "manual",
    }


def test_worker_denial_precedes_adapter_import_and_external_client_construction(monkeypatch):
    def deny(*args, **kwargs):
        raise RegistryError("source fixture-source fetch refused: denied")

    monkeypatch.setattr("app.discovery.registry.authorize_source_execution", deny)
    forbidden = {
        "app.discovery.ollama", "app.discovery.orchestration", "app.discovery.kaggle",
        "app.discovery.pipeline", "app.discovery.persistence",
        "app.discovery.extraction_persistence",
    }
    original_import = __import__

    def guarded_import(name, *args, **kwargs):
        if name in forbidden:
            raise AssertionError(f"unauthorized worker imported {name}")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", guarded_import)
    request = worker.parse_request(json.dumps(_request()).encode())
    response = worker.execute_request(request)
    assert response.outcome == "unauthorized"
    assert response.failure_category == "authorization_denied"


def test_worker_rechecks_authorization_before_constructing_ollama(monkeypatch):
    source = SimpleNamespace(
        id="fixture-source", access={"method": "html"}, adapter="ignored",
        homepage_url="https://example.test/",
    )
    calls = 0

    def authorize(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return source
        raise RegistryError("source fixture-source fetch refused: revoked")

    monkeypatch.setattr("app.discovery.registry.authorize_source_execution", authorize)

    class ForbiddenClient:
        def __init__(self, **kwargs):
            raise AssertionError("model client constructed after authorization denial")

    monkeypatch.setattr("app.discovery.ollama.OllamaExtractionClient", ForbiddenClient)
    request = worker.parse_request(json.dumps(_request()).encode())
    response = worker.execute_request(request)
    assert calls == 2
    assert response.outcome == "unauthorized"
    assert response.failure_category == "authorization_denied"


def test_worker_html_dispatch_is_fixed_and_returns_bounded_plain_data(monkeypatch):
    source = SimpleNamespace(
        id="fixture-source", access={"method": "html"},
        adapter="some.untrusted.registry.string", homepage_url="https://example.test/",
    )
    monkeypatch.setattr("app.discovery.registry.authorize_source_execution", lambda *a, **k: source)

    class FakeClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    extraction = SimpleNamespace(
        source_text="Fynd Demo is open.",
        observations={"title": SimpleNamespace(value="Fynd Demo", excerpt="Fynd Demo")},
    )
    monkeypatch.setattr("app.discovery.ollama.OllamaExtractionClient", FakeClient)
    monkeypatch.setattr(
        "app.discovery.orchestration.AuthorizedSourceExtraction",
        lambda *args, **kwargs: SimpleNamespace(extract=lambda *a, **k: extraction),
    )
    request = worker.parse_request(json.dumps(_request()).encode())
    result = worker.execute_request(request)
    encoded = worker.serialize_response(result)
    parsed = parse_response(encoded, expected_request_id=request.request_id,
                            expected_source_id=request.source_id,
                            expected_adapter_kind="authorized_html")
    assert parsed.source_text == extraction.source_text
    assert parsed.observations[0]["evidence"] == "Fynd Demo"


def test_worker_stdout_contains_only_protocol_and_malformed_input_is_rejected():
    stdin = io.BytesIO(b"not-json")
    stdout = io.BytesIO()
    stderr = io.StringIO()
    assert worker.run(stdin, stdout, stderr) == 2
    assert stdout.getvalue() == b""
    assert "malformed request" in stderr.getvalue()


def test_worker_suppresses_injected_diagnostics_and_exception_text(monkeypatch):
    secret = "password=top-secret-token"

    def noisy_failure(request):
        print(f"library diagnostic {secret}")
        print("exception detail: private traceback", file=sys.stderr)
        raise RuntimeError(secret)

    monkeypatch.setattr(worker, "execute_request", noisy_failure)
    request_payload = _request()
    stdout = io.BytesIO()
    stderr = io.StringIO()
    status = worker.run(
        io.BytesIO(json.dumps(request_payload).encode()), stdout, stderr
    )
    assert status == 0
    output = stdout.getvalue().decode()
    assert secret not in output
    assert "private traceback" not in output
    assert secret not in stderr.getvalue()
    assert "private traceback" not in stderr.getvalue()
    response = parse_response(
        stdout.getvalue(), expected_request_id=request_payload["request_id"],
        expected_source_id=request_payload["source_id"],
    )
    assert response.failure_category == "adapter_error"
    assert stderr.getvalue() == "worker execution failed (adapter_error)\n"


def test_extraction_result_constructor_remains_backward_compatible():
    result = AuthorizedExtractionResult(
        registry_source_id="fixture-source",
        source_url="https://example.test/event",
        publisher_name="Fixture",
        source_kind="aggregator",
        allowed_hosts=("example.test",),
        observations={"title": TextObservation("Demo", "Demo")},
    )
    assert result.source_text == ""


@pytest.mark.parametrize("fail", [False, True])
def test_descriptor_and_python_diagnostics_are_suppressed_in_worker_process(fail):
    script = '''
import os
import sys
from app.discovery import worker
def fake(request):
    os.write(1, b"password=descriptor-secret")
    os.write(2, b"token=descriptor-secret")
    print("python-secret")
    print("stderr-secret", file=sys.stderr)
    sys.__stdout__.write("buffered-secret")
    if sys.argv[1] == "fail":
        raise RuntimeError("exception-secret")
    return worker._response(request, "unresolved", "unauthorized",
                            failure_category="authorization_denied")
worker.execute_request = fake
raise SystemExit(worker.main())
'''
    request = _request()
    result = subprocess.run(
        [sys.executable, "-B", "-c", script, "fail" if fail else "success"],
        input=json.dumps(request).encode(), capture_output=True, timeout=10,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert result.returncode == 0
    assert b"secret" not in result.stdout + result.stderr
    response = parse_response(
        result.stdout, expected_request_id=request["request_id"],
        expected_source_id=request["source_id"],
    )
    assert response.failure_category == ("adapter_error" if fail else "authorization_denied")
    assert result.stderr == (b"worker execution failed (adapter_error)\r\n" if fail
                             and sys.platform == "win32" else
                             b"worker execution failed (adapter_error)\n" if fail else b"")


def test_worker_module_has_no_database_or_persistence_imports():
    source_path = Path(worker.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
    assert not any(
        "sqlalchemy" in name or "persistence" in name or name.endswith(".pipeline")
        for name in imported
    )
