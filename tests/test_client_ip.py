"""Client IP detection behind a reverse proxy (H1: forged X-Forwarded-For must not change the IP).

Model: each trusted proxy appends the address it received the connection from to the
right of X-Forwarded-For, so the client IP is the entry TRUSTED_PROXY_HOPS from the right.
Everything left of that is client-supplied and must be ignored.
"""

from __future__ import annotations

import pathlib

import httpx
import pytest
from starlette.requests import Request

from app.core.config import get_settings
from app.core.rate_limit import client_ip

PEER = "10.0.0.5"  # the direct TCP peer (Render's proxy in production)


def request(*xff_lines: str, peer: str | None = PEER) -> Request:
    headers = [(b"x-forwarded-for", line.encode()) for line in xff_lines]
    scope = {"type": "http", "method": "GET", "path": "/", "headers": headers,
             "client": (peer, 40000) if peer else None, "query_string": b""}
    return Request(scope)


@pytest.fixture
def behind_proxy():
    s = get_settings()
    s.TRUST_PROXY_HEADERS = True
    s.TRUSTED_PROXY_HOPS = 1
    return s


# ====================================================================== unit: resolution rules
@pytest.mark.unit
def test_without_proxy_trust_header_is_ignored():
    get_settings().TRUST_PROXY_HEADERS = False
    assert client_ip(request("203.0.113.7")) == PEER


@pytest.mark.unit
@pytest.mark.parametrize(("lines", "expected"), [
    (("203.0.113.7",), "203.0.113.7"),  # proxy overwrites: only the real client
    (("1.2.3.4, 203.0.113.7",), "203.0.113.7"),  # forged value left of the proxy-appended one
    (("evil, 6.6.6.6, 203.0.113.7",), "203.0.113.7"),  # many forged entries
    (("1.2.3.4", "203.0.113.7"), "203.0.113.7"),  # repeated header lines, in order
    (("2001:db8::1",), "2001:db8::1"),  # IPv6
    ((" 203.0.113.7 ",), "203.0.113.7"),
])
def test_right_most_entry_is_the_client(behind_proxy, lines, expected):
    assert client_ip(request(*lines)) == expected


@pytest.mark.unit
@pytest.mark.parametrize("lines", [(), ("",), (" , ",), ("not-an-ip",), ("1.2.3.4, unknown",), ("203.0.113.7:443",)])
def test_missing_or_malformed_falls_back_to_peer(behind_proxy, lines):
    assert client_ip(request(*lines)) == PEER


@pytest.mark.unit
def test_two_trusted_hops(behind_proxy):
    behind_proxy.TRUSTED_PROXY_HOPS = 2
    # client-forged, real client (added by proxy 1), proxy 1 address (added by proxy 2)
    assert client_ip(request("1.2.3.4, 203.0.113.7, 198.51.100.20")) == "203.0.113.7"
    # Fewer entries than trusted hops: not produced by the proxy chain -> never trusted.
    assert client_ip(request("203.0.113.7")) == PEER


@pytest.mark.unit
def test_no_peer_and_no_header(behind_proxy):
    assert client_ip(request(peer=None)) == "unknown"


@pytest.mark.unit
def test_forged_left_entries_cannot_choose_the_ip(behind_proxy):
    seen = {client_ip(request(f"{i}.{i}.{i}.{i}, 203.0.113.7")) for i in range(1, 50)}
    assert seen == {"203.0.113.7"}


# ====================================================================== end to end: per-IP rate limits
FORGOT = "/api/v1/auth/forgot-password"


async def forgot(client, email: str, xff: str):
    return await client.post(FORGOT, json={"email": email}, headers={"X-Forwarded-For": xff})


async def test_forged_header_cannot_bypass_per_ip_limit(client, supabase, behind_proxy):
    s = behind_proxy
    s.RATE_LIMIT_EMAIL_PER_HOUR = 2
    s.RATE_LIMIT_PASSWORD_RESET_PER_EMAIL_PER_HOUR = 100
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    codes = [(await forgot(client, f"u{i}@example.com", f"9.9.9.{i}, 203.0.113.7")).status_code for i in range(4)]
    assert codes == [200, 200, 429, 429]  # rotating the forged part changes nothing
    assert sum(1 for r in supabase.requests if r.url.path.endswith("/recover")) == 2


async def test_legitimate_clients_keep_separate_limits(client, supabase, behind_proxy):
    s = behind_proxy
    s.RATE_LIMIT_EMAIL_PER_HOUR = 2
    s.RATE_LIMIT_PASSWORD_RESET_PER_EMAIL_PER_HOUR = 100
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    a = [(await forgot(client, f"a{i}@example.com", "203.0.113.7")).status_code for i in range(3)]
    b = [(await forgot(client, f"b{i}@example.com", "198.51.100.9")).status_code for i in range(2)]
    assert a == [200, 200, 429] and b == [200, 200]  # one client's limit never blocks another


async def test_login_limit_uses_resolved_ip(client, supabase, behind_proxy):
    behind_proxy.RATE_LIMIT_AUTH_PER_MINUTE = 2
    supabase.add("POST", "grant_type=password", httpx.Response(400, json={"error_code": "invalid_credentials"}))
    codes = [(await client.post("/api/v1/auth/login", json={"email": "x@example.com", "password": "Wrong1234"},
                                headers={"X-Forwarded-For": f"5.5.5.{i}, 203.0.113.7"})).status_code for i in range(3)]
    assert codes == [401, 401, 429]


# ====================================================================== deployment config
@pytest.mark.unit
def test_dockerfile_does_not_trust_arbitrary_forwarded_headers():
    dockerfile = pathlib.Path("Dockerfile").read_text(encoding="utf-8")
    assert "--forwarded-allow-ips" not in dockerfile and "--proxy-headers" not in dockerfile.replace("--no-proxy-headers", "")
    assert "--no-proxy-headers" in dockerfile
    # The image must not assume a proxy model: X-Forwarded-For trust is a verified deployment setting.
    env_block = dockerfile.split("RUN groupadd")[0]
    assert "TRUST_PROXY_HEADERS" not in env_block and "TRUSTED_PROXY_HOPS" not in env_block


@pytest.mark.unit
def test_default_settings_fail_closed():
    from app.core.config import Settings

    assert Settings.model_fields["TRUST_PROXY_HEADERS"].default is False
