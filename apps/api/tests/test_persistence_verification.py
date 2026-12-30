"""Offline process/resource safety checks. No Docker or database is accessed."""

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import persistence_verification as runner


@pytest.mark.parametrize("suite", ["persistence", "phase3f", "coordination", "review", "changes"])
def test_explicit_suite_selection(monkeypatch, suite):
    run = runner.VerificationRun("a619d34e7b20", env={}, suite=suite)
    monkeypatch.setattr(run, "verify_runtime", Mock())
    run.call = Mock(return_value="1 passed in 0.1s")
    run.tests()
    assert [c.args[0][-1] for c in run.call.call_args_list] == list(runner.SUITES[suite])
    run.verify_runtime.assert_called_once()


def test_unknown_suite_and_module_rejected():
    with pytest.raises(runner.VerificationError, match="Unknown verification suite"):
        runner.VerificationRun("exact", env={}, suite="all")
    run = runner.VerificationRun("exact", env={})
    run.call = Mock()
    with pytest.raises(runner.VerificationError, match="Unexpected test module"):
        run.test_module("tests/test_competitions.py")
    run.call.assert_not_called()


@pytest.mark.parametrize("suite", ["phase3f", "browser"])
@pytest.mark.parametrize(
    "stage", ["prepare", "create", "start", "verify_runtime", "migrate", "tests"]
)
def test_scoped_failure_blocks_later_work_and_cleans_up(monkeypatch, suite, stage):
    run = runner.VerificationRun("exact", env={}, suite=suite)
    run.creation_attempted = stage != "prepare"
    stages = ["prepare", "create", "start", "verify_runtime", "migrate", "tests"]
    for name in stages + ["cleanup"]:
        monkeypatch.setattr(run, name, Mock())
    getattr(run, stage).side_effect = runner.VerificationError("private")
    expected_cleanup = "cleanup not required" if stage == "prepare" else "cleanup completed"
    with pytest.raises(runner.VerificationError, match=expected_cleanup):
        run.execute()
    for name in stages[stages.index(stage) + 1 :]:
        getattr(run, name).assert_not_called()
    run.cleanup.assert_called_once()


def test_browser_scope_uses_contained_worker_only(monkeypatch):
    run = runner.VerificationRun("exact", env={}, suite="browser")
    monkeypatch.setattr(run, "verify_runtime", Mock())
    run.call = Mock(return_value="FYND_BROWSER_ACCEPTANCE_PASSED\n")
    run.tests()
    assert run.call.call_args.args[0] == [
        sys.executable,
        "-B",
        "-m",
        "tests.run_lifecycle_e2e",
        "--contained-worker",
    ]
    run.verify_runtime.assert_called_once()


@pytest.mark.parametrize("output", ["", "8 skipped", "prefix FYND_BROWSER_ACCEPTANCE_PASSED"])
def test_browser_requires_exact_success_marker(monkeypatch, output):
    run = runner.VerificationRun("exact", env={}, suite="browser")
    monkeypatch.setattr(run, "verify_runtime", Mock())
    run.call = Mock(return_value=output)
    with pytest.raises(runner.VerificationError, match="success was not confirmed"):
        run.tests()


def test_browser_commands_have_no_migrations_or_unrelated_specs():
    from tests.run_lifecycle_e2e import browser_commands

    commands = browser_commands("node", 31001, 31002)
    assert commands[-1][-1] == "test"
    assert "--no-access-log" in commands[0]
    assert "127.0.0.1" in commands[0] and "127.0.0.1" in commands[2]
    assert not any("migration_runner" in command or "pytest" in command for command in commands)


def test_browser_worker_refuses_uncontained_invocation(monkeypatch):
    from tests import run_lifecycle_e2e as worker

    monkeypatch.setattr(sys, "argv", ["worker"])
    with pytest.raises(RuntimeError, match="guarded browser suite"):
        worker.require_containment()


def resource(run, identifier, *, network=False):
    labels = {
        runner.RUN_LABEL: run.nonce,
        "com.docker.compose.project": run.project,
        "com.docker.compose.service": "db",
    }
    return {
        "Id": identifier,
        "Labels": labels,
        "Config": {"Labels": labels},
        "Containers": {},
        "Mounts": [],
    }


@pytest.mark.parametrize(
    "category",
    [
        "container inspection",
        "container ownership",
        "network identity",
        "network address",
        "verifier process setup",
    ],
)
def test_runtime_python_boundaries_block_later_stages(monkeypatch, category):
    run = runner.VerificationRun("exact", env={})
    run.container_id, run.network_id = "a" * 64, "b" * 64
    obj = resource(run, run.container_id)
    obj["NetworkSettings"] = {
        "Networks": {
            "test": {
                "NetworkID": run.network_id,
                "IPAddress": "192.0.2.1",
            }
        }
    }
    if category == "container ownership":
        obj["Id"] = "wrong"
    elif category == "network identity":
        obj["NetworkSettings"]["Networks"] = {}
    elif category == "network address":
        del obj["NetworkSettings"]["Networks"]["test"]["IPAddress"]
    inspect = Mock(return_value=obj)
    if category == "container inspection":
        inspect.side_effect = RuntimeError("private-diagnostic-secret")
    monkeypatch.setattr(run, "inspect", inspect)
    for stage in ("prepare", "create", "start", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, stage, Mock())
    with pytest.raises(runner.VerificationError) as error:
        run.execute()
    assert category in str(error.value)
    assert "private-diagnostic-secret" not in str(error.value)
    assert "cleanup not required" in str(error.value)
    assert "runner_sha256=" in str(error.value)
    run.cleanup.assert_called_once()
    run.migrate.assert_not_called()
    run.tests.assert_not_called()


def test_source_identity_hash_and_fallback(monkeypatch):
    import re

    assert re.fullmatch(r"[a-f0-9]{64}", runner.runner_source_hash())
    monkeypatch.setattr(runner.Path, "read_bytes", Mock(side_effect=OSError("secret")))
    assert runner.runner_source_hash() == "unavailable"


@pytest.mark.parametrize("boundary", ["job", "launch", "communication"])
def test_verifier_process_boundaries_suppress_details(monkeypatch, boundary):
    if os.name != "nt":
        pytest.skip("Windows process setup")
    from app.discovery import windows_job

    job = Mock()
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    process = Mock()
    monkeypatch.setattr(runner, "terminate_child", Mock())
    popen = Mock(return_value=process)
    monkeypatch.setattr(runner, "ContainedPopen", popen)
    if boundary == "job":
        windows_job.WindowsJob.side_effect = OSError("private-secret")
    elif boundary == "launch":
        popen.side_effect = OSError("private-secret")
    else:
        process.communicate.side_effect = UnicodeError("private-secret")
    with pytest.raises(runner.RuntimeBoundaryError) as error:
        runner.run_command(
            ["powershell.exe", "-File", "verify-test-postgres-runtime.ps1"],
            env={},
            cwd=runner.ROOT,
            timeout=10,
        )
    expected = (
        "Windows Job Object setup" if boundary == "job" else "verifier launch or communication"
    )
    assert str(error.value) == expected
    assert error.value.__suppress_context__
    if boundary == "communication":
        runner.terminate_child.assert_called_once_with(process, job)


def test_environment_is_explicit_and_secrets_not_inherited():
    result = runner.controlled_environment(
        {
            "PATH": "test",
            "DATABASE_URL": "secret",
            "RESEND_API_KEY": "secret",
            "PYTHONPATH": "unsafe",
        }
    )
    assert set(result) == {
        "PATH",
        "PYTHON_DOTENV_DISABLED",
        "PYTHONDONTWRITEBYTECODE",
        "COMPOSE_DISABLE_ENV_FILE",
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
    }
    with pytest.raises(RuntimeError, match="ambient PG"):
        runner.controlled_environment({"PGHOSTADDR": "unexpected"})
    with pytest.raises(runner.VerificationError, match="DOCKER_HOST"):
        runner.controlled_environment({"DOCKER_HOST": "unexpected"})


@pytest.mark.parametrize("key", ["SYSTEMROOT", "SystemRoot", "systemroot"])
def test_systemroot_normalization_reaches_verifier(monkeypatch, key):
    run = systemroot_run(monkeypatch, {key: r"C:\Windows"})
    run.env.update(DATABASE_URL="synthetic", FYND_TEST_PG_HOST_PORT="12345")
    run.verify_runtime()
    assert run.env["SYSTEMROOT"] == r"C:\Windows"
    assert "SystemRoot" not in run.env
    run.call.assert_called_once()
    assert run.call.call_args.args[0][0] == str(
        Path(r"C:\Windows") / "System32/WindowsPowerShell/v1.0/powershell.exe"
    )


def systemroot_run(monkeypatch, env):
    run = runner.VerificationRun("exact", env=env)
    run.container_id, run.network_id = "a" * 64, "b" * 64
    obj = resource(run, run.container_id)
    obj["NetworkSettings"] = {
        "Networks": {"test": {"NetworkID": run.network_id, "IPAddress": "192.0.2.1"}}
    }
    monkeypatch.setattr(run, "inspect", Mock(return_value=obj))
    monkeypatch.setattr(run, "call", Mock())
    return run


@pytest.mark.parametrize(
    "value",
    [
        "",
        "  ",
        None,
        123,
        [],
        "relative",
        r"C:Windows",
        r"\Windows",
        r"\\server\Windows",
        "C:\\bad\x00path",
        r"C:\bad?path",
        r"C:\Windows\..\other",
    ],
)
def test_invalid_systemroot_blocks_launch(monkeypatch, value):
    run = systemroot_run(monkeypatch, {"SYSTEMROOT": value})
    with pytest.raises(runner.RuntimeBoundaryError) as error:
        run.verify_runtime()
    assert str(error.value) == "verifier process setup; powershell_systemroot_invalid"
    run.call.assert_not_called()


def test_missing_systemroot_blocks_launch(monkeypatch):
    run = systemroot_run(monkeypatch, {})
    with pytest.raises(runner.RuntimeBoundaryError) as error:
        run.verify_runtime()
    assert str(error.value) == "verifier process setup; powershell_systemroot_missing"
    run.call.assert_not_called()


def test_path_construction_failure_is_sanitized(monkeypatch):
    run = systemroot_run(monkeypatch, {"SYSTEMROOT": r"C:\Windows"})
    monkeypatch.setattr(runner, "Path", Mock(side_effect=ValueError("private path secret")))
    with pytest.raises(runner.RuntimeBoundaryError) as error:
        run.verify_runtime()
    assert str(error.value) == "verifier process setup; powershell_path_construction_failed"
    run.call.assert_not_called()


