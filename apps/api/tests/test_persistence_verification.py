"""Offline process/resource safety checks. No Docker or database is accessed."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from app import persistence_verification as runner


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
    for name in ("prepare", "create", "start", "verify_runtime", "migrate", "tests"):
        monkeypatch.setattr(run, name, lambda: None)
    monkeypatch.setattr(run, "cleanup", Mock(side_effect=RuntimeError("sensitive marker")))
    with pytest.raises(runner.VerificationError, match="Cleanup incomplete") as error:
        run.execute()
    assert "sensitive marker" not in str(error.value)


class FakeProcess:
    pid = 1234

    def __init__(self, *, exits_on_communicate=True):
        self.exits_on_communicate = exits_on_communicate
        self.exited = False
        self.calls = []

    def poll(self):
        return 0 if self.exited else None

    def communicate(self, timeout):
        self.calls.append("reap")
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
    import signal

    process = FakeProcess()
    calls = []
    kill_signal = getattr(signal, "SIGKILL", 9)
    monkeypatch.setattr(signal, "SIGKILL", kill_signal, raising=False)

    def probe(group_id, sig):
        calls.append((group_id, sig))
        if sig == 0:
            raise ProcessLookupError
        assert sig == kill_signal

    monkeypatch.setattr(runner.os, "killpg", probe, raising=False)
    runner.terminate_child(process, windows=False)
    assert calls == [(process.pid, kill_signal), (process.pid, 0)]
    assert process.calls == ["reap"]
    assert process.poll() == 0


def test_posix_group_still_present_withholds_cleanup_after_launcher_exit(monkeypatch):
    import signal

    process = FakeProcess()
    calls = []
    kill_signal = getattr(signal, "SIGKILL", 9)
    monkeypatch.setattr(signal, "SIGKILL", kill_signal, raising=False)

    def probe(group_id, sig):
        calls.append((group_id, sig))

    monkeypatch.setattr(runner.os, "killpg", probe, raising=False)
    monkeypatch.setattr(runner, "PROCESS_GROUP_REAP_TIMEOUT_SECONDS", 0)
    with pytest.raises(runner.ProcessTerminationError, match="(?i)process group remained active"):
        runner.terminate_child(process, windows=False)
    assert calls == [(process.pid, kill_signal), (process.pid, 0)]
    assert process.calls == ["reap"]
    assert process.poll() == 0


def test_posix_group_probe_error_fails_closed(monkeypatch):
    process = FakeProcess()
    monkeypatch.setattr(
        runner.os,
        "killpg",
        Mock(side_effect=[None, OSError("synthetic probe failure")]),
        raising=False,
    )
    with pytest.raises(runner.ProcessTerminationError, match="emptiness check failed"):
        runner.terminate_child(process, windows=False)
    assert process.poll() == 0
    assert process.calls == ["reap"]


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

    with pytest.raises(runner.ProcessTerminationError, match="reaping failed"):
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
    with pytest.raises(runner.VerificationError, match="Cleanup withheld"):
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
    with pytest.raises(runner.VerificationError, match="volumes already exist"):
        run.prepare()
    assert any(args[0] == "volume" for args in calls)
    assert not any(args[0] == "compose" for args in calls)
    assert "FYND_TEST_PG_HOST_PORT" not in run.env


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
