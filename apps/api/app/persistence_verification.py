"""Explicit, bounded disposable PostgreSQL persistence verification.

Nothing runs on import. CLI requires --execute and an exact reviewed revision.
No production application modules or dotenv files are imported here.
"""

from __future__ import annotations

import argparse
import errno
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
from pathlib import Path

from app.postgres_test_safety import reject_ambient_pg

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / "apps" / "api"
RUN_LABEL = "fynd.persistence-verification"
MODULE = "tests/test_discovery_persistence.py"


class VerificationError(RuntimeError):
    pass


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
    def __init__(self, overshoot_seconds):
        self.overshoot_seconds = max(0.0, overshoot_seconds)
        super().__init__(
            f"Child deadline exceeded; termination verified; "
            f"deadline overshoot={self.overshoot_seconds:.3f}s"
        )


def wait_for_process_group_empty(process_group_id, timeout):
    """Wait until POSIX confirms the isolated process group no longer exists.

    A successful SIGKILL request is not proof of exit. EPERM means the group
    still exists but is not signalable; unsupported/error states fail closed.
    """
    if not hasattr(os, "killpg"):
        raise ProcessTerminationError("Process-group emptiness cannot be verified on this platform")
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.killpg(process_group_id, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass
        except OSError as exc:
            if exc.errno == errno.ESRCH:
                return
            if exc.errno != errno.EPERM:
                raise ProcessTerminationError(
                    "Process-group emptiness check failed; cleanup prohibited"
                ) from None
        if time.monotonic() >= deadline:
            raise ProcessTerminationError("Process group remained active; cleanup prohibited")
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))