def test_environment_case_conflicts_fail_closed():
    with pytest.raises(runner.VerificationError, match="^Conflicting environment key variants$"):
        runner.controlled_environment({"SYSTEMROOT": "private1", "SystemRoot": "private2"})
    assert runner.controlled_environment({"PATH": "same", "Path": "same"})["PATH"] == "same"


@pytest.mark.parametrize("key", ["PGHOST", "pghost", "PgPort", "DOCKER_HOST", "Docker_Host"])
def test_case_normalization_preserves_override_rejection(key):
    with pytest.raises(RuntimeError):
        runner.controlled_environment({key: "private"})


@pytest.mark.parametrize(
    "stage", ["prepare", "create", "start", "verify_runtime", "migrate", "tests"]
)
def test_failure_at_each_stage_prevents_later_work_and_cleans_up(monkeypatch, stage):
    run = runner.VerificationRun("exact-revision", env={})
    calls = []
    stages = ["prepare", "create", "start", "verify_runtime", "migrate", "tests"]
    for name in stages:

        def action(name=name):
            calls.append(name)
            if name == stage:
                raise RuntimeError("sensitive marker")

        monkeypatch.setattr(run, name, action)
    monkeypatch.setattr(run, "cleanup", lambda: calls.append("cleanup"))
    with pytest.raises(runner.VerificationError, match=f"failed at {stage}") as error:
        run.execute()
    assert "sensitive marker" not in str(error.value)
    assert calls == stages[: stages.index(stage) + 1] + ["cleanup"]


def test_cleanup_failure_is_reported_even_when_tests_pass(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    run.creation_attempted = True
    run.container_id = "a" * 64
    run.network_id = "b" * 64
    for name in ("prepare", "create", "start", "verify_runtime", "migrate", "tests"):
        monkeypatch.setattr(run, name, lambda: None)
    monkeypatch.setattr(run, "cleanup", Mock(side_effect=RuntimeError("sensitive marker")))
    with pytest.raises(runner.VerificationError, match="Cleanup failed") as error:
        run.execute()
    assert "sensitive marker" not in str(error.value)
    assert "resource removal not confirmed" in str(error.value)
    assert f"container={run.container_id}" in str(error.value)
    assert f"network={run.network_id}" in str(error.value)


def test_runtime_assertion_parser_only_returns_allowlisted_names():
    output = """[FAIL] Actual live data mount: password=do-not-report
[FAIL] Healthcheck: connection=postgresql://secret@host/db
[FAIL] Invented assertion: disclose this
"""
    assert runner._runtime_assertion_failures(output) == (
        "Actual live data mount",
        "Healthcheck",
    )
    error = runner.RuntimeVerificationError(1, runner._runtime_assertion_failures(output))
    assert str(error) == (
        "Runtime verifier failed (exit 1); failed checks: Actual live data mount, Healthcheck"
    )
    assert "do-not-report" not in str(error)
    assert "postgresql://" not in str(error)
    assert "Invented assertion" not in str(error)


@pytest.mark.parametrize(
    "message,label",
    [
        (
            "Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.",
            "PostgreSQL startup configuration",
        ),
        (
            "Running PostgreSQL process has unexpected PGDATA or command arguments.",
            "PostgreSQL process configuration",
        ),
        (
            "Actual PostgreSQL identity, data_directory or configuration paths "
            "differ from disposable target.",
            "PostgreSQL storage identity",
        ),
    ],
)
def test_fixed_storage_failure_diagnostics(message, label):
    output = "arbitrary exception password=secret\r\n" + message + "\r\n"
    names = runner._runtime_assertion_failures(output)
    assert names == (label,)
    report = str(runner.RuntimeVerificationError(1, names))
    assert label in report
    assert message not in report
    assert "secret" not in report
    # Extra text must not turn a near-match exception into a known failure.
    assert runner._runtime_assertion_failures(message + " password=secret") == ()


@pytest.mark.parametrize(
    "output",
    [
        "",
        "[FAIL]",
        "[FAIL] :",
        "[FAIL] Healthcheck",
        "[FAIL] Unknown: secret",
        "[FAIL] Healthcheck secret: secret",
        "[PASS] Healthcheck: secret",
        "arbitrary PowerShell exception: postgresql://user:secret@host/db",
    ],
)
def test_malformed_and_unknown_diagnostics_remain_suppressed(output):
    names = runner._runtime_assertion_failures(output)
    assert names == ()
    assert str(runner.RuntimeVerificationError(1, names)) == (
        "Runtime verifier failed (exit 1); failed checks: no allowlisted assertion reported"
    )


@pytest.mark.parametrize("field", ["project", "container_id", "network_id"])
@pytest.mark.parametrize("value", [None, 123, "", "secret\n[FAIL] Healthcheck:", "a" * 63])
def test_invalid_resource_identifiers_are_unavailable(field, value):
    run = runner.VerificationRun("exact", env={})
    run.container_id = "a" * 64
    run.network_id = "b" * 64
    setattr(run, field, value)
    report = runner._resource_identifiers(run)
    label = {"project": "project", "container_id": "container", "network_id": "network"}[field]
    assert f"{label}=unavailable" in report
    assert "secret" not in report


def test_missing_resource_identifiers_are_unavailable():
    assert runner._resource_identifiers(object()) == (
        "project=unavailable; container=unavailable; network=unavailable"
    )


def test_runtime_verifier_child_failure_preserves_only_named_assertions(monkeypatch):
    class FailedProcess:
        returncode = 1
        pid = 1234

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout):
            return self.returncode

        def poll(self):
            return self.returncode

        def communicate(self, *, input, timeout):
            assert input == "G"
            assert timeout > 0
            return (
                "[FAIL] Actual live data mount: tmpfs check failed; password=hidden\n",
                "postgresql://user:credential@host/database\n",
            )

    class NoopJob:
        def __init__(self):
            pass

        def assign(self, _pid):
            pass

        def terminate_and_wait(self, _timeout):
            pass

        def close(self):
            pass

    monkeypatch.setattr(runner, "ContainedPopen", FailedProcess)
    if os.name == "nt":
        from app.discovery import windows_job

        monkeypatch.setattr(windows_job, "WindowsJob", NoopJob)

    with pytest.raises(runner.RuntimeVerificationError) as error:
        runner.run_command(
            ["powershell.exe", "-File", "scripts/verify-test-postgres-runtime.ps1"],
            env={},
            cwd=runner.ROOT,
            timeout=10,
        )
    assert error.value.assertions == ("Actual live data mount",)
    assert "password" not in str(error.value)
    assert "postgresql://" not in str(error.value)


