"""H1: client-IP resolution under every simulated reverse-proxy behaviour (real uvicorn, real sockets).

The server runs in-process with the Dockerfile's uvicorn flags (``--no-proxy-headers``, no server
header). The TCP peer (127.0.0.1) plays the last proxy; each mode builds the ``X-Forwarded-For``
that proxy would deliver. These tests verify the APPLICATION's behaviour for each proxy model.
They say nothing about which model the production platform actually uses: that must be verified
on the deployment (``GET /api/v1/admin/proxy-diagnostics``, docs/PRODUCTION_DEPLOYMENT.md §10).

Outcomes:
* ``per-client``: each real client gets its own bucket and forged values change nothing (secure).
* ``shared``: everyone gets the same non-client bucket (fails closed: not forgeable, but one client
  can exhaust the limit for all).
* ``forgeable``: the client chooses its bucket by rotating forged values (vulnerable).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import httpx
import pytest

from app.core.config import get_settings
from app.core.rate_limit import limiter
from app.models.user import UserRole
from tests.test_forwarded_proto import _serve

RESET = "/api/v1/auth/reset-password"
BODY = {"access_token": "x" * 30, "new_password": "Abcdefg12"}  # rejected locally: no upstream call
A, B, ATTACKER = "203.0.113.10", "198.51.100.20", "192.0.2.66"  # real (proxy-observed) client IPs
EDGE = "104.16.1.1"  # address appended by a second proxy hop
FORGED = [["9.9.9.1"], ["9.9.9.2"], ["9.9.9.3"], ["1.1.1.1", "2.2.2.2"], ["not-an-ip"], ["::1"], [", ,"]]


def proxy_headers(mode: str, real: str, client_xff: list[str]) -> list[tuple[str, str]]:
    """X-Forwarded-For as delivered to the app by a proxy behaving like ``mode``."""
    sent = ", ".join(client_xff)  # what the client put in its own request

    def with_client(tail: str) -> str:
        return f"{sent}, {tail}" if sent else tail

    return {
        "append": [("X-Forwarded-For", with_client(real))],
        "append-new-line": [*([("X-Forwarded-For", sent)] if sent else []), ("X-Forwarded-For", real)],
        "overwrite": [("X-Forwarded-For", real)],
        "pass-through": [("X-Forwarded-For", sent)] if sent else [],
        "set-if-absent": [("X-Forwarded-For", sent or real)],
        "no-header": [],
        "two-hops-append": [("X-Forwarded-For", with_client(f"{real}, {EDGE}"))],
        "append-with-port": [("X-Forwarded-For", with_client(f"{real}:51234"))],
        "append-bracketed-ipv6": [("X-Forwarded-For", with_client(f"[2001:db8::{real.rsplit('.', 1)[1]}]"))],
    }[mode]


@pytest.fixture
async def server(supabase) -> AsyncIterator[str]:
    async for url in _serve(proxy_headers=False, server_header=False):
        yield url


async def resolved_ip(base: str, headers: list[tuple[str, str]], local_address: str | None = None) -> str:
    """The client IP the per-IP limiter recorded for one request."""
    limiter.reset()
    transport = httpx.AsyncHTTPTransport(local_address=local_address) if local_address else None
    async with httpx.AsyncClient(base_url=base, transport=transport) as c:
        r = await c.post(RESET, headers=headers, json=BODY)
    assert r.status_code == 401, r.text
    prefix = "auth_reset_password:ip:"
    keys = [k[len(prefix):] for k in limiter._hits if k.startswith(prefix)]
    assert len(keys) == 1, keys
    return keys[0]


async def classify(base: str, mode: str) -> str:
    a = await resolved_ip(base, proxy_headers(mode, A, []))
    b = await resolved_ip(base, proxy_headers(mode, B, []))
    attacker = {await resolved_ip(base, proxy_headers(mode, ATTACKER, forged)) for forged in FORGED}
    if len(attacker) > 1:
        return "forgeable"
    if (a, b, attacker) == (A, B, {ATTACKER}):
        return "per-client"
    if a == b and attacker == {a}:
        return "shared"
    return f"unexpected a={a} b={b} attacker={sorted(attacker)}"


# One appending proxy (TRUSTED_PROXY_HOPS=1) and the other proxy models.
EXPECTED_HOPS_1 = {
    "append": "per-client",
    "append-new-line": "per-client",
    "overwrite": "per-client",
    "pass-through": "forgeable",  # KNOWN LIMITATION: undetectable by the application
    "set-if-absent": "forgeable",  # KNOWN LIMITATION: undetectable by the application
    "no-header": "shared",
    "two-hops-append": "shared",  # hop count too low: fails closed
    "append-with-port": "shared",  # proxy adds a non-IP token: fails closed
    "append-bracketed-ipv6": "shared",
}


@pytest.mark.parametrize(("mode", "expected"), sorted(EXPECTED_HOPS_1.items()))
async def test_trusting_one_hop(server, mode, expected):
    s = get_settings()
    s.TRUST_PROXY_HEADERS, s.TRUSTED_PROXY_HOPS = True, 1
    assert await classify(server, mode) == expected


@pytest.mark.parametrize(("mode", "expected"), [
    ("two-hops-append", "per-client"),
    ("append", "forgeable"),  # hop count too HIGH for one appending proxy: forgeable
    ("overwrite", "shared"),
])
async def test_trusting_two_hops(server, mode, expected):
    s = get_settings()
    s.TRUST_PROXY_HEADERS, s.TRUSTED_PROXY_HOPS = True, 2
    assert await classify(server, mode) == expected


@pytest.mark.parametrize("mode", sorted(EXPECTED_HOPS_1))
async def test_default_never_forgeable_under_any_proxy(server, mode):
    """The default (TRUST_PROXY_HEADERS=false, as the image ships) is never forgeable: it fails closed."""
    assert get_settings().TRUST_PROXY_HEADERS is False
    assert await classify(server, mode) == "shared"


# ====================================================================== different real socket clients
async def burst(base: str, local_address: str, n: int, forged: bool = False) -> list[int]:
    codes = []
    for i in range(n):
        headers = [("X-Forwarded-For", f"9.9.{i}.{i}")] if forged else []
        async with httpx.AsyncClient(base_url=base, transport=httpx.AsyncHTTPTransport(local_address=local_address)) as c:
            codes.append((await c.post(RESET, headers=headers, json=BODY)).status_code)
    return codes


async def test_distinct_socket_clients_have_distinct_buckets(server):
    """Without proxy trust the bucket is the real TCP peer: forging does nothing, others are unaffected."""
    get_settings().RATE_LIMIT_AUTH_PER_MINUTE = 3
    assert await resolved_ip(server, [("X-Forwarded-For", "6.6.6.6")], "127.0.0.2") == "127.0.0.2"
    limiter.reset()
    assert await burst(server, "127.0.0.2", 6, forged=True) == [401, 401, 401, 429, 429, 429]
    assert await burst(server, "127.0.0.3", 2) == [401, 401]


async def test_rotating_forged_values_bypass_limit_only_in_forgeable_mode(server):
    """Detects the real issue: the same 8 requests are throttled per-client but all pass when forgeable."""
    s = get_settings()
    s.TRUST_PROXY_HEADERS, s.TRUSTED_PROXY_HOPS, s.RATE_LIMIT_AUTH_PER_MINUTE = True, 1, 3

    async def run(mode: str) -> list[int]:
        limiter.reset()
        codes = []
        async with httpx.AsyncClient(base_url=server) as c:
            for i in range(8):
                r = await c.post(RESET, json=BODY, headers=proxy_headers(mode, ATTACKER, [f"9.9.9.{i}"]))
                codes.append(r.status_code)
        return codes

    assert (await run("append")).count(429) == 5
    assert (await run("overwrite")).count(429) == 5
    assert (await run("pass-through")).count(429) == 0  # vulnerable configuration, by design of the proxy


# ====================================================================== deployment diagnostics endpoint
DIAG = "/api/v1/admin/proxy-diagnostics"


async def test_diagnostics_reveal_the_proxy_model(client, user_factory):
    _, admin = await user_factory(UserRole.ADMIN)
    s = get_settings()
    s.TRUST_PROXY_HEADERS, s.TRUSTED_PROXY_HOPS = True, 1
    # appending proxy: [forged, real]
    data = (await client.get(DIAG, headers={**admin, "X-Forwarded-For": "203.0.113.250, 198.51.100.7",
                                            "X-Forwarded-Proto": "https"})).json()["data"]
    assert data["x_forwarded_for"] == ["203.0.113.250", "198.51.100.7"]
    assert data["resolved_client_ip"] == "198.51.100.7"
    assert data["x_forwarded_proto"] == ["https"] and data["effective_scheme"] == "https"
    assert data["trust_proxy_headers"] is True and data["trusted_proxy_hops"] == 1
    # pass-through proxy: only the forged value arrives -> visible to the operator
    data = (await client.get(DIAG, headers={**admin, "X-Forwarded-For": "203.0.113.250"})).json()["data"]
    assert data["x_forwarded_for"] == ["203.0.113.250"] and data["resolved_client_ip"] == "203.0.113.250"


async def test_diagnostics_output_is_bounded(client, user_factory):
    _, admin = await user_factory(UserRole.ADMIN)
    xff = ", ".join(["a" * 200] * 30)
    data = (await client.get(DIAG, headers={**admin, "X-Forwarded-For": xff})).json()["data"]
    assert len(data["x_forwarded_for"]) == 10 and all(len(e) == 64 for e in data["x_forwarded_for"])


@pytest.mark.parametrize("role", [UserRole.JOB_SEEKER, UserRole.EMPLOYER])
async def test_diagnostics_admin_only(client, user_factory, role):
    assert (await client.get(DIAG)).status_code == 401
    _, headers = await user_factory(role)
    assert (await client.get(DIAG, headers=headers)).status_code == 403


# ====================================================================== startup warning
@pytest.mark.unit
def test_production_warns_about_shared_bucket_default():
    s = get_settings().model_copy(update={"APP_ENV": "production", "TRUST_PROXY_HEADERS": False})
    assert any("share one per-IP rate-limit bucket" in w for w in s.proxy_config_warnings())
    assert get_settings().model_copy(update={"APP_ENV": "production", "TRUST_PROXY_HEADERS": True}).proxy_config_warnings() == []
    assert get_settings().model_copy(update={"APP_ENV": "development"}).proxy_config_warnings() == []
