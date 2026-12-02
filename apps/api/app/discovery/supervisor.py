"""Bounded Windows worker supervision. Never opens a database session."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from app.discovery.registry import authorize_source_execution
from app.discovery.windows_job import WindowsJob
from app.discovery.worker_protocol import MAX_RESPONSE_BYTES, parse_response

API_ROOT = Path(__file__).resolve().parents[2]
READY = b"FYND_WORKER_READY\n"
# Isolated Python imports only stdlib until the parent assigns the Windows job and
# opens the gate. No registry/client/third-party import can precede containment.
BOOTSTRAP = '''
import sys
if sys.stdin.buffer.read(1) != b"G":
    raise SystemExit(2)
import site
site.main()
sys.path.insert(0, sys.argv[1])
from app.discovery.worker import main
sys.stderr.buffer.write(b"FYND_WORKER_READY\\n")
sys.stderr.buffer.flush()
raise SystemExit(main())
'''


class WorkerFailure(RuntimeError):
    def __init__(self, category):
        self.category = category
        super().__init__(category)  # Fixed categories only; never child output.


@dataclass(frozen=True)
class WorkerLimits:
    source_seconds: float = 120
    batch_seconds: float = 600
    startup_seconds: float = 15
    termination_seconds: float = 2
    stdout_bytes: int = 8 * 1024 * 1024
    stderr_bytes: int = 64 * 1024

    def __post_init__(self):
        for value in (self.source_seconds, self.batch_seconds, self.startup_seconds,
                      self.termination_seconds):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError("worker durations must be finite and positive")
        if self.startup_seconds > self.source_seconds:
            raise ValueError("startup allowance must fit inside source deadline")
        if any(type(v) is not int or v <= 0 for v in (self.stdout_bytes, self.stderr_bytes)):
            raise ValueError("output caps must be positive integers")


@dataclass(frozen=True)
class WorkerSettings:
    model: str = ""
    base_url: str = "http://127.0.0.1:11434"
    kaggle_api_token: str | None = field(default=None, repr=False)
    limits: WorkerLimits = field(default_factory=WorkerLimits)


def child_environment(settings, home, source_id):
    """Only explicit credentials/configuration; no .env, proxy or Python path inheritance."""
    env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
    env.update({"HOME": str(home), "USERPROFILE": str(home), "TEMP": str(home),
                "TMP": str(home), "KAGGLE_CONFIG_DIR": str(home),
                "OLLAMA_MODEL": settings.model, "OLLAMA_BASE_URL": settings.base_url})
    if source_id == "kaggle" and settings.kaggle_api_token:
        # Only literal API tokens are accepted; the SDK also interprets paths as tokens.
        token = settings.kaggle_api_token
        if any(c.isspace() for c in token) or any(c in token for c in "/\\:"):
            raise ValueError("provide a literal Kaggle API token, not a credential path")
        env["KAGGLE_API_TOKEN"] = token
    return env


def _exchange(command, env, payload, limits, deadline):
    """Internal process runner. Tests use stdlib fixture programs, never live adapters."""
    process = None
    job = WindowsJob()
    buffers = [bytearray(), bytearray()]
    exceeded = threading.Event()
    ready = threading.Event()
    threads = []

    def drain(stream, index, cap):
        try:
            while chunk := stream.read(4096):
                remaining = cap - len(buffers[index])
                buffers[index].extend(chunk[:max(0, remaining)])
                if len(chunk) > remaining:
                    exceeded.set()
                if index == 1 and bytes(buffers[1]).startswith(READY):
                    ready.set()
        except OSError:
            exceeded.set()

    start = time.monotonic()
    try:
        process = subprocess.Popen(
            command, cwd=API_ROOT, env=env, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        job.assign(process.pid)
        for index, (stream, cap) in enumerate(
            ((process.stdout, limits.stdout_bytes), (process.stderr, limits.stderr_bytes))
        ):
            thread = threading.Thread(target=drain, args=(stream, index, cap), daemon=True)
            thread.start()
            threads.append(thread)
        # Small bounded request; writer is supervised too if a child refuses to read.
        def send():
            try:
                pending = memoryview(b"G" + payload)
                while pending:
                    written = process.stdin.write(pending)
                    if not written:
                        break
                    pending = pending[written:]
            except (OSError, ValueError):
                pass
            finally:
                process.stdin.close()

        writer = threading.Thread(target=send, daemon=True)
        writer.start()
        threads.append(writer)
        while True:
            now = time.monotonic()
            if exceeded.is_set():
                raise WorkerFailure("output_limit")
            if now >= deadline or (not ready.is_set() and now >= start + limits.startup_seconds):
                raise WorkerFailure("timeout")
            if process.poll() is not None:
                break
            time.sleep(min(0.01, max(0, deadline - now)))
        # Kill descendants even on normal worker exit before waiting for pipe EOF.
        job.close()
        for thread in threads:
            thread.join(limits.termination_seconds)
        if any(thread.is_alive() for thread in threads):
            raise WorkerFailure("cleanup_failed")
        if exceeded.is_set():
            raise WorkerFailure("output_limit")
        if process.returncode != 0 or not ready.is_set():
            raise WorkerFailure("worker_exit")
        if time.monotonic() >= deadline:
            raise WorkerFailure("timeout")
        return bytes(buffers[0])
    except WorkerFailure:
        raise
    except Exception:
        raise WorkerFailure("worker_exit") from None
    finally:
        cleanup_error = False
        try:
            job.close()
        except OSError:
            cleanup_error = True
        if process is not None:
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=limits.termination_seconds)
            except (OSError, subprocess.TimeoutExpired):
                cleanup_error = True
            for thread in threads:
                thread.join(limits.termination_seconds)
                cleanup_error |= thread.is_alive()
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    cleanup_error = True
        if cleanup_error:
            # Containment/reaping uncertainty is terminal for the enclosing batch.
            raise WorkerFailure("cleanup_failed") from None


def run_worker(source_id, *, trigger="manual", settings=None, batch_deadline=None):
    settings = settings or WorkerSettings()
    start = time.monotonic()
    deadline = min(start + settings.limits.source_seconds,
                   batch_deadline if batch_deadline is not None else float("inf"))
    with tempfile.TemporaryDirectory(prefix="fynd-worker-") as home:
        env = child_environment(settings, Path(home), source_id)
        authorize_source_execution(source_id, trigger=trigger, environ=env)
        request_id = str(uuid4())
        payload = json.dumps({"protocol_version": 1, "request_id": request_id,
                              "source_id": source_id, "trigger": trigger}).encode()
        if time.monotonic() >= deadline:
            raise WorkerFailure("timeout")
        raw = _exchange(
            [str(Path(sys.executable).resolve()), "-I", "-S", "-B", "-c",
             BOOTSTRAP, str(API_ROOT)],
            env, payload, settings.limits, deadline,
        )
        if len(raw) > min(MAX_RESPONSE_BYTES, 7 * 1024 * 1024):
            raise WorkerFailure("output_limit")
        try:
            response = parse_response(raw, expected_request_id=request_id,
                                      expected_source_id=source_id)
        except ValueError:
            raise WorkerFailure("invalid_response") from None
        if time.monotonic() >= deadline:
            raise WorkerFailure("timeout")
        return response
