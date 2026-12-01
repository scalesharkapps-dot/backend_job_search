"""H1: the production server command with two worker processes.

The uvicorn command line is read from the Dockerfile ``CMD`` (so flag changes there are tested),
with only ``--host`` replaced by 127.0.0.1 and ``${PORT}`` / ``${WEB_CONCURRENCY}`` filled in
(WEB_CONCURRENCY=2 as in the image). ``app.preflight`` runs first, as in the container.
It runs in subprocesses with the test environment (no real credentials, no external calls).

Rate-limit counters are process-local, so with N workers the effective per-IP limit is up to
N x the configured value. These tests pin that bound and check it cannot be exceeded by forging.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
WORKERS = 2
LIMIT = 3
RESET = "/api/v1/auth/reset-password"
BODY = {"access_token": "x" * 30, "new_password": "Abcdefg12"}


def dockerfile_server_args(port: int) -> list[str]:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    cmd = json.loads(re.search(r"^CMD (\[.*\])$", text, re.M).group(1))
    assert cmd[:2] == ["sh", "-c"]
    preflight, server = cmd[2].split(" && exec ")
    assert preflight == "python -m app.preflight"
    args = shlex.split(server.replace("${PORT}", str(port)).replace("${WEB_CONCURRENCY}", str(WORKERS)))
    assert args[0] == "uvicorn"
    args[args.index("--host") + 1] = "127.0.0.1"
    return args[1:]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def stop(proc: subprocess.Popen) -> None:
    if sys.platform == "win32":  # terminate the whole tree (supervisor + workers)
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)  # noqa: S603, S607
    else:
        os.killpg(proc.pid, signal.SIGTERM)
    proc.wait(timeout=30)


def start(extra_env: dict[str, str]) -> Iterator[tuple[str, Path]]:
    port = free_port()
    env = {**os.environ, "WEB_CONCURRENCY": str(WORKERS), "PORT": str(port), "LOG_LEVEL": "INFO",
           "RATE_LIMIT_AUTH_PER_MINUTE": str(LIMIT), "PYTHONPATH": str(ROOT), **extra_env}
    if "TRUST_PROXY_HEADERS" not in extra_env:
        env.pop("TRUST_PROXY_HEADERS", None)  # the image default, not an inherited value
    preflight = subprocess.run([sys.executable, "-m", "app.preflight"], cwd=ROOT, env=env,  # noqa: S603
                               capture_output=True, text=True, timeout=60, check=False)
    assert preflight.returncode == 0, preflight.stderr
    args = dockerfile_server_args(port)
    log = ROOT / f".pytest-uvicorn-{port}.log"
    with log.open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(  # noqa: S603 - fixed interpreter; args from the repo's own Dockerfile
            [sys.executable, "-m", "uvicorn", *args], cwd=ROOT, env=env,
                                stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=sys.platform != "win32")
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if log.read_text(encoding="utf-8", errors="replace").count("Application startup complete") >= WORKERS:
                break
            assert proc.poll() is None, log.read_text(encoding="utf-8", errors="replace")
            time.sleep(0.2)
        else:
            pytest.fail("workers did not start:\n" + log.read_text(encoding="utf-8", errors="replace"))
        yield base, log
    finally:
        stop(proc)
        log.unlink(missing_ok=True)


@pytest.fixture(scope="module")
def default_server() -> Iterator[tuple[str, Path]]:
    """Exactly the image defaults: TRUST_PROXY_HEADERS unset (false)."""
    yield from start({})


@pytest.fixture(scope="module")
def trusting_server() -> Iterator[tuple[str, Path]]:
    """Deployment that enabled X-Forwarded-For trust with one appending hop."""
    yield from start({"TRUST_PROXY_HEADERS": "true", "TRUSTED_PROXY_HOPS": "1"})


def post(base: str, local_address: str, headers: dict[str, str] | None = None) -> int:
    # A fresh connection per request so the OS can hand it to either worker.
    with httpx.Client(base_url=base, transport=httpx.HTTPTransport(local_address=local_address)) as c:
        return c.post(RESET, json=BODY, headers={"Connection": "close", **(headers or {})}).status_code


def worker_pids(log: Path) -> set[str]:
    return set(re.findall(r"Started server process \[(\d+)\]", log.read_text(encoding="utf-8", errors="replace")))


def bound(log: Path) -> int:
    """Max requests per IP per window: counters are per process, and a restarted worker starts empty
    (uvicorn's supervisor restarts workers that fail its health check, e.g. under heavy load)."""
    return len(worker_pids(log)) * LIMIT


def test_two_worker_processes_serve(default_server):
    _, log = default_server
    assert len(worker_pids(log)) >= WORKERS


def test_default_image_forging_cannot_exceed_worker_bound(default_server):
    base, log = default_server
    codes = [post(base, "127.0.0.2", {"X-Forwarded-For": f"9.9.{i}.{i}"}) for i in range(5 * WORKERS * LIMIT)]
    assert LIMIT <= codes.count(401) <= bound(log), codes  # forging never opens new buckets
    # A different real socket client is not affected by the exhausted bucket.
    assert post(base, "127.0.0.3") == 401


def test_trusting_one_hop_rotation_cannot_exceed_worker_bound(trusting_server):
    base, log = trusting_server
    codes = [post(base, "127.0.0.1", {"X-Forwarded-For": f"9.9.{i}.{i}, 203.0.113.7"})
             for i in range(5 * WORKERS * LIMIT)]
    assert LIMIT <= codes.count(401) <= bound(log), codes
    assert post(base, "127.0.0.1", {"X-Forwarded-For": "1.2.3.4, 198.51.100.9"}) == 401  # other real client


def test_trusting_one_hop_pass_through_is_forgeable_across_workers(trusting_server):
    """Detects the known limitation: if the proxy passes the client's header through, every request passes."""
    base, _ = trusting_server
    codes = [post(base, "127.0.0.1", {"X-Forwarded-For": f"8.8.{i}.{i}"}) for i in range(5 * WORKERS * LIMIT)]
    assert codes.count(429) == 0


@pytest.mark.parametrize("server", ["default_server", "trusting_server"])
def test_https_redirect_with_production_flags(server, request):
    base, _ = request.getfixturevalue(server)
    with httpx.Client(base_url=base) as c:
        r = c.get("/api/v1/jobs/filters/", headers={"Host": "api.example.test", "X-Forwarded-Proto": "https"})
        plain = c.get("/api/v1/jobs/filters/", headers={"Host": "api.example.test"})
    assert r.status_code == 307 and r.headers["location"] == "https://api.example.test/api/v1/jobs/filters"
    assert plain.headers["location"] == "http://api.example.test/api/v1/jobs/filters"
    assert "server" not in {k.lower() for k in r.headers}
