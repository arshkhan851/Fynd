"""Explicit, bounded disposable PostgreSQL persistence verification.

Nothing runs on import. CLI requires --execute and an exact reviewed revision.
No production application modules or dotenv files are imported here.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path, PureWindowsPath

from app.postgres_test_safety import reject_ambient_pg

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / "apps" / "api"
RUN_LABEL = "fynd.persistence-verification"
MODULE = "tests/test_discovery_persistence.py"
QA_MODULES = (
    "tests/test_auth_token_lifecycle_integration.py",
    "tests/test_auth_rate_limit_integration.py",
    "tests/test_auth_email_delivery_integration.py",
    MODULE,
    "tests/test_discovery_persistence_authorization.py",
)
PIPELINE_MODULE = "tests/test_pipeline_postgres.py"
COORDINATION_MODULE = "tests/test_competition_coordination_postgres.py"
DUPLICATES_MODULE = "tests/test_duplicate_detection_v1_postgres.py"
REVIEW_MODULES = (
    "tests/test_review.py",
    "tests/test_review_service_stage3.py",
    "tests/test_submission_approval.py",
)
CHANGE_CONCURRENCY_MODULE = "tests/test_competition_change_concurrency.py"
ALLOWED_TEST_MODULES = (
    *QA_MODULES,
    PIPELINE_MODULE,
    COORDINATION_MODULE,
    DUPLICATES_MODULE,
    *REVIEW_MODULES,
    CHANGE_CONCURRENCY_MODULE,
)
SUITES = {
    "persistence": (MODULE,),
    "phase3f": QA_MODULES,
    "browser": (),
    "pipeline": (PIPELINE_MODULE,),
    "coordination": (COORDINATION_MODULE,),
    "duplicates": (DUPLICATES_MODULE,),
    "review": REVIEW_MODULES,
    "changes": (CHANGE_CONCURRENCY_MODULE,),
}


def report_test_results(module, output):
    """Emit fixed outcomes only, never assertion bodies or parameter values."""
    if module not in ALLOWED_TEST_MODULES:
        return
    for line in output.splitlines():
        match = re.fullmatch(
            re.escape(module) + r"::(test_[A-Za-z0-9_]+)(?:\[[^\r\n]*\])? "
            r"(PASSED|FAILED|ERROR|SKIPPED)\s*(?:\[\s*\d+%\])?",
            line.strip(),
        )
        if match:
            print(f"{module}::{match[1]} {match[2]}", flush=True)


class ProcessLifecycle:
    """Cleanup permission starts closed before any child-creating operation."""

    def __init__(self):
        self.uncertain = False


_active_lifecycle = ContextVar("persistence_process_lifecycle", default=None)


def _verified_process_exit():
    state = _active_lifecycle.get()
    if state is not None:
        state.uncertain = False


class VerificationError(RuntimeError):
    pass


class PrepareDiagnosticFailure(VerificationError):
    ALLOWED_CATEGORIES = {
        "docker_executable_unavailable",
        "docker_command_timeout",
        "docker_command_nonzero_exit",
        "docker_command_execution_error",
        "invalid_inspection_json",
        "ownership_identity_validation_failed",
        "unexpected_preexisting_resources",
    }

    def __init__(self, category):
        self.category = (
            category if category in self.ALLOWED_CATEGORIES else "prepare_operation_failed"
        )
        super().__init__(self.category)


class RuntimeBoundaryError(VerificationError):
    def __init__(self, category, detail=None):
        allowed = {
            "container inspection",
            "container ownership",
            "network identity",
            "network address",
            "verifier process setup",
            "Windows Job Object setup",
            "verifier launch or communication",
        }
        label = category if category in allowed else "unclassified runtime boundary"
        if category == "verifier process setup" and detail in {
            "powershell_systemroot_missing",
            "powershell_systemroot_invalid",
            "powershell_path_construction_failed",
        }:
            label += "; " + detail
        super().__init__(label)


@contextmanager
def runtime_boundary(category):
    try:
        yield
    except (
        ProcessTerminationError,
        CommandTimeoutError,
        RuntimeVerificationError,
        RuntimeBoundaryError,
    ):
        raise
    except Exception:
        raise RuntimeBoundaryError(category) from None


def runner_source_hash():
    try:
        return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    except Exception:
        return "unavailable"


TERMINATE_COMMAND_TIMEOUT_SECONDS = 5
CHILD_REAP_TIMEOUT_SECONDS = 5
PROCESS_GROUP_REAP_TIMEOUT_SECONDS = 5
TERMINATION_GRACE_SECONDS = (
    2 * TERMINATE_COMMAND_TIMEOUT_SECONDS
    + 2 * CHILD_REAP_TIMEOUT_SECONDS
    + PROCESS_GROUP_REAP_TIMEOUT_SECONDS
)
AMBIGUOUS_CREATE_DISCOVERY_SECONDS = 15
CLEANUP_RESERVE_SECONDS = 30


class ProcessTerminationError(VerificationError):
    """A child may still be alive; database resource cleanup must stop."""


class CommandTimeoutError(VerificationError):
    def __init__(self, overshoot_seconds, *, output_failed=False):
        self.overshoot_seconds = max(0.0, overshoot_seconds)
        super().__init__(
            f"Child deadline exceeded; termination verified; "
            f"deadline overshoot={self.overshoot_seconds:.3f}s"
            + ("; Pipe-reader/output-draining failure; output unavailable" if output_failed else "")
        )


class CommandExecutableUnavailableError(VerificationError):
    """The process launcher could not start the requested executable."""


class CommandNonzeroExitError(VerificationError):
    """A contained child exited nonzero; raw output stays suppressed."""

    def __init__(self, returncode):
        self.returncode = returncode
        super().__init__(f"Child command failed (exit {returncode}); output suppressed")


# Exact fixed messages emitted by the verifier's top-level stderr handler.
# Never echo the matching line or use arbitrary exception text as a label.
RUNTIME_FIXED_FAILURES = {
    "Unexpected PostgreSQL command, entrypoint, PGDATA or connection override.": (
        "PostgreSQL startup configuration"
    ),
    "Running PostgreSQL process has unexpected PGDATA or command arguments.": (
        "PostgreSQL process configuration"
    ),
    (
        "Actual PostgreSQL identity, data_directory or configuration paths "
        "differ from disposable target."
    ): "PostgreSQL storage identity",
}

RUNTIME_ASSERTION_NAMES = frozenset(
    {
        "Docker daemon locality",
        "Compose project identity",
        "Compose service and test database identity",
        "Required database password configured",
        "Container ID",
        "Container state",
        "Host bind address",
        "Selected host port",
        "Internal PostgreSQL port",
        "Configured/runtime binding agreement",
        "Tmpfs configuration",
        "Actual live data mount",
        "Persistent volume/bind mounts",
        "Healthcheck",
        "Restart policy",
        "Extra containers in project",
        "PostgreSQL effective PGDATA",
        "PostgreSQL process command",
    }
    | set(RUNTIME_FIXED_FAILURES.values())
)


class RuntimeVerificationError(VerificationError):
    """Safe runtime failure containing only allowlisted assertion names."""

    def __init__(self, exit_code: int, assertions: list[str] | tuple[str, ...]):
        self.exit_code = exit_code
        self.assertions = tuple(name for name in assertions if name in RUNTIME_ASSERTION_NAMES)
        detail = ", ".join(self.assertions) or "no allowlisted assertion reported"
        super().__init__(f"Runtime verifier failed (exit {exit_code}); failed checks: {detail}")


def _runtime_assertion_failures(output: str) -> tuple[str, ...]:
    """Extract only known assertion names; discard all child-provided details."""
    failures = []
    for line in output.splitlines():
        if line in RUNTIME_FIXED_FAILURES:
            failures.append(RUNTIME_FIXED_FAILURES[line])
        match = re.match(r"^\[FAIL\]\s+([^:]+):", line)
        if match and match.group(1) in RUNTIME_ASSERTION_NAMES:
            failures.append(match.group(1))
    return tuple(dict.fromkeys(failures))


def _is_runtime_verifier_command(args) -> bool:
    return any(
        str(argument).replace("\\", "/").rsplit("/", 1)[-1].casefold()
        == "verify-test-postgres-runtime.ps1"
        for argument in args
    )


def _resource_identifiers(run) -> str:
    project = getattr(run, "project", None)
    if not isinstance(project, str) or not re.fullmatch(r"fynd-persistence-[0-9a-f]{32}", project):
        project = "unavailable"

    def resource_id(value):
        return (
            value
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
            else "unavailable"
        )

    return (
        f"project={project}; container={resource_id(getattr(run, 'container_id', None))}; "
        f"network={resource_id(getattr(run, 'network_id', None))}"
    )


class OutputDrainError(VerificationError):
    """Output collection failed; this does not assert that a process is alive."""


def _job_failure_category(exc):
    from app.discovery.windows_job import (
        JobActiveProcessQueryError,
        JobTerminationDeadlineError,
        JobTerminationRequestError,
    )

    for kind, label in (
        (JobTerminationRequestError, "Job termination-request failure"),
        (JobActiveProcessQueryError, "Job active-process query failure"),
        (JobTerminationDeadlineError, "Job termination deadline expiry"),
    ):
        if isinstance(exc, kind):
            return label
    return "Job containment verification failure"


def _wait_launcher(process):
    try:
        status = process.wait(timeout=CHILD_REAP_TIMEOUT_SECONDS)
    except BaseException:
        raise ProcessTerminationError("Process-handle wait failure; cleanup prohibited") from None
    try:
        observed = process.poll()
    except BaseException:
        raise ProcessTerminationError(
            "Launcher exit verification failure; cleanup prohibited"
        ) from None
    if observed is None:
        raise ProcessTerminationError("Launcher exit verification failure; cleanup prohibited")
    if status != observed or process.returncode != observed:
        raise ProcessTerminationError("Launcher reaping failure; cleanup prohibited")


class ContainedPopen(subprocess.Popen):
    """Windows pipe polling: no output reader threads or temporary output files.

    PeekNamedPipe reports currently available bytes. This object is the sole
    reader, so ReadFile via os.read consumes only that amount. Synchronous OS
    calls cannot be preempted, but polling and output memory are bounded.
    """

    OUTPUT_LIMIT = 8 * 1024 * 1024  # per stream; overflow is a failure, never success

    def _read_available(self, stream):
        import ctypes
        import msvcrt
        from ctypes import wintypes

        api = ctypes.WinDLL("kernel32", use_last_error=True)
        peek = api.PeekNamedPipe
        peek.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        peek.restype = wintypes.BOOL
        available = wintypes.DWORD()
        handle = msvcrt.get_osfhandle(stream.fileno())
        if not peek(handle, None, 0, None, ctypes.byref(available), None):
            if ctypes.get_last_error() == 109:  # ERROR_BROKEN_PIPE: all writers closed
                return b"", True
            raise OutputDrainError("Pipe-reader/output-draining failure")
        if not available.value:
            return b"", False
        return os.read(stream.fileno(), min(available.value, 65536)), False

    def communicate(self, input=None, timeout=None):
        # Output failure is sticky, even after wait/poll caches a successful exit.
        # Process containment and reaping are verified separately by the caller.
        state = self.__dict__.get("output_state", "pending")
        if state in {"failed", "truncated"}:
            raise OutputDrainError("Pipe-reader/output-draining failure; output incomplete")
        self.output_state = "pending"
        try:
            result = self._collect_output(input=input, timeout=timeout)
        except BaseException:
            if self.output_state != "truncated":
                self.output_state = "failed"
            raise
        self.output_state = "complete"
        return result

    def _collect_output(self, input=None, timeout=None):
        if timeout is None:
            raise OutputDrainError("Unbounded output draining refused")
        if not hasattr(self, "_captured"):
            self._captured = [bytearray(), bytearray()]
            self._eof = [False, False]
        deadline = time.monotonic() + timeout
        if self.stdin and not self.stdin.closed:
            if input is not None:
                if input != "G":
                    raise OutputDrainError("Invalid launcher handshake")
                if self.stdin.write(b"G") != 1:
                    raise OutputDrainError("Launcher handshake write failure")
            self.stdin.close()
        elif input is not None:
            raise OutputDrainError("Repeated launcher handshake refused")
        while True:
            for index, stream in enumerate((self.stdout, self.stderr)):
                if self._eof[index]:
                    continue
                try:
                    chunk, self._eof[index] = self._read_available(stream)
                except Exception:
                    raise OutputDrainError("Pipe-reader/output-draining failure") from None
                if len(self._captured[index]) + len(chunk) > self.OUTPUT_LIMIT:
                    self.output_state = "truncated"
                    raise OutputDrainError(
                        "Pipe-reader/output-draining failure: output limit exceeded"
                    )
                self._captured[index].extend(chunk)
            if all(self._eof) and self.poll() is not None:
                self.wait(timeout=max(0, deadline - time.monotonic()))
                try:
                    import locale

                    encoding = locale.getencoding()
                    return tuple(
                        bytes(value).decode(encoding).replace("\r\n", "\n")
                        for value in self._captured
                    )
                except Exception:
                    raise OutputDrainError(
                        "Pipe-reader/output-draining failure: decoding failed"
                    ) from None
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(self.args, timeout)
            time.sleep(min(0.01, max(0, deadline - time.monotonic())))


def _close_process_pipes(process):
    # No reader threads use these handles in ContainedPopen. Attempt every close
    # even if one fails; interruptions retain the lifecycle guard.
    failure = None
    interruption = None
    for name in ("stdin", "stdout", "stderr"):
        try:
            stream = getattr(process, name, None)
            if stream is not None:
                stream.close()
        except BaseException as exc:
            if not isinstance(exc, Exception):
                interruption = exc
            failure = True
    if interruption is not None:
        raise interruption
    if failure:
        raise OutputDrainError(
            "Pipe-reader/output-draining failure: handle closure failed"
        ) from None


def terminate_child(process, job=None, *, windows=None, taskkill_runner=subprocess.run):
    """Attempt termination and independently prove the complete worker tree exited.

    On Windows, taskkill is only a fallback attempt: cleanup requires a Job
    Object reporting zero active processes and launcher reaping. POSIX is
    unsupported: process groups cannot contain descendants that change sessions.
    If either Windows proof is unavailable, callers must withhold cleanup.
    """
    windows = os.name == "nt" if windows is None else windows
    if not windows:
        raise ProcessTerminationError(
            "POSIX descendant containment is unsupported; cleanup prohibited"
        )
    job_drained = False
    termination_errors = []
    # Finish bounded safety attempts after an interruption, but never authorize
    # resource cleanup on the strength of an interrupted termination sequence.
    interrupted = False

    if job is not None:
        try:
            job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
            job_drained = True
        except BaseException as exc:
            interrupted = interrupted or not isinstance(exc, Exception)
            termination_errors.append(_job_failure_category(exc))
    try:
        killer = taskkill_runner(
            [
                str(
                    Path(os.environ.get("SystemRoot", "C:\\Windows")) / "System32" / "taskkill.exe"
                ),
                "/PID",
                str(process.pid),
                "/T",
                "/F",
            ],
            capture_output=True,
            timeout=TERMINATE_COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        if killer.returncode != 0:
            termination_errors.append("taskkill attempt failed")
    except BaseException as exc:
        interrupted = interrupted or not isinstance(exc, Exception)
        termination_errors.append("taskkill attempt failed")
    if job is not None and not job_drained:
        try:
            job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
            job_drained = True
        except BaseException as exc:
            interrupted = interrupted or not isinstance(exc, Exception)
            termination_errors.append(_job_failure_category(exc))
    if job is None:
        termination_errors.append("Windows Job Object unavailable")
    reaped = False
    try:
        _wait_launcher(process)
        reaped = True
    except BaseException as exc:
        interrupted = interrupted or not isinstance(exc, Exception)
        termination_errors.append(
            str(exc) if isinstance(exc, ProcessTerminationError) else "Launcher reaping failure"
        )

    tree_termination_confirmed = job_drained
    if job is not None:
        try:
            job.close()
        except BaseException as exc:
            interrupted = interrupted or not isinstance(exc, Exception)
            termination_errors.append("job handle close failed")
    if interrupted or not tree_termination_confirmed or not reaped:
        try:
            _close_process_pipes(process)
        except BaseException:
            termination_errors.append("Pipe-reader/output-draining failure")
        details = ", ".join(termination_errors) or "termination was not confirmed"
        raise ProcessTerminationError(
            f"Child process tree termination/reaping unverified for launcher PID {process.pid} "
            f"({details}); cleanup prohibited"
        ) from None

    output_failed = None
    try:
        process.communicate(timeout=CHILD_REAP_TIMEOUT_SECONDS)
    except Exception as exc:
        output_failed = (
            "output deadline expired"
            if isinstance(exc, subprocess.TimeoutExpired)
            else "output read failed"
        )
    finally:
        _close_process_pipes(process)
    # Output is not a process-exit proof. Return a fixed warning for callers
    # whose command already failed, so they can preserve its original failure.
    return output_failed


def run_command(args, *, env, cwd, timeout):
    if os.name != "nt":
        raise VerificationError("Persistence verification requires Windows Job Object containment")
    state = _active_lifecycle.get()
    if state is None:
        state = ProcessLifecycle()
    if state.uncertain:
        raise ProcessTerminationError("Previous child exit is unverified; cleanup prohibited")
    token = _active_lifecycle.set(state)
    # Set before Popen, including interruptions before its return/registration.
    state.uncertain = True
    try:
        return _run_contained_command(args, env=env, cwd=cwd, timeout=timeout)
    finally:
        _active_lifecycle.reset(token)


def _run_contained_command(args, *, env, cwd, timeout):
    """Run one bounded command; startup time consumes the supplied time budget.

    Process creation and Windows Job Object APIs are synchronous operating-system
    calls and cannot themselves be interrupted. After they return, elapsed startup
    time is deducted before waiting for command completion. Termination waits add
    at most 25 seconds of configured wait grace; a synchronous OS call may overshoot.
    """
    if timeout <= 0:
        raise VerificationError("Overall verification deadline reached")
    deadline = time.monotonic() + timeout
    job = None
    process = None
    executable_missing_marker = None
    if os.name == "nt":
        with runtime_boundary("Windows Job Object setup"):
            from app.discovery.windows_job import WindowsJob

            job = WindowsJob()
        # Gate the launcher on stdin until job assignment; no command can start
        # early and create descendants outside the job.
        executable_missing_marker = "FYND_CHILD_EXECUTABLE_UNAVAILABLE:" + uuid.uuid4().hex
        gate = (
            "import sys,subprocess\n"
            "if sys.stdin.read(1) != 'G': sys.exit(1)\n"
            "try:\n"
            " result = subprocess.call(sys.argv[1:])\n"
            "except FileNotFoundError:\n"
            f" sys.stderr.write({executable_missing_marker!r})\n"
            " sys.exit(127)\n"
            "sys.exit(result)\n"
        )
        args = [sys.executable, "-I", "-S", "-B", "-c", gate, *args]
    try:
        process = ContainedPopen(
            args,
            env=env,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            text=False,
            bufsize=0,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if job:
            with runtime_boundary("Windows Job Object setup"):
                job.assign(process.pid)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        stdout, stderr = process.communicate(input="G", timeout=remaining)
    except subprocess.TimeoutExpired:
        output_failure = None
        if process is not None:
            try:
                output_failure = terminate_child(process, job)
                _verified_process_exit()
            except ProcessTerminationError as exc:
                overshoot = max(0.0, time.monotonic() - deadline)
                raise ProcessTerminationError(
                    f"{exc}; deadline overshoot={overshoot:.3f}s"
                ) from None
        raise CommandTimeoutError(
            time.monotonic() - deadline, output_failed=bool(output_failure)
        ) from None
    except ProcessTerminationError:
        raise
    except BaseException as exc:
        if process is not None:
            output_failure = terminate_child(process, job)
            _verified_process_exit()
            if output_failure:
                print(
                    "Pipe-reader/output-draining failure; containment and launcher exit verified",
                    file=sys.stderr,
                )
        elif job is not None:
            try:
                job.close()
            except BaseException:
                raise ProcessTerminationError(
                    "Child launcher was not created but Job Object cleanup is unverified"
                ) from None
        if not isinstance(exc, Exception):
            raise
        if isinstance(exc, (RuntimeBoundaryError, OutputDrainError)):
            raise exc from None
        if _is_runtime_verifier_command(args):
            raise RuntimeBoundaryError("verifier launch or communication") from None
        raise VerificationError("Child execution failed; details suppressed") from None
    if job:
        try:
            job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
            job.close()
        except BaseException as exc:
            # A failed normal close may leave descendants alive. Use both
            # termination paths; refuse cleanup if neither can be verified.
            terminate_child(process, job)
            _verified_process_exit()
            if not isinstance(exc, Exception):
                raise
            raise VerificationError(
                "Child completed but containment cleanup failed; descendants terminated"
            ) from None
    _wait_launcher(process)
    _close_process_pipes(process)
    _verified_process_exit()
    if process.__dict__.get("output_state", "complete") != "complete":
        raise OutputDrainError("Child output incomplete; command success cannot be established")
    if "pytest" in args and args[-1] in ALLOWED_TEST_MODULES:
        report_test_results(args[-1], stdout)
    if process.returncode:
        if _is_runtime_verifier_command(args):
            assertions = _runtime_assertion_failures(f"{stdout}\n{stderr}")
            raise RuntimeVerificationError(process.returncode, assertions) from None
        if "tests.run_lifecycle_e2e" in args:
            stages = {"identity", "api_start", "build", "web_start", "playwright"}
            for stage in sorted(stages):
                if f"FYND_BROWSER_FAILED:{stage}" in stderr.splitlines():
                    raise VerificationError(f"Browser lifecycle failed at {stage}")
        if (
            process.returncode == 127
            and executable_missing_marker is not None
            and stderr == executable_missing_marker.encode("ascii")
        ):
            raise CommandExecutableUnavailableError(
                "Executable unavailable; details suppressed"
            ) from None
        raise CommandNonzeroExitError(process.returncode)
    return stdout


def controlled_environment(original):
    reject_ambient_pg(original)
    if any(key.upper() == "DOCKER_HOST" and value for key, value in original.items()):
        raise VerificationError("DOCKER_HOST override is forbidden")
    names = {
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
        "PATHEXT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMSPEC",
        "DOCKER_CONTEXT",
    }
    env = {}
    for key, value in original.items():
        canonical = key.upper()
        if canonical not in names:
            continue
        if canonical in env and env[canonical] != value:
            raise VerificationError("Conflicting environment key variants")
        env[canonical] = value
    env.update(
        PYTHON_DOTENV_DISABLED="1",
        PYTHONDONTWRITEBYTECODE="1",
        COMPOSE_DISABLE_ENV_FILE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    return env


def assert_owned(resource, *, resource_id, project, nonce, network=False):
    labels = resource.get("Labels", {}) if network else resource.get("Config", {}).get("Labels", {})
    if (
        resource.get("Id") != resource_id
        or labels.get(RUN_LABEL) != nonce
        or labels.get("com.docker.compose.project") != project
        or (not network and labels.get("com.docker.compose.service") != "db")
    ):
        raise VerificationError("Recorded resource identity or ownership changed; cleanup refused")


class VerificationRun:
    def __init__(
        self, revision, *, seconds=900, env=None, command=run_command, suite="persistence"
    ):
        if suite not in SUITES:
            raise VerificationError("Unknown verification suite")
        self.suite = suite
        if seconds < 90 or seconds > 3600:
            raise VerificationError("Overall deadline must be between 90 and 3600 seconds")
        self.env = controlled_environment(os.environ if env is None else env)
        self.command = command
        self.revision = revision
        self.nonce = uuid.uuid4().hex
        self.project = "fynd-persistence-" + self.nonce
        self.context = None
        self.container_id = None
        self.network_id = None
        self.creation_attempted = False
        self.creation_uncertain = False
        self.creation_observed_after_ambiguity = False
        self.process_cleanup_unverified = False
        self.process_lifecycle = ProcessLifecycle()
        self.end = time.monotonic() + seconds
        self.work_end = self.end - 60  # Reserve cleanup and ambiguous-create discovery time.
        self.stage = "configuration"
        self.prepare_current_stage = "not_started"
        self.prepare_diagnostics = []
        self.prepare_failure_category = None
        self.prepare_subprocess_started = None
        self.prepare_return_code_present = None
        self.prepare_return_code = None

    def call(self, args, *, cleanup=False, limit=30, cwd=ROOT, deadline=None):
        if deadline is None:
            deadline = self.end if cleanup else self.work_end
        token = _active_lifecycle.set(self.process_lifecycle)
        try:
            return self.command(
                args, env=self.env, cwd=cwd, timeout=min(limit, deadline - time.monotonic())
            )
        finally:
            _active_lifecycle.reset(token)

    def docker(self, *args, cleanup=False, limit=30, deadline=None):
        prefix = ["docker"] + (["--context", self.context] if self.context else [])
        return self.call(prefix + list(args), cleanup=cleanup, limit=limit, deadline=deadline)

    def inspect(self, resource_id, *, network=False, cleanup=False, deadline=None):
        kind = ("network", "inspect") if network else ("inspect",)
        rows = json.loads(self.docker(*kind, resource_id, cleanup=cleanup, deadline=deadline))
        if len(rows) != 1:
            raise VerificationError("Ambiguous resource inspection")
        return rows[0]

    def discover_owned(self, *, cleanup=False, deadline=None):
        """Capture IDs created under a fresh unpredictable run label, even on create failure."""
        filters = [
            "--filter",
            f"label={RUN_LABEL}={self.nonce}",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
        ]
        containers = self.docker(
            "ps", "-aq", "--no-trunc", *filters, cleanup=cleanup, deadline=deadline
        ).split()
        networks = self.docker(
            "network",
            "ls",
            "-q",
            "--no-trunc",
            *filters,
            cleanup=cleanup,
            deadline=deadline,
        ).split()
        for ids, attr, network in (
            (containers, "container_id", False),
            (networks, "network_id", True),
        ):
            if len(ids) > 1:
                raise VerificationError("Unexpected additional run resources; cleanup refused")
            if ids:
                previous = getattr(self, attr)
                if previous is not None and previous != ids[0]:
                    raise VerificationError("Resource identity changed since recording")
                obj = self.inspect(ids[0], network=network, cleanup=cleanup, deadline=deadline)
                assert_owned(
                    obj, resource_id=ids[0], project=self.project, nonce=self.nonce, network=network
                )
                setattr(self, attr, ids[0])

    def _prepare_step(self, name, operation):
        self.prepare_current_stage = name
        self.prepare_subprocess_started = None
        self.prepare_return_code_present = None
        self.prepare_return_code = None
        try:
            result = operation()
        except PrepareDiagnosticFailure as exc:
            category = exc.category
            self.prepare_failure_category = category
            self.prepare_diagnostics.append(
                {
                    "stage": name,
                    "status": "failed",
                    "failure_category": category,
                    "subprocess_started": self.prepare_subprocess_started,
                    "return_code_present": self.prepare_return_code_present,
                    "return_code": self.prepare_return_code,
                }
            )
            self._emit_prepare_diagnostics("failed")
            raise
        except BaseException:
            category = "prepare_operation_failed"
            self.prepare_failure_category = category
            self.prepare_diagnostics.append(
                {
                    "stage": name,
                    "status": "failed",
                    "failure_category": category,
                    "subprocess_started": self.prepare_subprocess_started,
                    "return_code_present": self.prepare_return_code_present,
                    "return_code": self.prepare_return_code,
                }
            )
            self._emit_prepare_diagnostics("failed")
            raise
        self.prepare_diagnostics.append(
            {
                "stage": name,
                "status": "success",
                "failure_category": None,
                "subprocess_started": self.prepare_subprocess_started,
                "return_code_present": self.prepare_return_code_present,
                "return_code": self.prepare_return_code,
            }
        )
        return result

    def _validate_revision_metadata(self):
        # Resolve only script metadata: no env.py, application import or connection.
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        config = Config(str(API / "alembic.ini"))
        config.set_main_option("script_location", str(API / "migrations"))
        known = {r.revision for r in ScriptDirectory.from_config(config).walk_revisions()}
        if self.revision not in known:
            raise VerificationError("Supply an exact reviewed migration revision")

    def _show_docker_context(self):
        return self.docker("context", "show").strip()

    def _inspect_docker_context(self):
        info = json.loads(self.docker("context", "inspect", self.context))
        if len(info) != 1 or info[0]["Endpoints"]["docker"]["Host"] not in {
            "npipe:////./pipe/docker_engine",
            "npipe:////./pipe/dockerDesktopLinuxEngine",
        }:
            raise VerificationError(
                "This Windows runner requires a local Docker named-pipe context"
            )

    def _scan_existing_resources(self):
        run_label = f"label={RUN_LABEL}={self.nonce}"
        project_label = f"label=com.docker.compose.project={self.project}"
        containers = self._prepare_step(
            "run_project_labeled_container_discovery",
            lambda: self._prepare_list(("ps", "-aq", "--no-trunc"), (run_label, project_label)),
        )
        networks = self._prepare_step(
            "run_project_labeled_network_discovery",
            lambda: self._prepare_list(
                ("network", "ls", "-q", "--no-trunc"), (run_label, project_label)
            ),
        )
        self._prepare_step(
            "owned_container_inspection_identity_validation",
            lambda: self._validate_prepare_owned_resource(containers, network=False),
        )
        self._prepare_step(
            "owned_network_inspection_identity_validation",
            lambda: self._validate_prepare_owned_resource(networks, network=True),
        )
        for name, args in (
            (
                "project_labeled_container_inventory_check",
                ("ps", "-aq", "--filter", project_label),
            ),
            (
                "project_labeled_network_inventory_check",
                ("network", "ls", "-q", "--filter", project_label),
            ),
            (
                "project_labeled_volume_inventory_check",
                ("volume", "ls", "-q", "--filter", project_label),
            ),
        ):
            self._prepare_step(
                name,
                lambda args=args: self._reject_project_inventory(args),
            )

    def _prepare_command(self, args):
        try:
            result = self.docker(*args)
        except (CommandExecutableUnavailableError, FileNotFoundError):
            self.prepare_subprocess_started = False
            self.prepare_return_code_present = False
            raise PrepareDiagnosticFailure("docker_executable_unavailable") from None
        except (CommandTimeoutError, subprocess.TimeoutExpired):
            self.prepare_subprocess_started = True
            self.prepare_return_code_present = False
            raise PrepareDiagnosticFailure("docker_command_timeout") from None
        except (CommandNonzeroExitError, subprocess.CalledProcessError) as exc:
            self.prepare_subprocess_started = True
            self.prepare_return_code_present = True
            returncode = exc.returncode
            if type(returncode) is int and -(2**31) <= returncode < 2**31:
                self.prepare_return_code = returncode
            raise PrepareDiagnosticFailure("docker_command_nonzero_exit") from None
        except Exception:
            self.prepare_subprocess_started = None
            self.prepare_return_code_present = None
            raise PrepareDiagnosticFailure("docker_command_execution_error") from None
        self.prepare_subprocess_started = True
        self.prepare_return_code_present = True
        return result

    def _prepare_list(self, command, labels):
        args = (*command, "--filter", labels[0], "--filter", labels[1])
        ids = self._prepare_command(args).split()
        if len(ids) > 1:
            raise PrepareDiagnosticFailure("unexpected_preexisting_resources")
        return ids

    def _validate_prepare_owned_resource(self, ids, *, network):
        if not ids:
            return
        attribute = "network_id" if network else "container_id"
        previous = getattr(self, attribute)
        if previous is not None and previous != ids[0]:
            raise PrepareDiagnosticFailure("ownership_identity_validation_failed")
        command = ("network", "inspect", ids[0]) if network else ("inspect", ids[0])
        output = self._prepare_command(command)
        try:
            rows = json.loads(output)
            if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                raise ValueError
        except Exception:
            raise PrepareDiagnosticFailure("invalid_inspection_json") from None
        try:
            assert_owned(
                rows[0],
                resource_id=ids[0],
                project=self.project,
                nonce=self.nonce,
                network=network,
            )
        except Exception:
            raise PrepareDiagnosticFailure("ownership_identity_validation_failed") from None
        setattr(self, attribute, ids[0])

    def _reject_project_inventory(self, args):
        if self._prepare_command(args).strip():
            raise PrepareDiagnosticFailure("unexpected_preexisting_resources")

    def _reserve_loopback_port(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            return listener.getsockname()[1]

    def _prepare_connection_configuration(self, port):
        # Port is released before Docker binds. A collision must fail startup, never retry/reuse.
        password = secrets.token_urlsafe(48)
        self.env.update(FYND_TEST_PG_HOST_PORT=str(port), FYND_TEST_PG_PASSWORD=password)
        self.env["DATABASE_URL"] = (
            f"postgresql+psycopg://fynd_test_user:{password}@127.0.0.1:{port}/fynd_test"
        )

    def _emit_prepare_diagnostics(self, status):
        payload = {
            "current_stage": self.prepare_current_stage,
            "status": status,
            "failure_category": self.prepare_failure_category,
            "subprocess_started": self.prepare_subprocess_started,
            "return_code_present": self.prepare_return_code_present,
            "return_code": self.prepare_return_code,
            "creation_attempted": self.creation_attempted,
            "stages": self.prepare_diagnostics,
        }
        try:
            print(
                "FYND_PREPARE_DIAGNOSTIC:" + json.dumps(payload, separators=(",", ":")),
                flush=True,
            )
        except Exception:
            # Diagnostics must never mask a verification result or alter cleanup.
            pass

    def prepare(self):
        self._prepare_step("alembic_revision_metadata_validation", self._validate_revision_metadata)
        self.context = self._prepare_step("docker_context_show", self._show_docker_context)
        self._prepare_step("docker_context_inspect_validation", self._inspect_docker_context)
        self._scan_existing_resources()
        port = self._prepare_step("loopback_port_reservation", self._reserve_loopback_port)
        self._prepare_step(
            "temporary_connection_configuration",
            lambda: self._prepare_connection_configuration(port),
        )
        self.prepare_current_stage = "complete"
        self._emit_prepare_diagnostics("success")

    def create(self):
        override = {
            "services": {"db": {"labels": {RUN_LABEL: self.nonce}}},
            "networks": {"default": {"labels": {RUN_LABEL: self.nonce}}},
        }
        # Contains labels only, never credentials. No repository file is written.
        with tempfile.TemporaryDirectory(prefix="fynd-compose-") as directory:
            path = Path(directory) / "ownership.json"
            path.write_text(json.dumps(override), encoding="utf-8")
            # Daemon-side work may survive CLI termination. Record uncertainty
            # before the request, independently of exception handling.
            self.creation_uncertain = True
            self.creation_attempted = True
            try:
                self.docker(
                    "compose",
                    "--env-file",
                    os.devnull,
                    "-p",
                    self.project,
                    "-f",
                    str(ROOT / "compose.test.yaml"),
                    "-f",
                    str(path),
                    "create",
                    "--pull",
                    "never",
                    "db",
                    limit=60,
                )
            finally:
                self.discover_owned(cleanup=True)
                if self.creation_uncertain:
                    self.assert_no_project_volumes(cleanup=True)
        if not self.container_id or not self.network_id:
            raise VerificationError("Creation did not yield exactly one container and network")
        self.assert_no_project_volumes()
        # Successful command plus validated, recorded container and network.
        self.creation_uncertain = False

    def assert_no_project_volumes(self, *, cleanup=False):
        volumes = self.docker(
            "volume",
            "ls",
            "-q",
            "--filter",
            f"label=com.docker.compose.project={self.project}",
            cleanup=cleanup,
        ).split()
        if volumes:
            raise VerificationError("Unexpected project-labeled Docker volume; refusing migration")

    def start(self):
        self.docker("start", self.container_id)
        deadline = min(time.monotonic() + 60, self.work_end)
        while time.monotonic() < deadline:
            obj = self.inspect(self.container_id)
            assert_owned(obj, resource_id=self.container_id, project=self.project, nonce=self.nonce)
            if obj.get("State", {}).get("Health", {}).get("Status") == "healthy":
                return
            time.sleep(0.25)
        raise VerificationError("Database health deadline expired")

    def verify_runtime(self):
        with runtime_boundary("container inspection"):
            obj = self.inspect(self.container_id)
        with runtime_boundary("container ownership"):
            assert_owned(obj, resource_id=self.container_id, project=self.project, nonce=self.nonce)
        with runtime_boundary("network identity"):
            networks = list(obj.get("NetworkSettings", {}).get("Networks", {}).values())
            if len(networks) != 1 or networks[0].get("NetworkID") != self.network_id:
                raise VerificationError("Unexpected container network identity")
        with runtime_boundary("network address"):
            address = networks[0]["IPAddress"]
        self.env["FYND_TEST_PG_SERVER_ADDR"] = address
        self.env["DOCKER_CONTEXT"] = self.context
        with runtime_boundary("verifier process setup"):
            if "SYSTEMROOT" not in self.env:
                raise RuntimeBoundaryError(
                    "verifier process setup", "powershell_systemroot_missing"
                )
            root = self.env["SYSTEMROOT"]
            if (
                not isinstance(root, str)
                or not root.strip()
                or root != root.strip()
                or any(ord(char) < 32 or char in '<>"|?*' for char in root)
                or not re.match(r"^[A-Za-z]:[\\/]", root)
                or ":" in root[2:]
                or ".." in PureWindowsPath(root).parts
            ):
                raise RuntimeBoundaryError(
                    "verifier process setup", "powershell_systemroot_invalid"
                )
            try:
                powershell = str(
                    Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
                )
            except Exception:
                raise RuntimeBoundaryError(
                    "verifier process setup", "powershell_path_construction_failed"
                ) from None
        self.call(
            [
                powershell,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(ROOT / "scripts" / "verify-test-postgres-runtime.ps1"),
                "-ComposeProject",
                self.project,
                "-ExpectedContainerId",
                self.container_id,
            ],
            limit=60,
        )
        self.env.update(
            {
                "FYND_MIGRATION_TARGET": "test",
                "FYND_MIGRATION_URL": self.env["DATABASE_URL"],
                "FYND_MIGRATION_EXPECTED_HOST": "127.0.0.1",
                "FYND_MIGRATION_EXPECTED_HOST_PORT": self.env["FYND_TEST_PG_HOST_PORT"],
                "FYND_MIGRATION_EXPECTED_DATABASE": "fynd_test",
                "FYND_MIGRATION_EXPECTED_USER": "fynd_test_user",
                "FYND_MIGRATION_EXPECTED_SERVER_ADDR": address,
                "FYND_MIGRATION_EXPECTED_SERVER_PORT": "5432",
                "FYND_TEST_DATABASE_URL": self.env["DATABASE_URL"],
                "FYND_TEST_PG_SERVER_PORT": "5432",
            }
        )

    def migrate(self):
        self.call(
            [sys.executable, "-B", "-m", "app.migration_runner", "upgrade", self.revision],
            cwd=API,
            limit=120,
        )
        result = self.call([sys.executable, "-B", "-m", "app.migration_runner", "current"], cwd=API)
        if not any(
            line.split() and line.split()[0] == self.revision for line in result.splitlines()
        ):
            raise VerificationError("Final migration revision was not confirmed")

    def tests(self):
        self.verify_runtime()
        if self.suite == "browser":
            output = self.call(
                [sys.executable, "-B", "-m", "tests.run_lifecycle_e2e", "--contained-worker"],
                cwd=API,
                limit=900,
            )
            if "FYND_BROWSER_ACCEPTANCE_PASSED" not in output.splitlines():
                raise VerificationError("Browser lifecycle success was not confirmed")
            print("Browser acceptance tests: passed (mock mailbox; no real email)")
            return
        for module in SUITES[self.suite]:
            self.test_module(module)

    def test_module(self, module):
        if module not in ALLOWED_TEST_MODULES:
            raise VerificationError("Unexpected test module")
        output = self.call(
            [sys.executable, "-B", "-m", "pytest", "-v", "-ra", "-p", "no:cacheprovider", module],
            cwd=API,
            limit=600,
        )
        passed = re.search(r"\b([1-9][0-9]*) passed\b", output)
        if not passed or re.search(r"\b[1-9][0-9]* (?:skipped|xfailed|xpassed)\b", output):
            raise VerificationError("Persistence suite did not complete without skips")
        print(f"{module}: {passed.group(1)} passed", flush=True)

    def cleanup(self):
        if not self.creation_attempted:
            return
        if self.process_cleanup_unverified or self.process_lifecycle.uncertain:
            raise VerificationError("Unverified child process prevents database resource cleanup")

        if self.creation_uncertain and not self.creation_observed_after_ambiguity:
            # Compose may have accepted the request before its CLI timed out.
            # Poll only by the unique run/project labels, leaving time to remove
            # any verified resources found during this bounded discovery window.
            discovery_deadline = min(
                time.monotonic() + AMBIGUOUS_CREATE_DISCOVERY_SECONDS,
                self.end - CLEANUP_RESERVE_SECONDS - TERMINATION_GRACE_SECONDS,
            )
            while time.monotonic() < discovery_deadline:
                self.discover_owned(cleanup=True, deadline=discovery_deadline)
                if self.container_id and self.network_id:
                    self.creation_observed_after_ambiguity = True
                time.sleep(min(0.25, max(0, discovery_deadline - time.monotonic())))
        self.discover_owned(cleanup=True)
        persistent_mounts = False
        if self.container_id:
            obj = self.inspect(self.container_id, cleanup=True)
            assert_owned(obj, resource_id=self.container_id, project=self.project, nonce=self.nonce)
            persistent_mounts = any(
                m.get("Type") in {"volume", "bind"} for m in obj.get("Mounts", [])
            )
            self.docker("rm", "-f", self.container_id, cleanup=True)
        if self.network_id:
            obj = self.inspect(self.network_id, network=True, cleanup=True)
            assert_owned(
                obj,
                resource_id=self.network_id,
                project=self.project,
                nonce=self.nonce,
                network=True,
            )
            if obj.get("Containers"):
                raise VerificationError("Network still has attached containers; cleanup refused")
            self.docker("network", "rm", self.network_id, cleanup=True)
        for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
            if self.docker(
                *args, "--filter", f"label=com.docker.compose.project={self.project}", cleanup=True
            ).strip():
                raise VerificationError("Run resources remain; cleanup incomplete")
        if persistent_mounts:
            raise VerificationError(
                "Unexpected persistent storage was preserved; cleanup requires review"
            )
        if self.creation_uncertain and not self.creation_observed_after_ambiguity:
            raise VerificationError("Creation remained ambiguous; manual cleanup may be required")

        # Removal and final project-resource checks completed successfully.
        self.creation_uncertain = False

    def execute(self):
        token = _active_lifecycle.set(self.process_lifecycle)
        try:
            return self._execute()
        finally:
            _active_lifecycle.reset(token)

    def _execute(self):
        failure = None
        source_identity = "runner_sha256=" + runner_source_hash()
        try:
            for stage in ("prepare", "create", "start", "verify_runtime", "migrate", "tests"):
                self.stage = stage
                getattr(self, stage)()
                print(f"PASS: {stage}", flush=True)
        except (RuntimeVerificationError, RuntimeBoundaryError, OutputDrainError) as exc:
            failure = VerificationError(f"Verification failed at {self.stage}; {exc}")
        except ProcessTerminationError as exc:
            failure = VerificationError(
                f"Verification failed at {self.stage}; child termination unverified: {exc}"
            )
            self.process_cleanup_unverified = True
        except CommandTimeoutError as exc:
            failure = VerificationError(f"Verification failed at {self.stage}; {exc}")
        except Exception:
            failure = VerificationError(f"Verification failed at {self.stage}; details suppressed")
        finally:
            if self.process_cleanup_unverified or self.process_lifecycle.uncertain:
                raise VerificationError(
                    f"Cleanup could not be verified; subprocess lifecycle is unresolved; "
                    f"{_resource_identifiers(self)}; {source_identity}; "
                    f"{failure or 'inspect the exact recorded process manually.'}"
                ) from None
            try:
                self.cleanup()
            except CommandTimeoutError as exc:
                raise VerificationError(
                    f"Cleanup could not be verified; verification stage={self.stage}; "
                    f"{_resource_identifiers(self)}; {source_identity}; {exc}"
                ) from None
            except Exception:
                raise VerificationError(
                    f"Cleanup failed; resource removal not confirmed; "
                    f"verification stage={self.stage}; {_resource_identifiers(self)}; "
                    f"{source_identity}. "
                    "Manual cleanup may be required. No unrelated resources were selected."
                ) from None
        if failure:
            cleanup_result = (
                "cleanup completed"
                if self.creation_attempted
                else "cleanup not required; resource creation was not attempted"
            )
            raise VerificationError(
                f"{failure}; {cleanup_result}; {_resource_identifiers(self)}; {source_identity}"
            ) from None
        print(f"PASS: exact disposable project removed: {_resource_identifiers(self)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=900)
    parser.add_argument("--suite", choices=tuple(SUITES), default="persistence")
    args = parser.parse_args()
    try:
        VerificationRun(args.revision, seconds=args.timeout_seconds, suite=args.suite).execute()
    except Exception as exc:
        print(
            str(exc) if isinstance(exc, VerificationError) else "Verification refused",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
