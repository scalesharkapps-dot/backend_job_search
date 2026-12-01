"""H1 follow-up: https redirects behind a TLS-terminating proxy without trusting X-Forwarded-For.

Most tests run the REAL uvicorn server in-process with the production flags from the
Dockerfile (``--no-proxy-headers``, no server header) and talk to it over a socket, so
uvicorn's own header handling is part of what is tested.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import uvicorn

from app.core.config import get_settings
from app.core.middleware import ForwardedProtoMiddleware
from app.core.rate_limit import limiter

HOST = "api.sharkhire.example"


@pytest.fixture
def behind_proxy():
    s = get_settings()
    s.TRUST_PROXY_HEADERS = True
    s.TRUSTED_PROXY_HOPS = 1
    return s


async def _serve(**config: Any) -> AsyncIterator[str]:
    from app.main import app

    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=0, lifespan="off", log_level="warning", **config))
    task = asyncio.create_task(server.serve())
    for _ in range(500):
        if server.started:
            break
        await asyncio.sleep(0.01)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        await task


@pytest.fixture
async def production_server(supabase) -> AsyncIterator[str]:
    """uvicorn exactly as the Dockerfile runs it (proxy headers off, no server header)."""
    async for url in _serve(proxy_headers=False, server_header=False):
        yield url


async def call(base: str, method: str, path: str, headers: list[tuple[str, str]] | None = None, **kw):
    async with httpx.AsyncClient(base_url=base, follow_redirects=False) as c:
        return await c.request(method, path, headers=[("Host", HOST), *(headers or [])], **kw)


def ip_keys(scope: str) -> set[str]:
    """Client IPs the per-IP limiter recorded for ``scope`` (per-email keys excluded)."""
    prefix = f"{scope}:ip:"
    return {k[len(prefix):] for k in limiter._hits if k.startswith(prefix)}


# ====================================================================== redirects over real uvicorn
@pytest.mark.parametrize(("method", "path", "body"), [
    ("GET", "/api/v1/jobs/filters/", None),
    ("POST", "/api/v1/auth/forgot-password/", {"email": "a@example.com"}),
])
async def test_https_behind_tls_proxy_gives_https_redirect(production_server, behind_proxy, method, path, body):
    r = await call(production_server, method, path, [("X-Forwarded-Proto", "https")], json=body)
    assert r.status_code == 307
    assert r.headers["location"] == f"https://{HOST}{path.rstrip('/')}"


@pytest.mark.parametrize("path", ["/api/v1/jobs/filters/", "/api/v1/auth/forgot-password/"])
async def test_plain_http_stays_http(production_server, behind_proxy, path):
    method = "GET" if "filters" in path else "POST"
    r = await call(production_server, method, path, json=None if method == "GET" else {"email": "a@example.com"})
    assert r.status_code == 307 and r.headers["location"] == f"http://{HOST}{path.rstrip('/')}"


async def test_header_ignored_when_proto_not_trusted(production_server):
    get_settings().TRUST_FORWARDED_PROTO = False
    r = await call(production_server, "GET", "/api/v1/jobs/filters/", [("X-Forwarded-Proto", "https")])
    assert r.headers["location"] == f"http://{HOST}/api/v1/jobs/filters"


async def test_https_redirect_with_fail_closed_ip_default(production_server):
    """The image default (no X-Forwarded-For trust) still gives https redirects behind a TLS proxy."""
    assert get_settings().TRUST_PROXY_HEADERS is False
    r = await call(production_server, "GET", "/api/v1/jobs/filters/", [("X-Forwarded-Proto", "https")])
    assert r.headers["location"] == f"https://{HOST}/api/v1/jobs/filters"


@pytest.mark.parametrize(("headers", "scheme"), [
    ([("X-Forwarded-Proto", "HTTPS")], "https"),  # case-insensitive
    ([("X-Forwarded-Proto", "http, https")], "https"),  # right-most (proxy side) wins
    ([("X-Forwarded-Proto", "https, http")], "http"),
    ([("X-Forwarded-Proto", "http"), ("X-Forwarded-Proto", "https")], "https"),  # repeated lines, in order
    ([("X-Forwarded-Proto", "https, javascript")], "http"),  # malformed right-most: unchanged, no fallback
    ([("X-Forwarded-Proto", "")], "http"),
    ([("X-Forwarded-Proto", "ftp")], "http"),
    ([("X-Forwarded-Proto", "https://evil.example")], "http"),
])
async def test_malformed_and_duplicated_proto_fail_safe(production_server, behind_proxy, headers, scheme):
    r = await call(production_server, "GET", "/api/v1/jobs/filters/", headers)
    assert r.headers["location"] == f"{scheme}://{HOST}/api/v1/jobs/filters"


async def test_non_redirect_requests_unaffected(production_server, behind_proxy):
    r = await call(production_server, "GET", "/api/v1/jobs/filters", [("X-Forwarded-Proto", "https")])
    assert r.status_code == 200 and r.json()["success"] is True
    assert "server" not in {k.lower() for k in r.headers}  # --no-server-header honoured


# ====================================================================== client IP stays independent (real uvicorn)
FORGOT = "/api/v1/auth/forgot-password"


async def forgot(base: str, headers: list[tuple[str, str]], email: str = "a@example.com"):
    return await call(base, "POST", FORGOT, headers, json={"email": email})


async def test_uvicorn_does_not_take_client_ip_from_forwarded_for(production_server, supabase):
    get_settings().TRUST_PROXY_HEADERS = False  # app does not trust the header either
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    await forgot(production_server, [("X-Forwarded-For", "6.6.6.6"), ("X-Forwarded-Proto", "https")])
    assert ip_keys("auth_forgot_password") == {"127.0.0.1"}  # the real socket peer, not the header


async def test_proto_handling_never_changes_client_ip(production_server, behind_proxy, supabase):
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    for proto in ("https", "http", "garbage", None):
        headers = [("X-Forwarded-For", "6.6.6.6, 203.0.113.7")]
        if proto is not None:
            headers.append(("X-Forwarded-Proto", proto))
        await forgot(production_server, headers, email=f"{proto}@example.com")
    assert ip_keys("auth_forgot_password") == {"203.0.113.7"}


@pytest.mark.parametrize(("xff", "expected"), [
    (None, "127.0.0.1"),  # missing: real socket peer
    ("not-an-ip", "127.0.0.1"),  # malformed: peer, never the header
    ("6.6.6.6, unknown", "127.0.0.1"),
    ("1.1.1.1, 2.2.2.2, 203.0.113.7", "203.0.113.7"),  # forged entries ignored
])
async def test_forwarded_for_resolution_over_real_uvicorn(production_server, behind_proxy, supabase, xff, expected):
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    headers = [("X-Forwarded-Proto", "https")] + ([("X-Forwarded-For", xff)] if xff else [])
    await forgot(production_server, headers)
    assert ip_keys("auth_forgot_password") == {expected}


async def test_rotating_forged_values_cannot_bypass_limit(production_server, behind_proxy, supabase):
    behind_proxy.RATE_LIMIT_EMAIL_PER_HOUR = 2
    behind_proxy.RATE_LIMIT_PASSWORD_RESET_PER_EMAIL_PER_HOUR = 100
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    codes = [(await forgot(production_server, [("X-Forwarded-For", f"9.9.9.{i}, 203.0.113.7"),
                                               ("X-Forwarded-Proto", "https")], email=f"r{i}@example.com")).status_code
             for i in range(4)]
    assert codes == [200, 200, 429, 429]
    other = await forgot(production_server, [("X-Forwarded-For", "198.51.100.9")], email="other@example.com")
    assert other.status_code == 200  # a different real client has its own bucket


async def test_old_uvicorn_config_was_spoofable(supabase):
    """Documents the original H1 flaw: trusting all proxies lets the client choose its IP."""
    get_settings().TRUST_PROXY_HEADERS = False
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    async for base in _serve(proxy_headers=True, forwarded_allow_ips="*"):
        await forgot(base, [("X-Forwarded-For", "6.6.6.6, 203.0.113.7")])
    assert ip_keys("auth_forgot_password") == {"6.6.6.6"}


# ====================================================================== middleware unit checks
@pytest.mark.unit
async def test_middleware_never_touches_client_or_other_scopes(behind_proxy):
    seen: list[dict[str, Any]] = []

    async def inner(scope, receive, send):
        seen.append(scope)

    mw = ForwardedProtoMiddleware(inner)
    http_scope = {"type": "http", "scheme": "http", "client": ("10.0.0.5", 1234),
                  "headers": [(b"x-forwarded-proto", b"https"), (b"x-forwarded-for", b"6.6.6.6")]}
    await mw(http_scope, None, None)
    await mw({"type": "lifespan"}, None, None)
    assert seen[0]["scheme"] == "https" and seen[0]["client"] == ("10.0.0.5", 1234)
    assert http_scope["scheme"] == "http"  # original scope not mutated
    assert seen[1] == {"type": "lifespan"}