def terminate_child(process, job=None, *, windows=None, taskkill_runner=subprocess.run) -> None:
    """Attempt termination and independently prove the complete worker tree exited.

    On Windows, taskkill is only a fallback attempt: cleanup requires a Job
    Object reporting zero active processes. On POSIX, cleanup requires the OS
    to report the isolated process group absent after the launcher is reaped.
    If either proof is unavailable, callers must withhold database cleanup.
    """
    windows = os.name == "nt" if windows is None else windows
    job_drained = False
    process_group_empty = False
    termination_errors = []

    if windows:
        if job is not None:
            try:
                job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
                job_drained = True
            except Exception:
                termination_errors.append("job termination/reap failed")
        try:
            killer = taskkill_runner(
                [
                    str(
                        Path(os.environ.get("SystemRoot", "C:\\Windows"))
                        / "System32"
                        / "taskkill.exe"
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
        except Exception:
            termination_errors.append("taskkill attempt failed")
        if job is not None and not job_drained:
            try:
                job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
                job_drained = True
            except Exception:
                termination_errors.append("job termination/reap retry failed")
        if job is None:
            termination_errors.append("Windows Job Object unavailable")
    else:
        try:
            import signal

            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            # The independent emptiness probe below will confirm this.
            pass
        except Exception:
            termination_errors.append("process-group termination failed")

    reaped = False
    try:
        process.communicate(timeout=CHILD_REAP_TIMEOUT_SECONDS)
        reaped = process.poll() is not None
    except Exception:
        termination_errors.append("child reaping failed")

    if windows:
        tree_termination_confirmed = job_drained
        if job is not None:
            try:
                job.close()
            except Exception:
                termination_errors.append("job handle close failed")
    else:
        try:
            wait_for_process_group_empty(process.pid, PROCESS_GROUP_REAP_TIMEOUT_SECONDS)
            process_group_empty = True
        except ProcessTerminationError as exc:
            termination_errors.append(str(exc))
        tree_termination_confirmed = process_group_empty

    if not tree_termination_confirmed or not reaped:
        details = ", ".join(termination_errors) or "termination was not confirmed"
        raise ProcessTerminationError(
            f"Child process tree termination/reaping unverified for launcher PID {process.pid} "
            f"({details}); cleanup prohibited"
        ) from None


def run_command(args, *, env, cwd, timeout):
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
    if os.name == "nt":
        from app.discovery.windows_job import WindowsJob

        job = WindowsJob()
        # Gate the launcher on stdin until job assignment; no command can start
        # early and create descendants outside the job.
        gate = "import sys,subprocess; sys.stdin.read(1); sys.exit(subprocess.call(sys.argv[1:]))"
        args = [sys.executable, "-I", "-B", "-c", gate, *args]
    try:
        process = subprocess.Popen(
            args,
            env=env,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.PIPE,
            text=True,
            start_new_session=os.name != "nt",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if job:
            job.assign(process.pid)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        stdout, _ = process.communicate(input="G", timeout=remaining)
    except subprocess.TimeoutExpired:
        if process is not None:
            try:
                terminate_child(process, job)
            except ProcessTerminationError as exc:
                overshoot = max(0.0, time.monotonic() - deadline)
                raise ProcessTerminationError(
                    f"{exc}; deadline overshoot={overshoot:.3f}s"
                ) from None
        raise CommandTimeoutError(time.monotonic() - deadline) from None
    except ProcessTerminationError:
        raise
    except Exception:
        if process is not None:
            terminate_child(process, job)
        elif job is not None:
            try:
                job.close()
            except Exception:
                raise ProcessTerminationError(
                    "Child launcher was not created but Job Object cleanup is unverified"
                ) from None
        raise VerificationError("Child execution failed; details suppressed") from None
    if job:
        try:
            job.terminate_and_wait(CHILD_REAP_TIMEOUT_SECONDS)
            job.close()
        except Exception:
            # A failed normal close may leave descendants alive. Use both
            # termination paths; refuse cleanup if neither can be verified.
            terminate_child(process, job)
            raise VerificationError(
                "Child completed but containment cleanup failed; descendants terminated"
            ) from None
    if process.returncode:
        raise VerificationError(
            f"Child command failed (exit {process.returncode}); output suppressed"
        )
    return stdout


def controlled_environment(original):
    reject_ambient_pg(original)
    if original.get("DOCKER_HOST"):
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
    env = {key: value for key, value in original.items() if key.upper() in names}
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
    def __init__(self, revision, *, seconds=900, env=None, command=run_command):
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
        self.end = time.monotonic() + seconds
        self.work_end = self.end - 60  # Reserve cleanup and ambiguous-create discovery time.
        self.stage = "configuration"

    def call(self, args, *, cleanup=False, limit=30, cwd=ROOT, deadline=None):
        if deadline is None:
            deadline = self.end if cleanup else self.work_end
        return self.command(
            args, env=self.env, cwd=cwd, timeout=min(limit, deadline - time.monotonic())
        )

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

    def prepare(self):
        # Resolve only script metadata: no env.py, application import or connection.
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        config = Config(str(API / "alembic.ini"))
        config.set_main_option("script_location", str(API / "migrations"))
        known = {r.revision for r in ScriptDirectory.from_config(config).walk_revisions()}
        if self.revision not in known:
            raise VerificationError("Supply an exact reviewed migration revision")
        self.context = self.docker("context", "show").strip()
        info = json.loads(self.docker("context", "inspect", self.context))
        if len(info) != 1 or info[0]["Endpoints"]["docker"]["Host"] not in {
            "npipe:////./pipe/docker_engine",
            "npipe:////./pipe/dockerDesktopLinuxEngine",
        }:
            raise VerificationError(
                "This Windows runner requires a local Docker named-pipe context"
            )
        self.discover_owned()
        # Also reject any preexisting resource with this project, regardless of run label.
        for args in (("ps", "-aq"), ("network", "ls", "-q"), ("volume", "ls", "-q")):
            if self.docker(
                *args, "--filter", f"label=com.docker.compose.project={self.project}"
            ).strip():
                raise VerificationError("Project containers, networks or volumes already exist")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        # Port is released before Docker binds. A collision must fail startup, never retry/reuse.
        password = secrets.token_urlsafe(48)
        self.env.update(FYND_TEST_PG_HOST_PORT=str(port), FYND_TEST_PG_PASSWORD=password)
        self.env["DATABASE_URL"] = (
            f"postgresql+psycopg://fynd_test_user:{password}@127.0.0.1:{port}/fynd_test"
        )

    def create(self):
        override = {
            "services": {"db": {"labels": {RUN_LABEL: self.nonce}}},
            "networks": {"default": {"labels": {RUN_LABEL: self.nonce}}},
        }
        # Contains labels only, never credentials. No repository file is written.
        with tempfile.TemporaryDirectory(prefix="fynd-compose-") as directory:
            path = Path(directory) / "ownership.json"
            path.write_text(json.dumps(override), encoding="utf-8")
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
            except Exception:
                self.creation_uncertain = True
                raise
            finally:
                self.discover_owned(cleanup=True)
                if self.creation_uncertain:
                    self.assert_no_project_volumes(cleanup=True)
        if not self.container_id or not self.network_id:
            raise VerificationError("Creation did not yield exactly one container and network")
        self.assert_no_project_volumes()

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
        obj = self.inspect(self.container_id)
        assert_owned(obj, resource_id=self.container_id, project=self.project, nonce=self.nonce)
        networks = list(obj.get("NetworkSettings", {}).get("Networks", {}).values())
        if len(networks) != 1 or networks[0].get("NetworkID") != self.network_id:
            raise VerificationError("Unexpected container network identity")
        address = networks[0]["IPAddress"]
        self.env["FYND_TEST_PG_SERVER_ADDR"] = address
        self.env["DOCKER_CONTEXT"] = self.context
        powershell = str(
            Path(self.env["SystemRoot"])
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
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
        output = self.call(
            [sys.executable, "-B", "-m", "pytest", "-q", "-ra", "-p", "no:cacheprovider", MODULE],
            cwd=API,
            limit=600,
        )
        passed = re.search(r"\b([1-9][0-9]*) passed\b", output)
        if not passed or re.search(r"\b[1-9][0-9]* (?:skipped|xfailed|xpassed)\b", output):
            raise VerificationError("Persistence suite did not complete without skips")
        print(f"Persistence tests: {passed.group(1)} passed")

    def cleanup(self):
        if not self.creation_attempted:
            return
        if self.process_cleanup_unverified:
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
            raise VerificationError(
                "Creation remained ambiguous; no owned resources were conclusively discovered"
            )

    def execute(self):
        failure = None
        try:
            for stage in ("prepare", "create", "start", "verify_runtime", "migrate", "tests"):
                self.stage = stage
                getattr(self, stage)()
                print(f"PASS: {stage}", flush=True)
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
            if self.process_cleanup_unverified:
                raise VerificationError(
                    f"Cleanup withheld for project {self.project}: child process termination "
                    f"is unverified. {failure or 'Inspect the exact recorded process manually.'}"
                ) from None
            try:
                self.cleanup()
            except CommandTimeoutError as exc:
                raise VerificationError(
                    f"Cleanup incomplete/unverified for project {self.project}; "
                    f"container={self.container_id}; network={self.network_id}; "
                    f"verification stage={self.stage}; {exc}"
                ) from None
            except Exception:
                raise VerificationError(
                    f"Cleanup incomplete/unverified for project {self.project}; "
                    f"container={self.container_id}; network={self.network_id}; "
                    f"verification stage={self.stage}. No unrelated resources were selected."
                ) from None
        if failure:
            raise failure from None
        print(f"PASS: exact disposable project removed: {self.project}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=900)
    args = parser.parse_args()
    try:
        VerificationRun(args.revision, seconds=args.timeout_seconds).execute()
    except Exception as exc:
        print(
            str(exc) if isinstance(exc, VerificationError) else "Verification refused",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
