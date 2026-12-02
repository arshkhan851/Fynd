import json
import os
import sys
import time

import pytest

from app.discovery import supervisor


def _command(body):
    code = '''
import sys
if sys.stdin.buffer.read(1) != b"G":
    raise SystemExit(2)
import site
site.main()
sys.stdin.buffer.read()
sys.stderr.buffer.write(b"FYND_WORKER_READY\\n")
sys.stderr.buffer.flush()
''' + body
    return [sys.executable, "-I", "-S", "-B", "-c", code]


def test_environment_excludes_database_proxy_python_and_ambient_credentials(monkeypatch, tmp_path):
    for key in ("DATABASE_URL", "POSTGRES_PASSWORD", "HTTP_PROXY", "PYTHONPATH",
                "KAGGLE_API_TOKEN", "UNRELATED_SECRET"):
        monkeypatch.setenv(key, "must-not-inherit")
    config = supervisor.WorkerSettings(model="fixture", kaggle_api_token="explicit-token")
    env = supervisor.child_environment(config, tmp_path, "kaggle")
    assert env["KAGGLE_API_TOKEN"] == "explicit-token"
    assert "explicit-token" not in repr(config)
    assert env["USERPROFILE"] == str(tmp_path)
    assert all(env.get(key) != "must-not-inherit" for key in os.environ)
    assert "KAGGLE_API_TOKEN" not in supervisor.child_environment(config, tmp_path, "html")


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
def test_real_worker_import_is_database_free_and_environment_isolated(tmp_path):
    body = f'''
import os
sys.path.insert(0, {str(supervisor.API_ROOT)!r})
from app.discovery import worker
assert "app.database" not in sys.modules
assert "app.discovery.persistence" not in sys.modules
assert "sqlalchemy" not in sys.modules
assert "DATABASE_URL" not in os.environ
sys.stdout.buffer.write(b"safe")
'''
    settings = supervisor.WorkerSettings()
    output = supervisor._exchange(
        _command(body), supervisor.child_environment(settings, tmp_path, "html"), b"{}",
        settings.limits, time.monotonic() + 10,
    )
    assert output == b"safe"


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
@pytest.mark.parametrize("channel", ["stdout", "stderr"])
def test_output_flood_is_bounded_and_worker_reaped(channel, tmp_path):
    limits = supervisor.WorkerLimits(stdout_bytes=4096, stderr_bytes=4096)
    body = f"sys.{channel}.buffer.write(b'x' * 100000); sys.{channel}.buffer.flush()"
    with pytest.raises(supervisor.WorkerFailure, match="output_limit"):
        supervisor._exchange(_command(body), supervisor.child_environment(
            supervisor.WorkerSettings(), tmp_path, "html"
        ), b"{}", limits, time.monotonic() + 10)


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
def test_blocked_execution_is_terminated_at_total_deadline(tmp_path):
    start = time.monotonic()
    with pytest.raises(supervisor.WorkerFailure, match="timeout"):
        supervisor._exchange(
            _command("import time; time.sleep(60)"),
            supervisor.child_environment(supervisor.WorkerSettings(), tmp_path, "html"),
            b"{}", supervisor.WorkerLimits(), start + 0.5,
        )
    assert time.monotonic() - start < 5


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
def test_job_kills_descendant_even_after_normal_worker_exit(tmp_path):
    body = '''
import subprocess
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(60)"])
sys.stdout.write(str(child.pid))
sys.stdout.flush()
'''
    raw = supervisor._exchange(
        _command(body), supervisor.child_environment(supervisor.WorkerSettings(), tmp_path, "html"),
        b"{}", supervisor.WorkerLimits(), time.monotonic() + 10,
    )
    # An inherited stdout pipe would remain open for 60s if containment failed.
    assert int(raw) > 0


def test_run_worker_binds_ids_and_rejects_mismatched_response(monkeypatch):
    monkeypatch.setattr(supervisor, "authorize_source_execution", lambda *a, **k: None)

    def fake(command, env, payload, limits, deadline):
        request = json.loads(payload)
        return json.dumps({
            **{k: request[k] for k in ("protocol_version", "request_id")},
            "source_id": "other", "adapter_kind": "unresolved", "outcome": "failed",
            "failure_category": "adapter_error",
        }).encode()

    monkeypatch.setattr(supervisor, "_exchange", fake)
    with pytest.raises(supervisor.WorkerFailure, match="invalid_response"):
        supervisor.run_worker("fixture")


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
def test_startup_timeout_before_ready(tmp_path):
    command = [sys.executable, "-I", "-c", "import time; time.sleep(60)"]
    limits = supervisor.WorkerLimits(startup_seconds=0.2)
    with pytest.raises(supervisor.WorkerFailure, match="timeout"):
        supervisor._exchange(command, supervisor.child_environment(
            supervisor.WorkerSettings(), tmp_path, "html"
        ), b"{}", limits, time.monotonic() + 10)


@pytest.mark.skipif(os.name != "nt", reason="Windows job lifecycle")
def test_assignment_failure_keeps_application_gate_closed_and_reaps_worker(monkeypatch, tmp_path):
    processes = []
    popen = supervisor.subprocess.Popen

    def capture(*args, **kwargs):
        process = popen(*args, **kwargs)
        processes.append(process)
        return process

    class RejectedJob:
        def assign(self, pid):
            raise OSError("fixture containment failure")

        def close(self):
            pass

    monkeypatch.setattr(supervisor, "WindowsJob", RejectedJob)
    monkeypatch.setattr(supervisor.subprocess, "Popen", capture)
    marker = tmp_path / "application-ran"
    with pytest.raises(supervisor.WorkerFailure, match="worker_exit"):
        supervisor._exchange(
            _command(f"from pathlib import Path; Path({str(marker)!r}).touch()"),
            supervisor.child_environment(supervisor.WorkerSettings(), tmp_path, "html"),
            b"{}", supervisor.WorkerLimits(), time.monotonic() + 10,
        )
    assert not marker.exists()
    assert len(processes) == 1 and processes[0].poll() is not None
    assert all(stream.closed for stream in
               (processes[0].stdin, processes[0].stdout, processes[0].stderr))
