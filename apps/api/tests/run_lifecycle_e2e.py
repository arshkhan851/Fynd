"""Scoped browser worker; infrastructure belongs exclusively to VerificationRun.

Invoke the public runner with --suite browser and an explicit reviewed revision.
The worker and all servers inherit the runner's non-breakaway Windows Job Object.
Only the outer runner verifies descendant exit and removes database resources.
"""

import base64
import ctypes
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / "apps/api"
WEB = ROOT / "apps/web"
stage = "identity"


def require_containment():
    if os.name != "nt" or sys.argv[1:] != ["--contained-worker"]:
        raise RuntimeError("Use the guarded browser suite")
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.GetCurrentProcess.restype = wintypes.HANDLE
    api.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    api.IsProcessInJob.restype = wintypes.BOOL
    assigned = wintypes.BOOL()
    if (
        not api.IsProcessInJob(api.GetCurrentProcess(), None, ctypes.byref(assigned))
        or not assigned.value
    ):
        raise RuntimeError("Browser worker requires job containment")
    if os.environ.get("PYTHON_DOTENV_DISABLED") != "1":
        raise RuntimeError("Dotenv must be disabled")


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def wait_http(address, process):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("Test server exited")
        try:
            with urllib.request.urlopen(address, timeout=2) as response:
                if response.status == 200:
                    return
        except (OSError, TimeoutError):
            time.sleep(0.25)
    raise RuntimeError("Test server readiness timed out")


def browser_commands(node, api_port, web_port):
    return (
        [
            sys.executable,
            "-B",
            "-m",
            "uvicorn",
            "tests.e2e_app:create_app",
            "--factory",
            "--host",
            "127.0.0.1",
            "--port",
            str(api_port),
            "--no-access-log",
        ],
        [node, "node_modules/next/dist/bin/next", "build"],
        [
            node,
            "node_modules/next/dist/bin/next",
            "start",
            "--hostname",
            "127.0.0.1",
            "--port",
            str(web_port),
        ],
        [node, "node_modules/@playwright/test/cli.js", "test"],
    )


def main():
    global stage
    require_containment()
    # Independently revalidate the inherited target before any server or fixture writes.
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool

    from app.migration_safety import validate_configuration, verify_identity
    from app.postgres_test_safety import test_connect_args

    target = validate_configuration(os.environ)
    if os.environ.get("FYND_MIGRATION_TARGET") != "test":
        raise RuntimeError("Test target required")
    engine = create_engine(
        target.url, poolclass=NullPool, hide_parameters=True, connect_args=test_connect_args()
    )
    try:
        with engine.connect() as connection:
            verify_identity(connection, target)
    finally:
        engine.dispose()
    env = os.environ.copy()
    api_port, web_port = port(), port()
    if len({api_port, web_port, int(env["FYND_TEST_PG_HOST_PORT"])}) != 3:
        raise RuntimeError("Port collision")
    env.update(
        FYND_TEST_DATABASE_URL=env["DATABASE_URL"],
        FYND_E2E_KEY=secrets.token_urlsafe(40),
        FYND_E2E_API_URL=f"http://127.0.0.1:{api_port}",
        FYND_E2E_WEB_URL=f"http://127.0.0.1:{web_port}",
        API_BASE_URL=f"http://127.0.0.1:{api_port}",
        CORS_ORIGINS=f"http://127.0.0.1:{web_port}",
        AUTH_RATE_LIMIT_HMAC_KEY_ID="e2e",
        AUTH_RATE_LIMIT_HMAC_KEY_B64=base64.b64encode(secrets.token_bytes(32)).decode(),
        NODE_OPTIONS=f'--import "{(WEB / "e2e/no-dotenv.mjs").as_uri()}"',
    )
    node = shutil.which("node")
    if not node:
        raise RuntimeError("Node prerequisite missing")
    api_cmd, build_cmd, web_cmd, test_cmd = browser_commands(node, api_port, web_port)
    # All descendants remain in the outer job even if startup fails or this worker
    # is interrupted. The outer runner kills/verifies that job before DB cleanup.
    stage = "api_start"
    api = subprocess.Popen(
        api_cmd, cwd=API, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    wait_http(env["FYND_E2E_API_URL"] + "/openapi.json", api)
    stage = "build"
    subprocess.run(
        build_cmd,
        cwd=WEB,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=300,
        check=True,
    )
    stage = "web_start"
    web = subprocess.Popen(
        web_cmd, cwd=WEB, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    wait_http(env["FYND_E2E_WEB_URL"], web)
    stage = "playwright"
    # Keep NODE_OPTIONS on Next build/start; Node 24's Playwright worker crashes on preload.
    playwright_env = {key: value for key, value in env.items() if key != "NODE_OPTIONS"}
    result = subprocess.run(
        [*test_cmd, "--reporter=json"],
        cwd=WEB,
        env=playwright_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=360,
        check=False,
    )
    report = json.loads(result.stdout)
    stats = report["stats"]
    if result.returncode or stats["unexpected"] or stats["skipped"] or stats["flaky"]:
        raise RuntimeError("Browser tests did not all pass")
    expected = stats.get("expected")
    if not isinstance(expected, int) or expected < 1:
        raise RuntimeError("Browser test discovery returned no tests")
    print(f"FYND_BROWSER_TESTS:{expected}_passed", flush=True)
    print("FYND_BROWSER_ACCEPTANCE_PASSED", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print(f"FYND_BROWSER_FAILED:{stage}", file=sys.stderr)
        raise SystemExit(1) from None
