"""Create, verify and remove one disposable project for real lifecycle browser acceptance.

Run with the API virtual environment from the repository root. No existing database
or container is reused. Secrets remain in child process environments and memory.
"""

import base64
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from uuid import uuid4

from sqlalchemy import URL

ROOT = Path(__file__).resolve().parents[3]
API = ROOT / "apps/api"
WEB = ROOT / "apps/web"


def port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    env = os.environ.copy()
    if any(k.startswith("PG") and v for k, v in env.items()):
        raise RuntimeError("Remove ambient PG variables")
    if env.get("DOCKER_HOST"):
        raise RuntimeError("Remove Docker endpoint override")
    env["PYTHON_DOTENV_DISABLED"] = "1"
    project = "fynd-e2e-" + uuid4().hex
    pg_port, api_port, web_port = port(), port(), port()
    if len({pg_port, api_port, web_port}) != 3:
        raise RuntimeError("Port collision before startup")
    password, mailbox_key = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
    url = URL.create(
        "postgresql+psycopg",
        username="fynd_test_user",
        password=password,
        host="127.0.0.1",
        port=pg_port,
        database="fynd_test",
    ).render_as_string(hide_password=False)
    env.update(
        FYND_TEST_PG_HOST_PORT=str(pg_port),
        FYND_TEST_PG_PASSWORD=password,
        FYND_E2E_KEY=mailbox_key,
        FYND_E2E_API_URL=f"http://127.0.0.1:{api_port}",
        FYND_E2E_WEB_URL=f"http://127.0.0.1:{web_port}",
    )
    docker = ["docker", "--context", "desktop-linux"]
    compose = [*docker, "compose", "-p", project, "-f", str(ROOT / "compose.test.yaml")]
    services = []
    started = False
    failures = []

    def run(args, cwd=API, timeout=240, display=True, required=True):
        result = subprocess.run(
            args,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = result.stdout + result.stderr
        for secret in (url, password, mailbox_key):
            output = output.replace(secret, "[redacted]")
        output = re.sub(r"token=[A-Za-z0-9_%.-]+", "token=[redacted]", output)
        if display:
            print("COMMAND", " ".join(map(str, args)), "EXIT", result.returncode, flush=True)
            print(output, flush=True)
        if required and result.returncode:
            raise RuntimeError("Verification command failed; see sanitized output")
        return result

    def wait_http(address, process):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Local server exited before readiness")
            try:
                with urllib.request.urlopen(address, timeout=2) as response:
                    if response.status == 200:
                        return
            except (OSError, TimeoutError):
                time.sleep(0.25)
        raise RuntimeError("Local server readiness timed out")

    try:
        context = json.loads(
            run([*docker, "context", "inspect", "desktop-linux"], display=False).stdout
        )[0]
        if context["Endpoints"]["docker"]["Host"] != "npipe:////./pipe/dockerDesktopLinuxEngine":
            raise RuntimeError("Unexpected Docker endpoint")
        run([*docker, "image", "inspect", "postgres:17.6", "--format", "{{.Id}}"])
        started = True
        run([*compose, "up", "-d", "--pull", "never", "--wait", "--wait-timeout", "60", "db"])
        ids = run(
            [
                *docker,
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"label=com.docker.compose.project={project}",
            ],
            display=False,
        ).stdout.split()
        if len(ids) != 1:
            raise RuntimeError("Expected exactly one project container")
        cid = ids[0]
        info = json.loads(run([*docker, "inspect", cid], display=False).stdout)[0]
        assert info["Id"] == cid
        assert info["Config"]["Labels"]["com.docker.compose.project"] == project
        assert info["Config"]["Labels"]["com.docker.compose.service"] == "db"
        assert info["State"]["Running"] and info["State"]["Health"]["Status"] == "healthy"
        assert info["NetworkSettings"]["Ports"] == {
            "5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(pg_port)}]
        }
        assert not info["Mounts"] and not info["HostConfig"]["Binds"]
        mountinfo = run([*docker, "exec", cid, "cat", "/proc/self/mountinfo"], display=False).stdout
        mounts = [
            line for line in mountinfo.splitlines() if line.split()[4] == "/var/lib/postgresql/data"
        ]
        assert len(mounts) == 1 and mounts[0].split(" - ")[1].split()[0] == "tmpfs"
        networks = info["NetworkSettings"]["Networks"]
        assert len(networks) == 1
        ip = next(iter(networks.values()))["IPAddress"]
        assert ip
        env.update(
            DATABASE_URL=url,
            FYND_TEST_DATABASE_URL=url,
            FYND_TEST_PG_SERVER_ADDR=ip,
            FYND_TEST_PG_SERVER_PORT="5432",
            FYND_MIGRATION_TARGET="test",
            FYND_MIGRATION_URL=url,
            FYND_MIGRATION_EXPECTED_HOST="127.0.0.1",
            FYND_MIGRATION_EXPECTED_HOST_PORT=str(pg_port),
            FYND_MIGRATION_EXPECTED_DATABASE="fynd_test",
            FYND_MIGRATION_EXPECTED_USER="fynd_test_user",
            FYND_MIGRATION_EXPECTED_SERVER_ADDR=ip,
            FYND_MIGRATION_EXPECTED_SERVER_PORT="5432",
            API_BASE_URL=env["FYND_E2E_API_URL"],
            CORS_ORIGINS=env["FYND_E2E_WEB_URL"],
            AUTH_RATE_LIMIT_HMAC_KEY_ID="e2e",
            AUTH_RATE_LIMIT_HMAC_KEY_B64=base64.b64encode(secrets.token_bytes(32)).decode(),
        )
        print(
            f"ISOLATION project={project} container={cid} "
            f"binding=127.0.0.1:{pg_port} ip={ip} tmpfs=verified no-persistent-mounts",
            flush=True,
        )
        run([sys.executable, "-B", "-m", "app.migration_runner", "upgrade", "head"])
        run([sys.executable, "-B", "-m", "app.migration_runner", "current"])
        regression = run(
            [
                sys.executable,
                "-B",
                "-m",
                "pytest",
                "-q",
                "tests/test_competition_change_concurrency.py",
                "tests/test_competition_change_foundation.py",
                "tests/test_review_date_precision.py",
                "tests/test_review_router.py",
                "tests/test_review.py",
                "tests/test_review_service_stage3.py",
                "tests/test_submission_approval.py",
                "tests/test_competitions.py",
                "tests/test_saved_opportunities_api.py",
            ],
            required=False,
            timeout=300,
        )
        if regression.returncode:
            failures.append("backend regression")
        # Direct server processes, no reload/watchers. Access logs are disabled so
        # one-use sign-in tokens cannot be copied into a test artifact.
        api = subprocess.Popen(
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
            cwd=API,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        services.append(api)
        wait_http(env["FYND_E2E_API_URL"] + "/openapi.json", api)
        node = shutil.which("node")
        env["NODE_OPTIONS"] = f'--import "{(WEB / "e2e/no-dotenv.mjs").as_uri()}"'
        build_command = [node, "node_modules/next/dist/bin/next", "build"]
        build = run(build_command, cwd=WEB, timeout=300, required=False)
        if build.returncode and "SecurityFatalError" in build.stderr:
            print(
                "Existing Next security advisory retained; retrying the requested build once.",
                flush=True,
            )
            build = run(build_command, cwd=WEB, timeout=300, required=False)
        if build.returncode:
            raise RuntimeError("Production build failed")
        web = subprocess.Popen(
            [
                node,
                "node_modules/next/dist/bin/next",
                "start",
                "--hostname",
                "127.0.0.1",
                "--port",
                str(web_port),
            ],
            cwd=WEB,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        services.append(web)
        wait_http(env["FYND_E2E_WEB_URL"], web)
        checks = [([node, "node_modules/@playwright/test/cli.js", "test"], WEB)]
        for command, cwd in checks:
            result = run(command, cwd=cwd, required=False, timeout=300)
            if result.returncode:
                failures.append(" ".join(command[:4]))
    finally:
        for process in reversed(services):
            if process.poll() is None:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        capture_output=True,
                        check=False,
                    )
                else:
                    process.terminate()
                process.wait(timeout=20)
        if started:
            run([*compose, "down", "--timeout", "10"])
            for resource in ("container", "network", "volume"):
                remaining = run(
                    [
                        *docker,
                        resource,
                        "ls",
                        "-q",
                        "--filter",
                        f"label=com.docker.compose.project={project}",
                    ],
                    display=False,
                ).stdout.strip()
                if remaining:
                    raise RuntimeError(f"Disposable {resource} cleanup incomplete")
            print(f"CLEANUP VERIFIED {project}: no containers, networks or volumes", flush=True)
    if failures:
        raise RuntimeError("Acceptance checks failed: " + ", ".join(failures))


if __name__ == "__main__":
    main()