def test_runtime_verification_failure_reports_ids_and_successful_cleanup(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    run.creation_attempted = True
    run.container_id = "a" * 64
    run.network_id = "b" * 64
    stages = ("prepare", "create", "start", "verify_runtime", "migrate", "tests")
    for name in stages:
        if name == "verify_runtime":
            monkeypatch.setattr(
                run,
                name,
                Mock(side_effect=runner.RuntimeVerificationError(1, ["Actual live data mount"])),
            )
        else:
            monkeypatch.setattr(run, name, Mock())
    cleanup = Mock()
    monkeypatch.setattr(run, "cleanup", cleanup)

    with pytest.raises(runner.VerificationError) as error:
        run.execute()

    message = str(error.value)
    assert "Verification failed at verify_runtime" in message
    assert "Actual live data mount" in message
    assert f"project={run.project}" in message
    assert f"container={run.container_id}" in message
    assert f"network={run.network_id}" in message
    assert "cleanup completed" in message
    assert "password" not in message
    assert "sensitive" not in message
    cleanup.assert_called_once_with()
    run.migrate.assert_not_called()
    run.tests.assert_not_called()


def test_successful_run_keeps_stage_results_and_reports_cleanup(monkeypatch, capsys):
    run = runner.VerificationRun("exact", env={})
    run.creation_attempted = True
    run.container_id = "a" * 64
    run.network_id = "b" * 64
    for name in ("prepare", "create", "start", "verify_runtime", "migrate", "tests"):
        monkeypatch.setattr(run, name, Mock())
    monkeypatch.setattr(run, "cleanup", Mock())

    run.execute()

    output = capsys.readouterr().out
    assert all(
        f"PASS: {stage}" in output
        for stage in ("prepare", "create", "start", "verify_runtime", "migrate", "tests")
    )
    assert f"PASS: exact disposable project removed: project={run.project}" in output
    assert f"container={run.container_id}" in output
    assert f"network={run.network_id}" in output


class FakeProcess:
    pid = 1234

    def __init__(self, *, exits_on_communicate=True):
        self.exits_on_communicate = exits_on_communicate
        self.exited = False
        self.calls = []

    @property
    def returncode(self):
        return 0 if self.exited else None

    def wait(self, timeout):
        self.calls.append("reap")
        if not self.exits_on_communicate:
            raise subprocess.TimeoutExpired("synthetic-child", timeout)
        self.exited = True
        return 0

    def poll(self):
        return self.returncode

    def communicate(self, timeout):
        if self.exits_on_communicate:
            self.exited = True
            return "", ""
        raise subprocess.TimeoutExpired("synthetic-child", timeout)


class FakeJob:
    def __init__(self, *, outcomes=None, close_error=None, calls=None):
        self.outcomes = list(outcomes or [])
        self.close_error = close_error
        self.calls = calls if calls is not None else []

    def terminate_and_wait(self, _timeout):
        self.calls.append("job-check")
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if outcome:
                raise outcome

    def close(self):
        self.calls.append("job-close")
        if self.close_error:
            raise self.close_error


def test_taskkill_success_without_job_drain_withholds_cleanup(monkeypatch):
    process = FakeProcess()
    calls = []
    job = FakeJob(
        outcomes=[OSError("synthetic job query failure")] * 2,
        close_error=OSError("synthetic job close failure"),
        calls=calls,
    )

    def taskkill(*_args, **_kwargs):
        calls.append("taskkill")
        process.exited = True
        return subprocess.CompletedProcess(args="taskkill", returncode=0)

    run = runner.VerificationRun("exact", env={})
    cleanup = Mock()
    monkeypatch.setattr(
        run,
        "prepare",
        Mock(
            side_effect=lambda: runner.terminate_child(
                process, job, windows=True, taskkill_runner=taskkill
            )
        ),
    )
    monkeypatch.setattr(run, "cleanup", cleanup)
    with pytest.raises(runner.VerificationError, match="launcher PID 1234"):
        run.execute()
    assert calls == ["job-check", "taskkill", "job-check", "job-close"]
    assert process.calls == ["reap"]
    assert process.poll() == 0
    cleanup.assert_not_called()


def test_cleanup_succeeds_only_after_job_reports_zero_active_processes():
    process = FakeProcess()
    calls = []
    job = FakeJob(outcomes=[OSError("first Job Object query failed"), None], calls=calls)

    def successful_fallback(*_args, **_kwargs):
        calls.append("taskkill")
        process.exited = True
        return subprocess.CompletedProcess(args="taskkill", returncode=0)

    runner.terminate_child(process, job, windows=True, taskkill_runner=successful_fallback)
    assert calls == ["job-check", "taskkill", "job-check", "job-close"]
    assert process.calls == ["reap"]
    assert process.poll() == 0


def test_job_zero_processes_is_required_even_when_taskkill_fails():
    process = FakeProcess()
    calls = []
    job = FakeJob(outcomes=[None], calls=calls)

    def failed_fallback(*_args, **_kwargs):
        calls.append("taskkill")
        process.exited = True
        return subprocess.CompletedProcess(args="taskkill", returncode=1)

    runner.terminate_child(process, job, windows=True, taskkill_runner=failed_fallback)
    assert calls == ["job-check", "taskkill", "job-close"]
    assert process.calls == ["reap"]


def test_no_job_object_cannot_be_replaced_by_taskkill_success():
    process = FakeProcess()

    def successful_fallback(*_args, **_kwargs):
        process.exited = True
        return subprocess.CompletedProcess(args="taskkill", returncode=0)

    with pytest.raises(runner.ProcessTerminationError, match="launcher PID 1234"):
        runner.terminate_child(process, None, windows=True, taskkill_runner=successful_fallback)
    assert process.poll() == 0


def test_posix_process_group_emptiness_is_independently_verified(monkeypatch):
    signal = Mock(side_effect=AssertionError("must not signal a numeric group"))
    monkeypatch.setattr(runner.os, "killpg", signal, raising=False)
    with pytest.raises(runner.ProcessTerminationError, match="unsupported"):
        runner.terminate_child(FakeProcess(), windows=False)
    signal.assert_not_called()


def test_posix_group_still_present_withholds_cleanup_after_launcher_exit(monkeypatch):
    signal = Mock(side_effect=AssertionError("must not signal a numeric group"))
    monkeypatch.setattr(runner.os, "killpg", signal, raising=False)
    with pytest.raises(runner.ProcessTerminationError, match="unsupported"):
        runner.terminate_child(FakeProcess(), windows=False)
    signal.assert_not_called()


def test_posix_group_probe_error_fails_closed(monkeypatch):
    signal = Mock(side_effect=AssertionError("must not signal a numeric group"))
    monkeypatch.setattr(runner.os, "killpg", signal, raising=False)
    with pytest.raises(runner.ProcessTerminationError, match="unsupported"):
        runner.terminate_child(FakeProcess(), windows=False)
    signal.assert_not_called()


def test_taskkill_failure_does_not_skip_job_verification():
    process = FakeProcess()
    calls = []
    job = FakeJob(outcomes=[None], calls=calls)

    def failed_fallback(*_args, **_kwargs):
        calls.append("taskkill")
        process.exited = True
        return subprocess.CompletedProcess(args="taskkill", returncode=1)

    runner.terminate_child(process, job, windows=True, taskkill_runner=failed_fallback)
    assert calls == ["job-check", "taskkill", "job-close"]
    assert process.calls == ["reap"]


def test_job_and_taskkill_failures_refuse_cleanup():
    process = FakeProcess(exits_on_communicate=False)
    job = FakeJob(outcomes=[OSError("job query failed")] * 2)

    def failed_fallback(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("taskkill", 5)

    with pytest.raises(runner.ProcessTerminationError, match="cleanup prohibited"):
        runner.terminate_child(process, job, windows=True, taskkill_runner=failed_fallback)
    assert process.poll() is None


def test_child_remaining_alive_after_termination_is_unverified():
    process = FakeProcess(exits_on_communicate=False)
    job = FakeJob()

    def unsuccessful_fallback(*_args, **_kwargs):
        return subprocess.CompletedProcess(args="taskkill", returncode=1)

    with pytest.raises(runner.ProcessTerminationError, match="Process-handle wait failure"):
        runner.terminate_child(process, job, windows=True, taskkill_runner=unsuccessful_fallback)


def test_unverified_process_termination_blocks_database_cleanup(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    monkeypatch.setattr(
        run,
        "prepare",
        Mock(side_effect=runner.ProcessTerminationError("unverified")),
    )
    cleanup = Mock()
    monkeypatch.setattr(run, "cleanup", cleanup)
    with pytest.raises(runner.VerificationError, match="Cleanup could not be verified"):
        run.execute()
    cleanup.assert_not_called()


def cleanup_run(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    run.creation_attempted = True
    run.container_id = "a" * 64
    run.network_id = "b" * 64
    monkeypatch.setattr(run, "discover_owned", lambda **kwargs: None)
    monkeypatch.setattr(run, "inspect", lambda identifier, **kwargs: resource(run, identifier))
    commands = []

    def docker(*args, **kwargs):
        commands.append(args)
        return ""

    monkeypatch.setattr(run, "docker", docker)
    return run, commands


def test_cleanup_only_removes_recorded_container_and_network(monkeypatch):
    run, commands = cleanup_run(monkeypatch)
    run.cleanup()
    mutations = [args for args in commands if "rm" in args]
    assert mutations == [("rm", "-f", "a" * 64), ("network", "rm", "b" * 64)]
    assert not any(
        "prune" in args or "down" in args or "volume" in args and "rm" in args for args in commands
    )


@pytest.mark.parametrize("field", ["Id", "project", "nonce"])
def test_changed_resource_identity_prevents_deletion(monkeypatch, field):
    run, commands = cleanup_run(monkeypatch)
    obj = resource(run, run.container_id)
    if field == "Id":
        obj["Id"] = "c" * 64
    else:
        key = "com.docker.compose.project" if field == "project" else runner.RUN_LABEL
        obj["Config"]["Labels"][key] = "unrelated"
    monkeypatch.setattr(run, "inspect", lambda *args, **kwargs: obj)
    with pytest.raises(runner.VerificationError, match="ownership changed"):
        run.cleanup()
    assert commands == []


def test_network_with_unrelated_attachment_is_not_removed(monkeypatch):
    run, commands = cleanup_run(monkeypatch)

    def inspect(identifier, **kwargs):
        obj = resource(run, identifier)
        if kwargs.get("network"):
            obj["Containers"] = {"unrelated": {}}
        return obj

    monkeypatch.setattr(run, "inspect", inspect)
    with pytest.raises(runner.VerificationError, match="attached containers"):
        run.cleanup()
    assert ("network", "rm", run.network_id) not in commands


def test_ambiguous_creation_never_claims_cleanup_success(monkeypatch):
    run, _ = cleanup_run(monkeypatch)
    run.creation_uncertain = True
    run.container_id = None
    run.network_id = None
    monkeypatch.setattr(runner, "AMBIGUOUS_CREATE_DISCOVERY_SECONDS", 0.005)
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)
    with pytest.raises(runner.VerificationError, match="remained ambiguous"):
        run.cleanup()


def test_create_failure_still_records_partial_resources(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    monkeypatch.setattr(run, "docker", Mock(side_effect=runner.VerificationError("create failed")))
    discover = Mock()
    monkeypatch.setattr(run, "discover_owned", discover)
    with pytest.raises(runner.VerificationError):
        run.create()
    assert run.creation_attempted and run.creation_uncertain
    discover.assert_called_once_with(cleanup=True)


def test_ambiguous_creation_polls_and_removes_late_owned_resources(monkeypatch):
    run, commands = cleanup_run(monkeypatch)
    run.creation_uncertain = True
    run.creation_observed_after_ambiguity = False
    run.container_id = None
    run.network_id = None
    discoveries = []

    def discover(**_kwargs):
        discoveries.append(True)
        run.container_id = "a" * 64
        run.network_id = "b" * 64

    monkeypatch.setattr(run, "discover_owned", discover)
    monkeypatch.setattr(runner, "AMBIGUOUS_CREATE_DISCOVERY_SECONDS", 0.005)
    monkeypatch.setattr(runner.time, "sleep", lambda _seconds: None)

    run.cleanup()

    assert discoveries
    assert run.creation_observed_after_ambiguity is True
    assert ("rm", "-f", "a" * 64) in commands
    assert ("network", "rm", "b" * 64) in commands


def test_ambiguous_creation_deadline_does_not_claim_cleanup(monkeypatch):
    run, commands = cleanup_run(monkeypatch)
    run.creation_uncertain = True
    run.creation_observed_after_ambiguity = False
    run.container_id = None
    run.network_id = None
    monkeypatch.setattr(run, "discover_owned", Mock())
    run.end = time.monotonic()

    with pytest.raises(runner.VerificationError, match="remained ambiguous"):
        run.cleanup()
    assert not any("rm" in args for args in commands)


def test_ambiguous_creation_replacement_or_unowned_resource_stops_cleanup(monkeypatch):
    run, commands = cleanup_run(monkeypatch)
    run.creation_uncertain = True
    monkeypatch.setattr(
        run,
        "discover_owned",
        Mock(side_effect=runner.VerificationError("ownership changed")),
    )
    with pytest.raises(runner.VerificationError, match="ownership changed"):
        run.cleanup()
    assert not any("rm" in args for args in commands)


def test_project_volume_is_rejected_before_migration(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    calls = []

    def docker(*args, **kwargs):
        calls.append(args)
        return "unexpected-volume" if args[0] == "volume" else ""

    monkeypatch.setattr(run, "docker", docker)
    with pytest.raises(runner.VerificationError, match="volume"):
        run.assert_no_project_volumes()
    assert calls == [
        (
            "volume",
            "ls",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={run.project}",
        )
    ]


def test_prepare_refuses_preexisting_project_volume(monkeypatch):
    run = runner.VerificationRun("e4f72a9c610b", env={})
    calls = []

    def docker(*args, **_kwargs):
        calls.append(args)
        if args[:2] == ("context", "show"):
            return "local-test-context"
        if args[:2] == ("context", "inspect"):
            return json.dumps(
                [{"Endpoints": {"docker": {"Host": "npipe:////./pipe/docker_engine"}}}]
            )
        if args[0] == "volume":
            return "preexisting-project-volume"
        return ""

    monkeypatch.setattr(run, "docker", docker)
    with pytest.raises(runner.PrepareDiagnosticFailure, match="unexpected_preexisting_resources"):
        run.prepare()
    assert any(args[0] == "volume" for args in calls)
    assert not any(args[0] == "compose" for args in calls)
    assert "FYND_TEST_PG_HOST_PORT" not in run.env


PREPARE_STAGES = (
    "alembic_revision_metadata_validation",
    "docker_context_show",
    "docker_context_inspect_validation",
    "run_project_labeled_container_discovery",
    "run_project_labeled_network_discovery",
    "owned_container_inspection_identity_validation",
    "owned_network_inspection_identity_validation",
    "project_labeled_container_inventory_check",
    "project_labeled_network_inventory_check",
    "project_labeled_volume_inventory_check",
    "loopback_port_reservation",
    "temporary_connection_configuration",
)


PREPARE_METHODS = (
    "_validate_revision_metadata",
    "_show_docker_context",
    "_inspect_docker_context",
    "_reserve_loopback_port",
    "_prepare_connection_configuration",
)

PREPARE_METHOD_STAGE_MAP = {
    "alembic_revision_metadata_validation": "_validate_revision_metadata",
    "docker_context_show": "_show_docker_context",
    "docker_context_inspect_validation": "_inspect_docker_context",
    "loopback_port_reservation": "_reserve_loopback_port",
    "temporary_connection_configuration": "_prepare_connection_configuration",
}


def stub_prepare_boundaries(monkeypatch, run):
    results = {
        "_validate_revision_metadata": None,
        "_show_docker_context": "local-context",
        "_inspect_docker_context": None,
        "_reserve_loopback_port": 32123,
        "_prepare_connection_configuration": None,
    }
    for name in PREPARE_METHODS:
        result = results[name]
        monkeypatch.setattr(run, name, Mock(return_value=result))


def inventory_stage_for_args(args):
    if args[:2] == ("ps", "-aq"):
        return (
            "run_project_labeled_container_discovery"
            if "--no-trunc" in args
            else "project_labeled_container_inventory_check"
        )
    if args[:2] == ("network", "ls"):
        return (
            "run_project_labeled_network_discovery"
            if "--no-trunc" in args
            else "project_labeled_network_inventory_check"
        )
    if args[:2] == ("volume", "ls"):
        return "project_labeled_volume_inventory_check"
    if args and args[0] == "inspect":
        return "owned_container_inspection_identity_validation"
    if args[:2] == ("network", "inspect"):
        return "owned_network_inspection_identity_validation"
    return None


def setup_inventory_prepare(monkeypatch, run, docker):
    stub_prepare_boundaries(monkeypatch, run)
    monkeypatch.setattr(run, "docker", docker)


def prepare_diagnostic(capsys):
    output = capsys.readouterr().out
    lines = [line for line in output.splitlines() if line.startswith("FYND_PREPARE_DIAGNOSTIC:")]
    assert lines
    return json.loads(lines[-1].split(":", 1)[1]), output


@pytest.mark.parametrize("failed_stage", tuple(PREPARE_METHOD_STAGE_MAP))
def test_prepare_failure_reports_fixed_substage_and_keeps_cleanup_noop(
    monkeypatch, capsys, failed_stage
):
    run = runner.VerificationRun("exact", env={})
    stub_prepare_boundaries(monkeypatch, run)
    monkeypatch.setattr(run, "_scan_existing_resources", Mock())
    secret_text = "private exception text with password=not-for-output"
    method = PREPARE_METHOD_STAGE_MAP[failed_stage]
    monkeypatch.setattr(run, method, Mock(side_effect=RuntimeError(secret_text)))
    cleanup = Mock()
    monkeypatch.setattr(run, "cleanup", cleanup)

    with pytest.raises(runner.VerificationError) as error:
        run.execute()

    message = str(error.value)
    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["current_stage"] == failed_stage
    assert diagnostic["status"] == "failed"
    expected_category = "prepare_operation_failed"
    assert diagnostic["failure_category"] == expected_category
    assert diagnostic["creation_attempted"] is False
    assert diagnostic["stages"][-1] == {
        "stage": failed_stage,
        "status": "failed",
        "failure_category": expected_category,
        "subprocess_started": None,
        "return_code_present": None,
        "return_code": None,
    }
    assert secret_text not in output + message
    assert "password=not-for-output" not in output + message
    assert "cleanup not required; resource creation was not attempted" in message
    assert "cleanup completed" not in message
    cleanup.assert_called_once_with()
    assert run.creation_attempted is False


def test_successful_prepare_reports_completed_stages(monkeypatch, capsys):
    run = runner.VerificationRun("exact", env={})
    calls = []

    def docker(*args):
        calls.append(args)
        return ""

    setup_inventory_prepare(monkeypatch, run, docker)

    run.prepare()

    diagnostic, _output = prepare_diagnostic(capsys)
    assert diagnostic["current_stage"] == "complete"
    assert diagnostic["status"] == "success"
    assert diagnostic["failure_category"] is None
    assert diagnostic["creation_attempted"] is False
    assert [entry["stage"] for entry in diagnostic["stages"]] == list(PREPARE_STAGES)
    assert all(entry["status"] == "success" for entry in diagnostic["stages"])
    assert all(entry["failure_category"] is None for entry in diagnostic["stages"])
    assert all(entry["return_code"] is None for entry in diagnostic["stages"])
    assert all(getattr(run, name).call_count == 1 for name in PREPARE_METHODS)
    assert calls[:2] == [
        (
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            f"label={runner.RUN_LABEL}={run.nonce}",
            "--filter",
            f"label=com.docker.compose.project={run.project}",
        ),
        (
            "network",
            "ls",
            "-q",
            "--no-trunc",
            "--filter",
            f"label={runner.RUN_LABEL}={run.nonce}",
            "--filter",
            f"label=com.docker.compose.project={run.project}",
        ),
    ]


@pytest.mark.parametrize(
    "failed_stage",
    [
        "run_project_labeled_container_discovery",
        "run_project_labeled_network_discovery",
        "project_labeled_container_inventory_check",
        "project_labeled_network_inventory_check",
        "project_labeled_volume_inventory_check",
    ],
)
def test_each_inventory_listing_failure_is_sanitized(monkeypatch, capsys, failed_stage):
    run = runner.VerificationRun("exact", env={})
    secret_text = "docker output containing protected-password"

    def docker(*args):
        if inventory_stage_for_args(args) == failed_stage:
            raise RuntimeError(secret_text)
        return ""

    setup_inventory_prepare(monkeypatch, run, docker)
    with pytest.raises(runner.VerificationError):
        run.prepare()

    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["current_stage"] == failed_stage
    assert diagnostic["failure_category"] == "docker_command_execution_error"
    assert diagnostic["creation_attempted"] is False
    assert diagnostic["subprocess_started"] is None
    assert diagnostic["return_code_present"] is None
    assert secret_text not in output


@pytest.mark.parametrize("network", [False, True], ids=["container", "network"])
def test_owned_inspection_failures_distinguish_command_json_and_ownership(
    monkeypatch, capsys, network
):
    inspect_stage = (
        "owned_network_inspection_identity_validation"
        if network
        else "owned_container_inspection_identity_validation"
    )
    discovery_stage = (
        "run_project_labeled_network_discovery"
        if network
        else "run_project_labeled_container_discovery"
    )
    identifier = ("b" if network else "a") * 64

    for failure_kind, expected_category in (
        ("command", "docker_command_execution_error"),
        ("json", "invalid_inspection_json"),
        ("ownership", "ownership_identity_validation_failed"),
    ):
        run = runner.VerificationRun("exact", env={})

        def docker(
            *args,
            _failure_kind=failure_kind,
            _inspect_stage=inspect_stage,
            _discovery_stage=discovery_stage,
            _identifier=identifier,
            _run=run,
        ):
            stage = inventory_stage_for_args(args)
            if stage == _discovery_stage:
                return _identifier
            if stage == _inspect_stage:
                if _failure_kind == "command":
                    raise RuntimeError("raw inspect output must remain hidden")
                if _failure_kind == "json":
                    return "not valid json"
                wrong_id = "c" * 64
                return json.dumps([resource(_run, wrong_id, network=network)])
            return ""

        setup_inventory_prepare(monkeypatch, run, docker)
        with pytest.raises(runner.VerificationError):
            run.prepare()
        diagnostic, output = prepare_diagnostic(capsys)
        assert diagnostic["current_stage"] == inspect_stage
        assert diagnostic["failure_category"] == expected_category
        assert diagnostic["creation_attempted"] is False
        assert "raw inspect output" not in output


@pytest.mark.parametrize(
    "failed_stage",
    [
        "project_labeled_container_inventory_check",
        "project_labeled_network_inventory_check",
        "project_labeled_volume_inventory_check",
    ],
)
def test_unexpected_project_resources_are_rejected_and_reported(monkeypatch, capsys, failed_stage):
    run = runner.VerificationRun("exact", env={})

    def docker(*args):
        return "resource-id" if inventory_stage_for_args(args) == failed_stage else ""

    setup_inventory_prepare(monkeypatch, run, docker)
    with pytest.raises(runner.PrepareDiagnosticFailure, match="unexpected_preexisting_resources"):
        run.prepare()
    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["current_stage"] == failed_stage
    assert diagnostic["failure_category"] == "unexpected_preexisting_resources"
    assert "resource-id" not in output


@pytest.mark.parametrize("network", [False, True], ids=["container", "network"])
def test_owned_resources_are_inspected_and_validated(monkeypatch, capsys, network):
    run = runner.VerificationRun("exact", env={})
    identifier = ("b" if network else "a") * 64
    discovery_stage = (
        "run_project_labeled_network_discovery"
        if network
        else "run_project_labeled_container_discovery"
    )

    def docker(*args):
        stage = inventory_stage_for_args(args)
        if stage == discovery_stage:
            return identifier
        if stage in {
            "owned_container_inspection_identity_validation",
            "owned_network_inspection_identity_validation",
        }:
            return json.dumps([resource(run, identifier, network=network)])
        return ""

    setup_inventory_prepare(monkeypatch, run, docker)
    run.prepare()
    diagnostic, _output = prepare_diagnostic(capsys)
    assert diagnostic["status"] == "success"
    assert diagnostic["creation_attempted"] is False
    assert getattr(run, "network_id" if network else "container_id") == identifier
    assert all(stage["status"] == "success" for stage in diagnostic["stages"])


@pytest.mark.parametrize(
    ("failure_factory", "category", "started", "return_code_present", "return_code"),
    [
        (
            lambda: FileNotFoundError("sensitive executable path"),
            "docker_executable_unavailable",
            False,
            False,
            None,
        ),
        (
            lambda: runner.CommandTimeoutError(1.0),
            "docker_command_timeout",
            True,
            False,
            None,
        ),
        (
            lambda: runner.CommandNonzeroExitError(37),
            "docker_command_nonzero_exit",
            True,
            True,
            37,
        ),
        (
            lambda: RuntimeError("raw output with secret=never-print"),
            "docker_command_execution_error",
            None,
            None,
            None,
        ),
    ],
    ids=["executable-not-found", "timeout", "nonzero-exit", "unexpected-error"],
)
def test_subprocess_failures_have_fixed_classification(
    monkeypatch, capsys, failure_factory, category, started, return_code_present, return_code
):
    secret_text = str(failure_factory())

    def command(*_args, **_kwargs):
        raise failure_factory()

    run = runner.VerificationRun("exact", env={}, command=command)
    stub_prepare_boundaries(monkeypatch, run)
    with pytest.raises(runner.PrepareDiagnosticFailure):
        run.prepare()
    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["current_stage"] == "run_project_labeled_container_discovery"
    assert diagnostic["failure_category"] == category
    assert diagnostic["subprocess_started"] is started
    assert diagnostic["return_code_present"] is return_code_present
    assert diagnostic["return_code"] == return_code
    assert diagnostic["stages"][-1]["subprocess_started"] is started
    assert diagnostic["stages"][-1]["return_code_present"] is return_code_present
    assert diagnostic["stages"][-1]["return_code"] == return_code
    assert secret_text not in output


@pytest.mark.parametrize("return_code", [1, 125, 127])
def test_nonzero_docker_exit_code_is_reported_as_numeric_only(monkeypatch, capsys, return_code):
    secret_output = "sensitive stderr with password=not-for-output"

    def command(*_args, **_kwargs):
        try:
            raise RuntimeError(secret_output)
        except RuntimeError as cause:
            raise runner.CommandNonzeroExitError(return_code) from cause

    run = runner.VerificationRun("exact", env={}, command=command)
    stub_prepare_boundaries(monkeypatch, run)

    with pytest.raises(runner.PrepareDiagnosticFailure):
        run.prepare()

    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["failure_category"] == "docker_command_nonzero_exit"
    assert diagnostic["subprocess_started"] is True
    assert diagnostic["return_code_present"] is True
    assert diagnostic["return_code"] == return_code
    assert diagnostic["stages"][-1]["return_code"] == return_code
    assert secret_output not in output
    assert "password=not-for-output" not in output
    assert str(return_code) in output


def test_called_process_error_reports_only_numeric_exit_code(monkeypatch, capsys):
    run = runner.VerificationRun("exact", env={})

    def docker(*_args):
        raise subprocess.CalledProcessError(
            23,
            ["docker", "secret-argument"],
            stderr="private stderr text",
        )

    monkeypatch.setattr(run, "docker", docker)
    with pytest.raises(runner.PrepareDiagnosticFailure):
        run._prepare_step(
            "run_project_labeled_container_discovery",
            lambda: run._prepare_command(()),
        )

    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["failure_category"] == "docker_command_nonzero_exit"
    assert diagnostic["return_code"] == 23
    assert diagnostic["stages"][-1]["return_code"] == 23
    assert "secret-argument" not in output
    assert "private stderr text" not in output


def test_contained_gate_identifies_missing_target_executable(monkeypatch):
    if os.name != "nt":
        pytest.skip("Windows Job Object runner")
    from app.discovery import windows_job

    job = Mock()
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    process = Mock(returncode=127)
    process.communicate.return_value = (b"", b"")

    def popen(args, **_kwargs):
        gate = args[5]
        compile(gate, "<contained-command-gate>", "exec")
        match = re.search(r"sys\.stderr\.write\('([^']+)'\)", gate)
        assert match is not None
        process.communicate.return_value = (b"", match.group(1).encode("ascii"))
        return process

    monkeypatch.setattr(runner, "ContainedPopen", popen)
    monkeypatch.setattr(runner, "_wait_launcher", Mock())
    monkeypatch.setattr(runner, "_close_process_pipes", Mock())
    monkeypatch.setattr(runner, "_verified_process_exit", Mock())

    with pytest.raises(runner.CommandExecutableUnavailableError) as error:
        runner._run_contained_command(["docker", "ps"], env={}, cwd=runner.ROOT, timeout=10)

    assert "details suppressed" in str(error.value)
    job.terminate_and_wait.assert_called_once()
    job.close.assert_called_once()


@pytest.mark.parametrize("valid_result", [False, True], ids=["empty", "valid"])
def test_successful_subprocess_results_are_recorded_without_output(
    monkeypatch, capsys, valid_result
):
    identifier = "a" * 64
    calls = []
    run = None

    def command(args, **_kwargs):
        calls.append(tuple(args))
        if valid_result and "ps" in args and "-aq" in args and "--no-trunc" in args:
            return identifier
        if valid_result and tuple(args[-2:]) == ("inspect", identifier):
            return json.dumps([resource(run, identifier)])
        return ""

    run = runner.VerificationRun("exact", env={}, command=command)
    stub_prepare_boundaries(monkeypatch, run)
    run.prepare()
    diagnostic, output = prepare_diagnostic(capsys)
    assert diagnostic["status"] == "success"
    discovery = next(
        item
        for item in diagnostic["stages"]
        if item["stage"] == "run_project_labeled_container_discovery"
    )
    assert discovery["subprocess_started"] is True
    assert discovery["return_code_present"] is True
    assert discovery["return_code"] is None
    if valid_result:
        inspect_stage = next(
            item
            for item in diagnostic["stages"]
            if item["stage"] == "owned_container_inspection_identity_validation"
        )
        assert inspect_stage["subprocess_started"] is True
        assert inspect_stage["return_code_present"] is True
        assert inspect_stage["return_code"] is None
        assert run.container_id == identifier
    else:
        inspect_stage = next(
            item
            for item in diagnostic["stages"]
            if item["stage"] == "owned_container_inspection_identity_validation"
        )
        assert inspect_stage["subprocess_started"] is None
        assert inspect_stage["return_code_present"] is None
        assert inspect_stage["return_code"] is None
    assert len(calls) == (6 if valid_result else 5)
    assert output.startswith("FYND_PREPARE_DIAGNOSTIC:")


def test_create_rechecks_project_volumes_before_migration(monkeypatch):
    run = runner.VerificationRun("exact", env={})
    calls = []

    def docker(*args, **_kwargs):
        calls.append(args)
        if args[0] == "volume":
            return "unexpected-volume"
        return ""

    def discover(**_kwargs):
        run.container_id = "a" * 64
        run.network_id = "b" * 64

    monkeypatch.setattr(run, "docker", docker)
    monkeypatch.setattr(run, "discover_owned", discover)
    with pytest.raises(runner.VerificationError, match="volume"):
        run.create()
    assert run.creation_attempted
    assert any(args[0] == "compose" for args in calls)
    assert any(args[0] == "volume" for args in calls)


def test_overall_deadline_prevents_process_launch():
    command = Mock(side_effect=AssertionError("must not launch"))
    run = runner.VerificationRun("exact", env={}, command=command)
    run.work_end = time.monotonic() - 1
    # Test the public process primitive as well as propagation of remaining budget.
    with pytest.raises(runner.VerificationError, match="deadline"):
        runner.run_command(["never"], env={}, cwd=runner.ROOT, timeout=-1)


def test_real_child_timeout_terminates_process_tree(tmp_path):
    # Only Python sleepers are launched, never Docker or a database.
    pidfile = tmp_path / "pids.json"
    child_code = (
        "import subprocess,sys,time,os,json; "
        "from pathlib import Path; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
        "Path(sys.argv[1]).write_text(json.dumps([os.getpid(),p.pid])); time.sleep(60)"
    )
    started = time.monotonic()
    with pytest.raises(runner.VerificationError, match="deadline exceeded"):
        runner.run_command(
            [sys.executable, "-B", "-c", child_code, str(pidfile)],
            env=runner.controlled_environment(os.environ),
            cwd=tmp_path,
            timeout=2,
        )
    assert time.monotonic() - started < runner.TERMINATION_GRACE_SECONDS + 3
    assert pidfile.exists(), "test never reached child/grandchild startup"
    if os.name == "nt":
        import ctypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        for pid in json.loads(pidfile.read_text()):
            handle = kernel.OpenProcess(0x100000, False, pid)
            if handle:
                try:
                    assert kernel.WaitForSingleObject(handle, 1000) == 0
                finally:
                    kernel.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object containment requires Windows")
def test_successful_command_reaps_detached_job_descendant(tmp_path):
    pidfile = tmp_path / "detached-child.pid"
    child_code = (
        "import subprocess,sys; from pathlib import Path; "
        "p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'], "
        "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
        "Path(sys.argv[1]).write_text(str(p.pid))"
    )
    assert (
        runner.run_command(
            [sys.executable, "-B", "-c", child_code, str(pidfile)],
            env=runner.controlled_environment(os.environ),
            cwd=tmp_path,
            timeout=10,
        )
        == ""
    )
    assert pidfile.exists()
    process_id = int(pidfile.read_text())
    import ctypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x100000, False, process_id)
    if handle:
        try:
            assert kernel.WaitForSingleObject(handle, 1000) == 0
        finally:
            kernel.CloseHandle(handle)


def test_offline_powershell_storage_cases():
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner.ROOT / "scripts/test_verify_test_postgres_mountinfo.ps1"),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "All offline mountinfo tests passed" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="PowerShell process-tree test requires Windows")
def test_bounded_powershell_timeout_terminates_descendant_tree():
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner.ROOT / "scripts/test_bounded_process.ps1"),
            "-TestDescendantTimeout",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "timeout and descendant termination passed" in result.stdout


@pytest.mark.skipif(os.name != "nt", reason="PowerShell process test requires Windows")
def test_powershell_helper_does_not_claim_descendant_exit_after_root_exits():
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run(
        [
            str(powershell),
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(runner.ROOT / "scripts/test_bounded_process.ps1"),
            "-TestDescendantOutlivesRoot",
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert "fails closed while a descendant" in result.stdout


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("uncertain", [False, True])
def test_communication_interruption_controls_cleanup(monkeypatch, capsys, interruption, uncertain):
    if os.name != "nt":
        pytest.skip("Windows launcher containment")
    from app.discovery import windows_job

    original = interruption("private-interruption")
    process = Mock(pid=1234, returncode=0)
    process.communicate.side_effect = [original, ("", "")]
    process.wait.return_value = 0
    process.poll.return_value = 0
    job = Mock()
    if uncertain:
        job.terminate_and_wait.side_effect = KeyboardInterrupt("private-secondary")
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    # The default taskkill callable is bound at import; replace only that boundary.
    real_terminate = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: real_terminate(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    run = runner.VerificationRun("exact", env={})
    for stage in ("prepare", "create", "start", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, stage, Mock())
    monkeypatch.setattr(
        run,
        "verify_runtime",
        lambda: runner.run_command(["verifier"], env={}, cwd=runner.ROOT, timeout=10),
    )
    expected = runner.VerificationError if uncertain else interruption
    with pytest.raises(expected) as error:
        run.execute()
    if uncertain:
        run.cleanup.assert_not_called()
        assert run.process_cleanup_unverified
        assert "private-" not in str(error.value)
    else:
        assert error.value is original
        run.cleanup.assert_called_once()
    run.migrate.assert_not_called()
    run.tests.assert_not_called()
    assert "cleanup completed" not in capsys.readouterr().out
    job.terminate_and_wait.assert_called()
    assert process.communicate.call_count == (1 if uncertain else 2)


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("boundary", ["job", "taskkill", "reap", "close"])
def test_interrupted_termination_fails_closed(interruption, boundary, monkeypatch):
    process = FakeProcess()
    job = FakeJob()
    killer = Mock(return_value=Mock(returncode=0))
    if boundary == "job":
        job.outcomes = [interruption("private"), None]
    elif boundary == "taskkill":
        killer.side_effect = interruption("private")
    elif boundary == "reap":
        process.wait = Mock(side_effect=interruption("private"))
    elif boundary == "close":
        job.close_error = interruption("private")
    with pytest.raises(runner.ProcessTerminationError) as error:
        runner.terminate_child(process, job, windows=True, taskkill_runner=killer)
    assert "private" not in str(error.value)
    assert "cleanup prohibited" in str(error.value)
    if boundary == "job":
        assert job.calls.count("job-check") == 2


@pytest.mark.parametrize("exception", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize(
    "boundary",
    [
        "after_communication",
        "before_reap",
        "before_proof",
        "before_permission",
        "registration",
        "handler",
    ],
)
def test_statement_boundary_interruption_withholds_cleanup(monkeypatch, exception, boundary):
    import inspect

    from app.discovery import windows_job

    process = Mock(pid=1234, returncode=0)
    process.wait.return_value = 0
    process.poll.return_value = 0
    process.communicate.return_value = ("", "")
    if boundary in {"before_reap", "before_proof"}:
        process.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
    job = Mock()
    if boundary == "handler":
        process.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
        job.terminate_and_wait.side_effect = RuntimeError("private")
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    actual = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: actual(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    functions = {
        "registration": (runner._run_contained_command, "        if job:"),
        "handler": (
            runner.VerificationRun._execute,
            "            self.process_cleanup_unverified = True",
        ),
        "after_communication": (runner._run_contained_command, "    if job:"),
        "before_reap": (actual, "    reaped = False"),
        "before_proof": (actual, "    tree_termination_confirmed = job_drained"),
        "before_permission": (runner._verified_process_exit, "        state.uncertain = False"),
    }
    function, needle = functions[boundary]
    source, start = inspect.getsourcelines(function)
    target = start + next(i for i, line in enumerate(source) if line.rstrip() == needle)
    hit = []

    def trace(frame, event, arg):
        if frame.f_code is function.__code__ and event == "line" and frame.f_lineno == target:
            hit.append(True)
            raise exception("private-interrupt")
        return trace

    run = runner.VerificationRun("exact", env={})
    for name in ("prepare", "create", "start", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, name, Mock())
    monkeypatch.setattr(run, "verify_runtime", lambda: run.call(["verifier"]))
    old_trace = sys.gettrace()
    try:
        sys.settrace(trace)
        expected = exception if boundary == "registration" else runner.VerificationError
        with pytest.raises(expected):
            run.execute()
    finally:
        sys.settrace(old_trace)
    assert hit
    if boundary == "registration":
        run.cleanup.assert_called_once()
    else:
        run.cleanup.assert_not_called()
    run.migrate.assert_not_called()
    run.tests.assert_not_called()


def test_unsupported_platform_never_launches(monkeypatch):
    monkeypatch.setattr(runner.os, "name", "posix")
    launch = Mock(side_effect=AssertionError("must not launch"))
    monkeypatch.setattr(runner, "ContainedPopen", launch)
    with pytest.raises(runner.VerificationError, match="requires Windows"):
        runner.run_command(["unused"], env={}, cwd=".", timeout=1)
    launch.assert_not_called()


@pytest.mark.parametrize("boundary", ["creation", "assignment", "verification", "reaping"])
def test_setup_and_exit_failures_withhold_database_cleanup(monkeypatch, boundary):
    from app.discovery import windows_job

    process = Mock(pid=1234, returncode=0)
    process.communicate.return_value = ("", "")
    process.wait.return_value = 0
    process.poll.return_value = 0
    job = Mock()
    constructor = Mock(return_value=job)
    if boundary == "creation":
        constructor.side_effect = KeyboardInterrupt()
    elif boundary == "assignment":
        job.assign.side_effect = SystemExit()
        process.communicate.side_effect = KeyboardInterrupt()
    elif boundary == "verification":
        job.terminate_and_wait.side_effect = RuntimeError("private")
    else:
        process.poll.return_value = None
    monkeypatch.setattr(windows_job, "WindowsJob", constructor)
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    actual = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: actual(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    run = runner.VerificationRun("exact", env={})
    for name in ("prepare", "create", "start", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, name, Mock())
    monkeypatch.setattr(run, "verify_runtime", lambda: run.call(["verifier"]))
    with pytest.raises(runner.VerificationError, match="Cleanup could not be verified"):
        run.execute()
    run.cleanup.assert_not_called()
    run.migrate.assert_not_called()
    run.tests.assert_not_called()


def test_interruption_after_permission_transition_preserves_safe_cleanup(monkeypatch):
    from app.discovery import windows_job

    process = Mock(pid=1234, returncode=0)
    process.communicate.return_value = ("", "")
    process.wait.return_value = 0
    process.poll.return_value = 0
    job = Mock()
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    actual = runner._verified_process_exit
    original = KeyboardInterrupt()

    def grant_then_interrupt():
        actual()
        raise original

    monkeypatch.setattr(runner, "_verified_process_exit", grant_then_interrupt)
    run = runner.VerificationRun("exact", env={})
    for name in ("prepare", "create", "start", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, name, Mock())
    monkeypatch.setattr(run, "verify_runtime", lambda: run.call(["verifier"]))
    with pytest.raises(KeyboardInterrupt) as error:
        run.execute()
    assert error.value is original
    job.terminate_and_wait.assert_called_once()
    process.poll.assert_called_once()
    run.cleanup.assert_called_once()
    run.migrate.assert_not_called()


class CreationInterrupt(BaseException):
    pass


def creation_scenario(monkeypatch, failure=None, *, late=False, invalid=False, absent=False):
    run = runner.VerificationRun("exact", env={})
    clock = [1000.0]
    run.end = 1200.0
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        runner.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    monkeypatch.setattr(runner, "AMBIGUOUS_CREATE_DISCOVERY_SECONDS", 1)
    commands = []
    recorded = []
    remaining = {"container": False, "network": False}
    accepted = [False]

    def docker(*args, **kwargs):
        commands.append(args)
        if args[0] == "compose":
            assert run.creation_uncertain and run.creation_attempted
            accepted[0] = True
            if failure:
                raise failure
            return ""
        if accepted[0] and not absent and (not late or clock[0] > 1000.0):
            if not recorded:
                remaining.update(container=True, network=True)
                recorded.append(True)
        if args[:2] == ("ps", "-aq"):
            return "a" * 64 if remaining["container"] else ""
        if args[:3] == ("network", "ls", "-q"):
            return "b" * 64 if remaining["network"] else ""
        if args[0] == "inspect" or args[:2] == ("network", "inspect"):
            identifier = args[-1]
            obj = resource(run, identifier)
            if invalid:
                obj["Config"]["Labels"][runner.RUN_LABEL] = "unowned"
            return json.dumps([obj])
        if args[:2] == ("rm", "-f"):
            remaining["container"] = False
            return ""
        if args[:2] == ("network", "rm"):
            remaining["network"] = False
            return ""
        if args[:2] == ("volume", "ls"):
            return ""
        raise AssertionError("unexpected Docker operation")

    monkeypatch.setattr(run, "docker", docker)
    return run, commands, remaining


@pytest.mark.parametrize(
    "failure", [KeyboardInterrupt(), SystemExit(), CreationInterrupt(), RuntimeError("private")]
)
def test_interrupted_create_reconciles_late_resources(monkeypatch, failure):
    run, commands, remaining = creation_scenario(monkeypatch, failure, late=True)
    with pytest.raises(type(failure)):
        run.create()
    assert run.creation_uncertain
    assert run.container_id is None
    run.cleanup()
    assert (
        commands.count(
            (
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"label={runner.RUN_LABEL}={run.nonce}",
                "--filter",
                f"label=com.docker.compose.project={run.project}",
            )
        )
        > 1
    )
    assert ("rm", "-f", "a" * 64) in commands
    assert ("network", "rm", "b" * 64) in commands
    assert not any(remaining.values())
    assert not run.creation_uncertain


def test_successful_create_records_validated_resources_before_resolution(monkeypatch):
    run, commands, remaining = creation_scenario(monkeypatch)
    original = run.inspect
    observations = []

    def inspect(*args, **kwargs):
        observations.append(run.creation_uncertain)
        return original(*args, **kwargs)

    monkeypatch.setattr(run, "inspect", inspect)
    run.create()
    assert observations and all(observations)
    assert (run.container_id, run.network_id) == ("a" * 64, "b" * 64)
    assert not run.creation_uncertain
    run.cleanup()
    assert not any(remaining.values())
    assert ("rm", "-f", "a" * 64) in commands


@pytest.mark.parametrize("invalid", [False, True])
def test_unresolved_create_reports_manual_cleanup_without_deletion(monkeypatch, invalid):
    run, commands, _ = creation_scenario(
        monkeypatch, KeyboardInterrupt(), late=True, invalid=invalid, absent=not invalid
    )
    monkeypatch.setattr(run, "prepare", Mock())
    monkeypatch.setattr(run, "migrate", Mock())
    monkeypatch.setattr(run, "tests", Mock())
    with pytest.raises(runner.VerificationError, match="Manual cleanup may be required"):
        run.execute()
    assert run.creation_uncertain
    assert not any("rm" in args for args in commands)
    run.migrate.assert_not_called()
    run.tests.assert_not_called()


def test_interruption_during_identity_recording_retains_uncertainty(monkeypatch):
    run, commands, _ = creation_scenario(monkeypatch)
    original = run.inspect

    def inspect(identifier, **kwargs):
        if kwargs.get("network"):
            raise KeyboardInterrupt()
        return original(identifier, **kwargs)

    monkeypatch.setattr(run, "inspect", inspect)
    with pytest.raises(KeyboardInterrupt):
        run.create()
    assert run.container_id == "a" * 64 and run.network_id is None
    assert run.creation_uncertain
    monkeypatch.setattr(run, "inspect", original)
    run.cleanup()
    assert ("rm", "-f", "a" * 64) in commands


def test_process_uncertainty_prevents_creation_reconciliation(monkeypatch):
    run, commands, _ = creation_scenario(monkeypatch, KeyboardInterrupt(), late=True)
    with pytest.raises(KeyboardInterrupt):
        run.create()
    run.process_lifecycle.uncertain = True
    before = list(commands)
    with pytest.raises(runner.VerificationError, match="Unverified child process"):
        run.cleanup()
    assert commands == before


def test_successful_child_then_uncertain_child_cannot_reuse_cleanup_permission(monkeypatch):
    from app.discovery import windows_job

    first = Mock(pid=1234, returncode=0)
    first.communicate.return_value = ("", "")
    first.wait.return_value = 0
    first.poll.return_value = 0
    second = Mock(pid=5678, returncode=0)
    second.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
    second.wait.return_value = 0
    second.poll.return_value = 0
    good_job = Mock()
    uncertain_job = Mock()
    uncertain_job.terminate_and_wait.side_effect = RuntimeError("private")
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(side_effect=[good_job, uncertain_job]))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(side_effect=[first, second]))
    real_terminate = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: real_terminate(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    run = runner.VerificationRun("exact", env={})
    monkeypatch.setattr(run, "prepare", lambda: run.call(["first"]))
    monkeypatch.setattr(run, "create", lambda: run.call(["second"]))
    for stage in ("start", "verify_runtime", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, stage, Mock())
    with pytest.raises(runner.VerificationError, match="Cleanup could not be verified"):
        run.execute()
    first.poll.assert_called_once()
    good_job.terminate_and_wait.assert_called_once()
    run.cleanup.assert_not_called()
    run.start.assert_not_called()


def test_successful_compose_without_visible_resources_remains_unresolved(monkeypatch):
    run, commands, _ = creation_scenario(monkeypatch, absent=True)
    with pytest.raises(runner.VerificationError, match="exactly one container and network"):
        run.create()
    assert run.creation_uncertain
    with pytest.raises(runner.VerificationError, match="manual cleanup may be required"):
        run.cleanup()
    assert not any("rm" in args for args in commands)


@pytest.mark.parametrize("failure", ["query", "short", "long", "termination", "deadline", "zero"])
def test_windows_job_typed_verification_outcomes(monkeypatch, failure):
    import ctypes

    from app.discovery import windows_job

    job = object.__new__(windows_job.WindowsJob)
    job.handle = 123
    job.api = Mock()

    def query(handle, kind, address, size, returned):
        accounting = ctypes.cast(address, ctypes.POINTER(windows_job._BasicAccounting)).contents
        assert bytes(accounting) == bytes(size)
        ctypes.cast(returned, ctypes.POINTER(windows_job.wintypes.DWORD)).contents.value = size + {
            "short": -1,
            "long": 1,
        }.get(failure, 0)
        accounting.active_processes = 0 if failure in {"zero", "short", "long"} else 1
        return failure != "query"

    job.api.QueryInformationJobObject.side_effect = query
    job.api.TerminateJobObject.return_value = failure != "termination"
    expected = {
        "query": windows_job.JobActiveProcessQueryError,
        "short": windows_job.JobActiveProcessQueryError,
        "long": windows_job.JobActiveProcessQueryError,
        "termination": windows_job.JobTerminationRequestError,
        "deadline": windows_job.JobTerminationDeadlineError,
    }
    if failure == "zero":
        job.terminate_and_wait(0)
        job.api.TerminateJobObject.assert_not_called()
    else:
        with pytest.raises(expected[failure]) as error:
            job.terminate_and_wait(0)
        assert runner._job_failure_category(error.value) in {
            "Job active-process query failure",
            "Job termination-request failure",
            "Job termination deadline expiry",
        }
        if failure in {"query", "short", "long"}:
            job.api.TerminateJobObject.assert_not_called()


@pytest.mark.parametrize("failure", ["wait", "poll", "alive", "reap"])
def test_independent_launcher_failure_blocks_cleanup(monkeypatch, failure):
    process = Mock(pid=1234, returncode=0)
    process.wait.return_value = 0
    process.poll.return_value = 0
    if failure == "wait":
        process.wait.side_effect = OSError("private")
    elif failure == "poll":
        process.poll.side_effect = OSError("private")
    elif failure == "alive":
        process.poll.return_value = None
    else:
        process.wait.return_value = 1
    run = runner.VerificationRun("exact", env={})
    monkeypatch.setattr(
        run,
        "prepare",
        lambda: runner.terminate_child(
            process, Mock(), windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    cleanup = Mock()
    monkeypatch.setattr(run, "cleanup", cleanup)
    with pytest.raises(runner.VerificationError) as error:
        run.execute()
    cleanup.assert_not_called()
    assert "private" not in str(error.value)
    process.communicate.assert_not_called()


@pytest.mark.parametrize(
    "output_failure", [subprocess.TimeoutExpired("private", 5), OSError("private")]
)
def test_output_failure_after_handle_exit_is_not_process_uncertainty(output_failure):
    process = Mock(pid=1234, returncode=0)
    process.wait.return_value = 0
    process.poll.return_value = 0
    process.communicate.side_effect = output_failure
    events = []
    process.wait.side_effect = lambda **kw: events.append("wait") or 0
    process.poll.side_effect = lambda: events.append("poll") or 0
    process.communicate.side_effect = lambda **kw: (_ for _ in ()).throw(output_failure)
    warning = runner.terminate_child(
        process, Mock(), windows=True, taskkill_runner=Mock(return_value=Mock(returncode=1))
    )
    assert warning in {"output deadline expired", "output read failed"}
    assert events == ["wait", "poll"]
    for pipe in (process.stdin, process.stdout, process.stderr):
        pipe.close.assert_called_once()


@pytest.mark.parametrize("pending", [False, True])
def test_pipe_polling_has_bounded_eof_wait_without_reader_threads(monkeypatch, pending):
    import io

    process = object.__new__(runner.ContainedPopen)
    process._child_created = False
    process.args = ["synthetic"]
    process.stdin = io.BytesIO()
    process.stdout = io.BytesIO()
    process.stderr = io.BytesIO()
    process.poll = Mock(return_value=0)
    process.wait = Mock(return_value=0)
    monkeypatch.setattr(process, "_read_available", Mock(return_value=(b"", not pending)))
    if pending:
        with pytest.raises(subprocess.TimeoutExpired):
            process.communicate(input="G", timeout=0)
        process.wait.assert_not_called()
    else:
        assert process.communicate(input="G", timeout=1) == ("", "")
        process.wait.assert_called_once()
    assert not hasattr(process, "stdout_thread")
    assert not hasattr(process, "stderr_thread")
    runner._close_process_pipes(process)
    assert process.stdout.closed and process.stderr.closed


def test_pipe_output_overflow_is_explicit_and_memory_bounded(monkeypatch):
    import io

    process = object.__new__(runner.ContainedPopen)
    process._child_created = False
    process.args = ["synthetic"]
    process.stdin = io.BytesIO()
    process.stdout = io.BytesIO()
    process.stderr = io.BytesIO()
    process.OUTPUT_LIMIT = 2
    monkeypatch.setattr(process, "_read_available", Mock(return_value=(b"abc", False)))
    with pytest.raises(runner.OutputDrainError, match="output limit exceeded"):
        process.communicate(input="G", timeout=1)
    assert sum(map(len, process._captured)) == 0
    runner._close_process_pipes(process)


def test_output_drain_failure_preserves_verified_original_interruption(monkeypatch, capsys):
    from app.discovery import windows_job

    original = KeyboardInterrupt()
    process = Mock(pid=1234, returncode=0)
    process.wait.return_value = process.poll.return_value = 0
    process.communicate.side_effect = [original, subprocess.TimeoutExpired("private", 5)]
    job = Mock()
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    actual = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: actual(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=1))
        ),
    )
    run = runner.VerificationRun("exact", env={})
    for stage in ("create", "start", "verify_runtime", "migrate", "tests", "cleanup"):
        monkeypatch.setattr(run, stage, Mock())
    monkeypatch.setattr(run, "prepare", lambda: run.call(["synthetic"]))
    with pytest.raises(KeyboardInterrupt) as error:
        run.execute()
    assert error.value is original
    run.cleanup.assert_called_once()
    run.create.assert_not_called()
    process.wait.assert_called_once()
    output = capsys.readouterr().err
    assert "output-draining failure" in output and "exit verified" in output
    assert "private" not in output


def test_pipe_close_failure_attempts_all_handles_and_is_sanitized():
    process = Mock()
    process.stdout.close.side_effect = OSError("private")
    with pytest.raises(runner.OutputDrainError, match="handle closure failed") as error:
        runner._close_process_pipes(process)
    for pipe in (process.stdin, process.stdout, process.stderr):
        pipe.close.assert_called_once()
    assert "private" not in str(error.value)


def test_runtime_assertion_failures_distinguish_pg_storage_categories():
    output = "\n".join(
        [
            "[FAIL] PostgreSQL startup configuration: container PGDATA mismatch; password=secret",
            "[FAIL] PostgreSQL process command: mismatch; postgresql://u:p@127.0.0.1/db",
            "[FAIL] PostgreSQL effective PGDATA: SQL data_directory mismatch",
            "[FAIL] PostgreSQL storage identity: data_directory mismatch",
            (
                "Actual PostgreSQL identity, data_directory or configuration paths "
                "differ from disposable target."
            ),
        ]
    )
    assertions = runner._runtime_assertion_failures(output)
    assert assertions == (
        "PostgreSQL startup configuration",
        "PostgreSQL process command",
        "PostgreSQL effective PGDATA",
        "PostgreSQL storage identity",
    )
    err = runner.RuntimeVerificationError(1, assertions)
    message = str(err)
    assert "password" not in message
    assert "secret" not in message
    assert "postgresql://" not in message


def test_verify_runtime_sanitizes_pgdata_and_sql_identity_failures(monkeypatch):
    class FailedVerifierProcess:
        returncode = 1
        pid = 2345

        def __init__(self, *args, **kwargs):
            pass

        def wait(self, timeout):
            return self.returncode

        def poll(self):
            return self.returncode

        def communicate(self, *, input, timeout):
            assert input == "G"
            return (
                "[FAIL] PostgreSQL effective PGDATA: SQL data_directory mismatch; "
                "password=supersecret\n"
                "[FAIL] PostgreSQL storage identity: data_directory mismatch\n",
                "Actual PostgreSQL identity, data_directory or configuration paths "
                "differ from disposable target.\n"
                "DATABASE_URL=postgresql+psycopg://u:supersecret@127.0.0.1:5432/fynd_test\n",
            )

    class NoopJob:
        def assign(self, _pid):
            pass

        def terminate_and_wait(self, _timeout):
            pass

        def close(self):
            pass

    monkeypatch.setattr(runner, "ContainedPopen", FailedVerifierProcess)
    if os.name == "nt":
        from app.discovery import windows_job

        monkeypatch.setattr(windows_job, "WindowsJob", NoopJob)

    run = systemroot_run(monkeypatch, {"SystemRoot": r"C:\Windows"})
    run.env.update(DATABASE_URL="synthetic", FYND_TEST_PG_HOST_PORT="12345")
    monkeypatch.setattr(
        run,
        "call",
        lambda args, **_kwargs: runner.run_command(args, env=run.env, cwd=runner.ROOT, timeout=10),
    )
    with pytest.raises(runner.RuntimeVerificationError) as error:
        run.verify_runtime()
    assert error.value.assertions == (
        "PostgreSQL effective PGDATA",
        "PostgreSQL storage identity",
    )
    assert "supersecret" not in str(error.value)
    assert "postgresql+psycopg://" not in str(error.value)


@pytest.mark.parametrize("output_kind", ["failed", "truncated"])
@pytest.mark.parametrize("unsafe", [None, "job", "reaping", "ownership"])
def test_incomplete_output_full_command_and_cleanup(monkeypatch, output_kind, unsafe):
    import io

    from app.discovery import windows_job

    # Real polling/collection and command control flow, with only OS boundaries
    # replaced. The launcher already has a cached zero exit status.
    process = object.__new__(runner.ContainedPopen)
    process._child_created = False
    process.args = ["synthetic"]
    process.pid = 1234
    process.returncode = 0
    process.stdin = io.BytesIO()
    process.stdout = io.BytesIO()
    process.stderr = io.BytesIO()
    process.wait = Mock(return_value=0)
    process.poll = Mock(return_value=0)
    process.OUTPUT_LIMIT = 2
    reader = Mock(return_value=(b"abc", False))
    if output_kind == "failed":
        reader.side_effect = OSError("private output marker")
    monkeypatch.setattr(process, "_read_available", reader)
    job = Mock()
    if unsafe == "job":
        job.terminate_and_wait.side_effect = windows_job.JobActiveProcessQueryError("private")
    if unsafe == "reaping":
        process.wait.side_effect = subprocess.TimeoutExpired("private", 5)
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    actual_terminate = runner.terminate_child
    monkeypatch.setattr(
        runner,
        "terminate_child",
        lambda p, j: actual_terminate(
            p, j, windows=True, taskkill_runner=Mock(return_value=Mock(returncode=0))
        ),
    )
    run, commands = cleanup_run(monkeypatch)
    if unsafe == "ownership":
        obj = resource(run, run.container_id)
        obj["Id"] = "c" * 64
        monkeypatch.setattr(run, "inspect", lambda *args, **kwargs: obj)
    for stage in ("prepare", "create", "start", "migrate", "tests"):
        monkeypatch.setattr(run, stage, Mock())
    monkeypatch.setattr(run, "verify_runtime", lambda: run.call(["synthetic"]))
    with pytest.raises(runner.VerificationError) as error:
        run.execute()
    message = str(error.value)
    assert "private" not in message
    run.migrate.assert_not_called()
    run.tests.assert_not_called()
    assert process.output_state == output_kind
    assert process.returncode == 0  # A cached successful exit cannot erase failure.
    with pytest.raises(runner.OutputDrainError, match="output incomplete"):
        process.communicate(timeout=1)
    reader.assert_called_once()
    removals = [args for args in commands if "rm" in args]
    if unsafe is None:
        assert "cleanup completed" in message
        assert removals == [("rm", "-f", "a" * 64), ("network", "rm", "b" * 64)]
        assert not run.process_lifecycle.uncertain
        job.terminate_and_wait.assert_called_once()
        process.wait.assert_called_once()
        process.poll.assert_called_once()
    else:
        assert "cleanup completed" not in message
        assert not removals
        assert run.process_lifecycle.uncertain == (unsafe != "ownership")


@pytest.mark.parametrize(
    "failure", ["identity", "api_start", "build", "web_start", "playwright", None]
)
def test_browser_worker_gates_and_scopes_execution(monkeypatch, failure, capsys):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    import sqlalchemy

    from app import migration_safety
    from tests import run_lifecycle_e2e as worker

    monkeypatch.setattr(worker, "require_containment", Mock())
    monkeypatch.setattr(
        worker.os,
        "environ",
        {
            "FYND_MIGRATION_TARGET": "test",
            "DATABASE_URL": "unused-mocked-target",
            "FYND_TEST_PG_HOST_PORT": "31000",
        },
    )
    monkeypatch.setattr(
        migration_safety, "validate_configuration", Mock(return_value=SimpleNamespace(url="unused"))
    )
    identity = Mock(side_effect=RuntimeError("private") if failure == "identity" else None)
    monkeypatch.setattr(migration_safety, "verify_identity", identity)
    engine = MagicMock()
    monkeypatch.setattr(sqlalchemy, "create_engine", Mock(return_value=engine))
    monkeypatch.setattr(worker, "port", Mock(side_effect=[31001, 31002]))
    monkeypatch.setattr(worker.shutil, "which", Mock(return_value="node"))
    popen = Mock()
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    waits = Mock(
        side_effect=[RuntimeError("private")]
        if failure == "api_start"
        else [None, RuntimeError("private")]
        if failure == "web_start"
        else None
    )
    monkeypatch.setattr(worker, "wait_http", waits)
    stats = {"expected": 10, "unexpected": 0, "skipped": 0, "flaky": 0}
    result = SimpleNamespace(returncode=0, stdout=json.dumps({"stats": stats}))
    calls = Mock(
        side_effect=[RuntimeError("private")]
        if failure == "build"
        else [result, RuntimeError("private")]
        if failure == "playwright"
        else None,
        return_value=result,
    )
    monkeypatch.setattr(worker.subprocess, "run", calls)
    if failure:
        with pytest.raises(RuntimeError, match="private"):
            worker.main()
        assert "FYND_BROWSER_ACCEPTANCE_PASSED" not in capsys.readouterr().out
    else:
        worker.main()
        output = capsys.readouterr().out
        assert "FYND_BROWSER_ACCEPTANCE_PASSED" in output
        assert "FYND_BROWSER_TESTS:10_passed" in output
    engine.dispose.assert_called_once()
    if failure == "identity":
        popen.assert_not_called()
    for call in calls.call_args_list:
        assert "migration_runner" not in call.args[0]
        assert "pytest" not in call.args[0]
        assert call.kwargs["timeout"] <= 360
    if failure in {"identity", "api_start", "build", "web_start"}:
        assert not any("--reporter=json" in call.args[0] for call in calls.call_args_list)


@pytest.mark.parametrize("module", [runner.MODULE, runner.COORDINATION_MODULE])
def test_test_reporting_does_not_emit_parameters_or_failure_bodies(capsys, module):
    runner.report_test_results(
        module, f"{module}::test_example[private-token] FAILED [100%]\nsecret traceback"
    )
    assert capsys.readouterr().out == f"{module}::test_example FAILED\n"


@pytest.mark.parametrize("module", [runner.COORDINATION_MODULE, runner.PIPELINE_MODULE])
@pytest.mark.parametrize("returncode", [0, 1])
def test_contained_command_reports_sanitized_outcomes_for_allowed_modules(
    monkeypatch, capsys, module, returncode
):
    if os.name != "nt":
        pytest.skip("Windows Job Object runner")
    from app.discovery import windows_job

    fake_secret = "FAKE_SECRET_TOKEN_9f8e7d"
    fake_param = "param_dsn_password_123"
    fake_traceback = "Traceback (most recent call last):\n  AssertionError: leaked_row_value"
    fake_stderr = f"STDERR_LEAK {fake_secret} RuntimeError: boom"
    second_outcome = "PASSED" if returncode == 0 else "FAILED"
    stdout = (
        f"{module}::test_alpha[{fake_param}] PASSED [ 50%]\n"
        f"{module}::test_beta[{fake_secret}] {second_outcome} [100%]\n"
        f"{fake_traceback}\n"
        f"arbitrary output containing {fake_secret}\n"
    )
    expected_out = f"{module}::test_alpha PASSED\n{module}::test_beta {second_outcome}\n"

    job = Mock()
    process = Mock(returncode=returncode, output_state="complete")
    process.communicate.return_value = (stdout, fake_stderr)
    monkeypatch.setattr(windows_job, "WindowsJob", Mock(return_value=job))
    monkeypatch.setattr(runner, "ContainedPopen", Mock(return_value=process))
    monkeypatch.setattr(runner, "_wait_launcher", Mock())
    monkeypatch.setattr(runner, "_close_process_pipes", Mock())
    monkeypatch.setattr(runner, "_verified_process_exit", Mock())

    command = [
        sys.executable,
        "-B",
        "-m",
        "pytest",
        "-v",
        "-ra",
        "-p",
        "no:cacheprovider",
        module,
    ]
    if returncode == 0:
        result = runner._run_contained_command(command, env={}, cwd=runner.ROOT, timeout=10)
        assert result == stdout
        error_text = ""
    else:
        with pytest.raises(runner.CommandNonzeroExitError) as exc_info:
            runner._run_contained_command(command, env={}, cwd=runner.ROOT, timeout=10)
        assert exc_info.value.returncode == 1
        error_text = str(exc_info.value)

    captured = capsys.readouterr()
    assert captured.out == expected_out
    assert captured.err == ""
    for leaked in (fake_secret, fake_param, "Traceback", "leaked_row_value", "STDERR_LEAK"):
        assert leaked not in captured.out
        assert leaked not in captured.err
        assert leaked not in error_text
    job.terminate_and_wait.assert_called_once()
    job.close.assert_called_once()
