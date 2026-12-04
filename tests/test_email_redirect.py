"""M5: the signup-verification redirect (AUTH_EMAIL_REDIRECT_URL) is normalised like the reset link.

Supabase Auth is mocked; these tests prove the exact ``redirect_to`` sent to Supabase, not delivery.
A quoted value used to be sent verbatim, so Supabase rejected it and linked to its Site URL.
"""

from __future__ import annotations

import logging

import httpx
import pytest

from app.core.config import get_settings, load_settings

STRONG = "Str0ngPassw0rd"
SIGNUP = "/api/v1/auth/signup"
RESEND = "/api/v1/auth/resend-verification"
DEEP_LINK = "sharkhire://auth/callback"


def last_call(supabase, path: str) -> httpx.Request:
    return [r for r in supabase.requests if r.url.path.endswith(path)][-1]


async def signup(client, supabase, email: str = "new@example.com") -> httpx.Request:
    supabase.add("POST", "/signup", httpx.Response(200, json={"id": "00000000-0000-0000-0000-000000000001",
                                                               "email": email}))
    assert (await client.post(SIGNUP, json={"email": email, "password": STRONG})).status_code == 201
    return last_call(supabase, "/signup")


async def resend(client, supabase, email: str = "new@example.com") -> httpx.Request:
    supabase.add("POST", "/resend", httpx.Response(200, json={}))
    assert (await client.post(RESEND, json={"email": email})).status_code == 200
    return last_call(supabase, "/resend")


@pytest.mark.parametrize("raw", [DEEP_LINK, f'"{DEEP_LINK}"', f"'{DEEP_LINK}'", f'  " {DEEP_LINK} "  '])
@pytest.mark.parametrize("send", [signup, resend])
async def test_quoted_and_unquoted_redirect_sent_clean(client, supabase, raw, send):
    get_settings().AUTH_EMAIL_REDIRECT_URL = raw
    req = await send(client, supabase)
    assert req.url.params["redirect_to"] == DEEP_LINK


@pytest.mark.parametrize("raw", [None, "", "   ", '""'])
@pytest.mark.parametrize("send", [signup, resend])
async def test_missing_redirect_omitted_and_logged_safely(client, supabase, caplog, raw, send):
    get_settings().AUTH_EMAIL_REDIRECT_URL = raw
    with caplog.at_level(logging.WARNING, logger="app.services.supabase_auth"):
        req = await send(client, supabase, "private-person@example.com")
    assert "redirect_to" not in req.url.params  # never an empty or quoted redirect
    assert "AUTH_EMAIL_REDIRECT_URL is not set" in caplog.text
    assert "private-person@example.com" not in caplog.text


@pytest.mark.unit
@pytest.mark.parametrize(("raw", "expected"), [
    (DEEP_LINK, DEEP_LINK), (f'"{DEEP_LINK}"', DEEP_LINK), (f"'{DEEP_LINK}'", DEEP_LINK),
    (None, None), ("", None), ('""', None), ("'", "'"),
])
def test_email_redirect_url_property(raw, expected):
    assert load_settings(_env_file=None, AUTH_EMAIL_REDIRECT_URL=raw).email_redirect_url == expected


@pytest.mark.unit
def test_startup_warnings_for_signup_redirect():
    def warnings(**kw):
        return load_settings(_env_file=None, AUTH_PASSWORD_RESET_REDIRECT_URL="sharkhire://auth/reset-password",
                             **kw).auth_redirect_warnings()

    assert warnings(AUTH_EMAIL_REDIRECT_URL=DEEP_LINK) == []
    assert warnings(AUTH_EMAIL_REDIRECT_URL=f'"{DEEP_LINK}"') == [
        "AUTH_EMAIL_REDIRECT_URL is wrapped in quotes: the quotes are ignored; remove them"]
    assert any("AUTH_EMAIL_REDIRECT_URL is not set" in w for w in warnings(AUTH_EMAIL_REDIRECT_URL=""))
    assert any("not an absolute URL/deep link" in w for w in warnings(AUTH_EMAIL_REDIRECT_URL="auth/callback"))
    assert any("not an absolute URL/deep link" in w for w in warnings(AUTH_EMAIL_REDIRECT_URL='"auth/callback"'))
    local = warnings(APP_ENV="development", AUTH_EMAIL_REDIRECT_URL="http://localhost:3000/cb")
    assert local == []  # local addresses are only flagged in production
    # Warnings name the variable, never its value.
    assert all(DEEP_LINK not in w for w in warnings(AUTH_EMAIL_REDIRECT_URL=f'"{DEEP_LINK}"'))


async def test_health_reports_quoted_redirect_as_configured(client):
    s = get_settings()
    s.AUTH_EMAIL_REDIRECT_URL = f'"{DEEP_LINK}"'
    body = (await client.get("/api/v1/health/auth")).json()
    assert body["email_verification_redirect"] == "configured" and DEEP_LINK not in str(body)
    s.AUTH_EMAIL_REDIRECT_URL = '""'
    body = (await client.get("/api/v1/health/auth")).json()
    assert body["email_verification_redirect"] == "missing AUTH_EMAIL_REDIRECT_URL"
