"""Web (Vercel) and mobile redirects for the auth e-mails.

* Password recovery: ``redirect_to`` is the web reset page (FRONTEND_URL + AUTH_PASSWORD_RESET_WEB_PATH)
  for web requests and the app deep link (AUTH_PASSWORD_RESET_REDIRECT_URL) for app requests.
* E-mail confirmation (GET /auth/confirm): the web success route for web testing, the app deep link
  only for app accounts opened on a phone; no token in the final URL.

Supabase Auth is mocked: these tests show what the backend asks Supabase for and where it redirects.
They do not prove Supabase's allowed-redirect list, e-mail templates, or the frontend pages.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from tests.test_email_confirm_link import CONFIRM, TOKEN_HASH, result
from tests.test_email_confirm_platform import ANDROID_CHROME, IPHONE_SAFARI, WINDOWS_CHROME, session_payload
from tests.test_password_recovery import FORGOT, recover_calls

WEB_APP = "https://sharkhire.vercel.app"
WEB_RESET = f"{WEB_APP}/reset-password"
APP_RESET = "sharkhire://auth/reset-password"
APP_CONFIRM = "sharkhire://auth/callback"


@pytest.fixture(autouse=True)
def production_like() -> None:
    """The values recommended for Render while testing on Vercel (mobile deep links kept)."""
    s = get_settings()
    s.FRONTEND_URL = WEB_APP
    s.AUTH_EMAIL_REDIRECT_URL = APP_CONFIRM
    s.AUTH_PASSWORD_RESET_REDIRECT_URL = APP_RESET
    s.AUTH_EMAIL_VERIFIED_PATH = "/login"
    s.AUTH_PASSWORD_RESET_WEB_PATH = "/reset-password"


async def forgot(client, supabase, body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> str:
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    r = await client.post(FORGOT, json={"email": "user@example.com", **(body or {})}, headers=headers or {})
    assert r.status_code == 200, r.text
    call = recover_calls(supabase)[-1]
    assert json.loads(call.content) == {"email": "user@example.com"}  # no PKCE, nothing else sent
    return call.url.params["redirect_to"]


# ---------------------------------------------------------------- password recovery
@pytest.mark.parametrize(("body", "headers", "expected"), [
    ({"client_platform": "web"}, {}, WEB_RESET),
    ({}, {"Origin": WEB_APP}, WEB_RESET),  # browser request from the Vercel site
    ({}, {"Origin": "https://SHARKHIRE.vercel.app"}, WEB_RESET),
    ({}, {}, APP_RESET),  # Flutter app: no Origin, no client_platform (unchanged)
    ({"client_platform": "android"}, {}, APP_RESET),
    ({"client_platform": "ios"}, {"Origin": WEB_APP}, APP_RESET),  # explicit value wins
    ({}, {"Origin": "https://evil.example"}, APP_RESET),
])
async def test_recovery_redirect_per_platform(client, supabase, body, headers, expected):
    assert await forgot(client, supabase, body, headers) == expected


@pytest.mark.parametrize("extra", [
    {"redirect_to": "https://evil.example/steal"},
    {"redirectTo": "https://evil.example/steal"},
    {"redirect_url": "evil://x", "client_platform": "web"},
])
async def test_recovery_ignores_redirects_from_the_request(client, supabase, extra):
    target = await forgot(client, supabase, extra, {"Referer": "https://evil.example"})
    assert target in (WEB_RESET, APP_RESET) and "evil" not in target


async def test_recovery_query_string_cannot_choose_the_redirect(client, supabase):
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    r = await client.post(f"{FORGOT}?redirect_to=https://evil.example", json={"email": "user@example.com"})
    assert r.status_code == 200
    assert recover_calls(supabase)[-1].url.params["redirect_to"] == APP_RESET


async def test_recovery_rejects_unknown_platform(client, supabase):
    r = await client.post(FORGOT, json={"email": "user@example.com", "client_platform": "https://evil.example"})
    assert r.status_code == 422 and not recover_calls(supabase)


async def test_web_reset_url_normalises_frontend_url_and_path(client, supabase):
    s = get_settings()
    s.FRONTEND_URL = ' "https://sharkhire.vercel.app/some/page?x=1" '
    s.AUTH_PASSWORD_RESET_WEB_PATH = "auth/reset-password"
    assert await forgot(client, supabase, {"client_platform": "web"}) == f"{WEB_APP}/auth/reset-password"


async def test_web_request_falls_back_to_the_app_without_frontend_url(client, supabase):
    get_settings().FRONTEND_URL = None
    assert await forgot(client, supabase, {"client_platform": "web"}) == APP_RESET


async def test_app_request_falls_back_to_the_web_without_deep_link(client, supabase):
    get_settings().AUTH_PASSWORD_RESET_REDIRECT_URL = None
    assert await forgot(client, supabase) == WEB_RESET


@pytest.mark.parametrize("frontend", [None, "", "javascript://alert(1)", "sharkhire://x", "not a url"])
async def test_nothing_usable_configured_is_503(client, supabase, frontend):
    s = get_settings()
    s.FRONTEND_URL = frontend
    s.AUTH_PASSWORD_RESET_REDIRECT_URL = None
    r = await client.post(FORGOT, json={"email": "user@example.com", "client_platform": "web"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "password_reset_not_configured"
    assert not recover_calls(supabase)


async def test_unknown_email_gets_the_same_answer(client, supabase):
    supabase.add("POST", "/recover", httpx.Response(200, json={}))
    a = await client.post(FORGOT, json={"email": "known@example.com", "client_platform": "web"})
    b = await client.post(FORGOT, json={"email": "nobody@example.com", "client_platform": "web"})
    assert a.status_code == b.status_code == 200 and a.json() == b.json()


@pytest.mark.parametrize(("frontend", "deep_link", "targets"), [
    (WEB_APP, APP_RESET, "web and app deep link"),
    (None, APP_RESET, "app deep link only"),
    (WEB_APP, None, "web only"),
])
async def test_health_reports_reset_targets_without_values(client, frontend, deep_link, targets):
    s = get_settings()
    s.FRONTEND_URL = frontend
    s.AUTH_PASSWORD_RESET_REDIRECT_URL = deep_link
    r = await client.get("/api/v1/health/auth")
    body = r.json()
    assert r.status_code == 200 and body["password_reset"] == "configured"
    assert body["password_reset_targets"] == targets
    assert "vercel" not in r.text and "sharkhire://" not in r.text


def test_startup_warns_when_only_web_reset_is_configured():
    s = get_settings()
    s.AUTH_PASSWORD_RESET_REDIRECT_URL = None
    assert any("open the web reset page" in w for w in s.auth_redirect_warnings())
    assert not any("returns 503" in w and "AUTH_PASSWORD_RESET" in w for w in s.auth_redirect_warnings())


# ---------------------------------------------------------------- e-mail confirmation (web testing)
async def click(client, supabase, user_agent: str, platform: Any = None, verify: httpx.Response | None = None):
    uid = str(uuid.uuid4())
    supabase.add("POST", "/verify", verify or httpx.Response(200, json=session_payload("u@example.com", uid, platform)))
    supabase.add("POST", "/logout", httpx.Response(204))
    return await client.get(CONFIRM, params={"token_hash": TOKEN_HASH, "type": "signup"},
                            headers={"User-Agent": user_agent}, follow_redirects=False)


@pytest.mark.parametrize("user_agent", [WINDOWS_CHROME, ANDROID_CHROME, IPHONE_SAFARI])
@pytest.mark.parametrize("platform", ["web", None])  # None: signed up directly with Supabase by the web app
async def test_web_confirmation_opens_the_vercel_success_route(client, supabase, user_agent, platform):
    get_settings().AUTH_EMAIL_VERIFIED_PATH = "/email-confirmed"
    r = await click(client, supabase, user_agent, platform)
    assert r.status_code == 303
    assert r.headers["location"] == f"{WEB_APP}/email-confirmed?email_verified=true"
    assert TOKEN_HASH not in r.headers["location"] and "token" not in r.headers["location"]
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    verify = next(q for q in supabase.requests if q.url.path.endswith("/verify"))
    assert json.loads(verify.content) == {"type": "signup", "token_hash": TOKEN_HASH}  # verified first


@pytest.mark.parametrize("user_agent", [ANDROID_CHROME, IPHONE_SAFARI])
async def test_app_account_on_phone_opens_the_app(client, supabase, user_agent):
    r = await click(client, supabase, user_agent, "mobile")
    assert r.status_code == 303 and r.headers["location"] == f"{APP_CONFIRM}?email_verified=true"


async def test_app_account_on_laptop_opens_the_web_page(client, supabase):
    r = await click(client, supabase, WINDOWS_CHROME, "mobile")
    assert result(r)[0] == f"{WEB_APP}/login"


@pytest.mark.parametrize(("verify", "reason"), [
    (httpx.Response(403, json={"error_code": "otp_expired"}), "link_expired"),  # expired or already used
    (httpx.Response(400, json={"error_code": "bad_jwt"}), "link_expired"),
    (httpx.Response(503, json={"msg": "down"}), "server_error"),
])
@pytest.mark.parametrize("user_agent", [WINDOWS_CHROME, ANDROID_CHROME])
async def test_failed_confirmation_opens_the_web_page_with_the_reason(client, supabase, verify, reason, user_agent):
    r = await click(client, supabase, user_agent, verify=verify)
    assert r.status_code == 303
    assert result(r) == (f"{WEB_APP}/login", {"email_verified": ["false"], "reason": [reason]})
    assert TOKEN_HASH not in r.headers["location"]


async def test_reused_confirmation_link(client, supabase):
    calls = {"n": 0}
    uid = str(uuid.uuid4())

    def verify(_r: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=session_payload("again@example.com", uid, "web"))
        return httpx.Response(403, json={"error_code": "otp_expired"})

    supabase.add("POST", "/verify", verify)
    supabase.add("POST", "/logout", httpx.Response(204))
    params = {"token_hash": TOKEN_HASH, "type": "signup"}
    first = await client.get(CONFIRM, params=params, headers={"User-Agent": WINDOWS_CHROME}, follow_redirects=False)
    second = await client.get(CONFIRM, params=params, headers={"User-Agent": WINDOWS_CHROME}, follow_redirects=False)
    assert result(first) == (f"{WEB_APP}/login", {"email_verified": ["true"]})
    assert result(second) == (f"{WEB_APP}/login", {"email_verified": ["false"], "reason": ["link_expired"]})


async def test_confirmation_ignores_redirects_from_the_request(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(200, json=session_payload("u@example.com", str(uuid.uuid4()), "web")))
    supabase.add("POST", "/logout", httpx.Response(204))
    r = await client.get(CONFIRM, params={"token_hash": TOKEN_HASH, "type": "signup",
                                          "redirect_to": "https://evil.example", "next": "//evil.example"},
                         headers={"User-Agent": WINDOWS_CHROME, "Origin": "https://evil.example"},
                         follow_redirects=False)
    assert r.headers["location"] == f"{WEB_APP}/login?email_verified=true"
