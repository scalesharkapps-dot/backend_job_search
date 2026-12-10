"""E-mail confirmation link with BOTH targets configured: web app and mobile app.

GET /api/v1/auth/confirm picks the web landing (FRONTEND_URL) or the app deep link
(AUTH_EMAIL_REDIRECT_URL): the app only for accounts created in the app whose link is opened on a
phone/tablet; everything else (web accounts, unrecorded accounts, failed links, desktops) gets the web page.

Supabase Auth is mocked: these tests prove what the backend records and where it redirects.
They do NOT prove that a real phone opens the app or that the web app renders the result.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.user import User
from tests.test_email_confirm_link import CONFIRM, DEEP_LINK, LOGIN, SIGNUP, STRONG, TOKEN_HASH, result

WEB_APP = "https://sharkhire.vercel.app"
WEB = f"{WEB_APP}/login"

ANDROID_CHROME = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Mobile Safari/537.36")
ANDROID_GMAIL_WEBVIEW = ("Mozilla/5.0 (Linux; Android 13; SM-A546E; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Version/4.0 Chrome/131.0.0.0 Mobile Safari/537.36")
IPHONE_SAFARI = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                 "Version/18.1 Mobile/15E148 Safari/604.1")
IPHONE_GMAIL = ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                "Mobile/15E148 GoogleGmail/6.0")
WINDOWS_CHROME = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0.0.0 Safari/537.36")
MAC_SAFARI = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
              "Version/18.1 Safari/605.1.15")
LINUX_FIREFOX = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"


@pytest.fixture(autouse=True)
def both_targets() -> None:
    s = get_settings()
    s.FRONTEND_URL = WEB_APP
    s.AUTH_EMAIL_VERIFIED_PATH = "/login"
    s.AUTH_EMAIL_REDIRECT_URL = DEEP_LINK
    s.EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS = 0


def session_payload(email: str, user_id: str, platform: Any = None) -> dict[str, Any]:
    metadata: dict[str, Any] = {"full_name": "Test User"}
    if platform is not None:
        metadata["signup_platform"] = platform
    return {
        "access_token": "confirm-session-token", "refresh_token": "confirm-refresh", "token_type": "bearer",
        "expires_in": 3600,
        "user": {"id": user_id, "email": email, "email_confirmed_at": "2026-12-09T10:00:00Z", "user_metadata": metadata},
    }


def verify_ok(supabase, platform: Any = None, email: str = "user@example.com", user_id: str | None = None) -> str:
    uid = user_id or str(uuid.uuid4())
    supabase.add("POST", "/verify", httpx.Response(200, json=session_payload(email, uid, platform)))
    supabase.add("POST", "/logout", httpx.Response(204))
    return uid


async def click(client: httpx.AsyncClient, user_agent: str | None, **params: str) -> httpx.Response:
    headers = {"User-Agent": user_agent} if user_agent is not None else {}
    return await client.get(CONFIRM, params={"token_hash": TOKEN_HASH, "type": "signup", **params},
                            headers=headers, follow_redirects=False)


def signup_data(supabase) -> dict[str, Any]:
    request = next(q for q in reversed(supabase.requests) if q.url.path.endswith("/signup"))
    return json.loads(request.content)["data"]


async def sign_up(client, supabase, email: str, headers: dict[str, str] | None = None, **extra: Any) -> str:
    uid = str(uuid.uuid4())
    supabase.add("POST", "/signup", httpx.Response(200, json={"id": uid, "email": email,
                                                              "identities": [{"provider": "email"}]}))
    r = await client.post(SIGNUP, json={"email": email, "password": STRONG, **extra}, headers=headers or {})
    assert r.status_code == 201, r.text
    return uid


# ---------------------------------------------------------------- signup records the platform
@pytest.mark.parametrize(("extra", "headers", "expected"), [
    ({"client_platform": "web"}, {}, "web"),
    ({}, {"Origin": WEB_APP}, "web"),
    ({}, {"Origin": "HTTPS://SHARKHIRE.VERCEL.APP"}, "web"),
    ({"client_platform": "android"}, {}, "mobile"),
    ({"client_platform": "ios"}, {}, "mobile"),
    ({}, {}, "mobile"),  # the current Flutter app: no Origin, no client_platform
    ({}, {"Origin": "https://evil.example"}, "mobile"),
    ({"client_platform": "android"}, {"Origin": WEB_APP}, "mobile"),  # explicit value wins
])
async def test_signup_records_platform(client, supabase, extra, headers, expected):
    await sign_up(client, supabase, f"{uuid.uuid4().hex[:8]}@example.com", headers, **extra)
    assert signup_data(supabase)["signup_platform"] == expected


async def test_signup_rejects_unknown_client_platform(client, supabase):
    r = await client.post(SIGNUP, json={"email": "x@example.com", "password": STRONG, "client_platform": "desktop"})
    assert r.status_code == 422
    assert not any(q.url.path.endswith("/signup") for q in supabase.requests)


async def test_web_origin_not_trusted_without_frontend_url(client, supabase):
    get_settings().FRONTEND_URL = None
    await sign_up(client, supabase, "noweb@example.com", {"Origin": WEB_APP})
    assert signup_data(supabase)["signup_platform"] == "mobile"


# ---------------------------------------------------------------- successful link: platform x device
@pytest.mark.parametrize(("platform", "user_agent", "expected"), [
    ("mobile", ANDROID_CHROME, DEEP_LINK),
    ("mobile", ANDROID_GMAIL_WEBVIEW, DEEP_LINK),
    ("mobile", IPHONE_SAFARI, DEEP_LINK),
    ("mobile", IPHONE_GMAIL, DEEP_LINK),
    ("mobile", WINDOWS_CHROME, WEB),  # a desktop never receives a deep link it cannot open
    ("mobile", MAC_SAFARI, WEB),
    ("mobile", LINUX_FIREFOX, WEB),
    ("mobile", None, WEB),
    # Not recorded (e.g. signed up directly with Supabase by the web app, tested in a phone browser):
    # the web page, which any browser can open -- a deep link would show a blank page without the app.
    (None, ANDROID_CHROME, WEB),
    (None, IPHONE_SAFARI, WEB),
    (None, WINDOWS_CHROME, WEB),
    ("web", ANDROID_CHROME, WEB),  # a web account never depends on the app being installed
    ("web", IPHONE_SAFARI, WEB),
    ("web", WINDOWS_CHROME, WEB),
    ("evil://steal", ANDROID_CHROME, WEB),  # unknown stored values are ignored
    ("https://evil.example", WINDOWS_CHROME, WEB),
])
async def test_verified_link_target(client, supabase, db, platform, user_agent, expected):
    uid = verify_ok(supabase, platform)
    r = await click(client, user_agent)
    target, query = result(r)
    assert target == expected
    assert query == {"email_verified": ["true"]}
    assert r.headers["location"] == f"{expected}?email_verified=true"
    assert "token" not in r.headers["location"] and "access" not in r.headers["location"]
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"
    # The token was validated by Supabase and the account verified, whichever target was chosen.
    verify = next(q for q in supabase.requests if q.url.path.endswith("/verify"))
    assert json.loads(verify.content) == {"type": "signup", "token_hash": TOKEN_HASH}
    user = await db.scalar(select(User).where(User.id == uuid.UUID(uid)).execution_options(populate_existing=True))
    assert user is not None and user.email_verified is True


# ---------------------------------------------------------------- failed links: always the web page
# (no verified user, so the account's platform is unknown; the web page opens in every browser)
@pytest.mark.parametrize(("user_agent", "expected"), [
    (ANDROID_CHROME, WEB), (IPHONE_SAFARI, WEB), (WINDOWS_CHROME, WEB), (MAC_SAFARI, WEB), (None, WEB),
])
async def test_expired_or_reused_link_target(client, supabase, db, user_agent, expected):
    supabase.add("POST", "/verify", httpx.Response(403, json={"error_code": "otp_expired",
                                                              "msg": "Email link is invalid or has expired"}))
    target, query = result(await click(client, user_agent))
    assert target == expected and query == {"email_verified": ["false"], "reason": ["link_expired"]}
    assert (await db.scalar(select(User))) is None


@pytest.mark.parametrize(("user_agent", "expected"), [(ANDROID_CHROME, WEB), (WINDOWS_CHROME, WEB)])
async def test_malformed_link_target(client, supabase, user_agent, expected):
    r = await client.get(CONFIRM, params={"token_hash": "short"}, headers={"User-Agent": user_agent},
                         follow_redirects=False)
    target, query = result(r)
    assert target == expected and query == {"email_verified": ["false"], "reason": ["invalid_link"]}
    assert not any(q.url.path.endswith("/verify") for q in supabase.requests)


@pytest.mark.parametrize(("status", "body", "reason"), [
    (503, {"msg": "down"}, "server_error"),
    (429, {"error_code": "over_request_rate_limit"}, "too_many_attempts"),
])
@pytest.mark.parametrize(("user_agent", "expected"), [(IPHONE_GMAIL, WEB), (WINDOWS_CHROME, WEB)])
async def test_supabase_failures_target(client, supabase, status, body, reason, user_agent, expected):
    supabase.add("POST", "/verify", httpx.Response(status, json=body))
    target, query = result(await click(client, user_agent))
    assert target == expected and query == {"email_verified": ["false"], "reason": [reason]}


async def test_reused_link_second_click(client, supabase):
    calls = {"n": 0}
    uid = str(uuid.uuid4())

    def verify(_r: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=session_payload("twice@example.com", uid, "web"))
        return httpx.Response(403, json={"error_code": "otp_expired"})

    supabase.add("POST", "/verify", verify)
    supabase.add("POST", "/logout", httpx.Response(204))
    assert result(await click(client, WINDOWS_CHROME)) == (WEB, {"email_verified": ["true"]})
    assert result(await click(client, WINDOWS_CHROME)) == (WEB, {"email_verified": ["false"], "reason": ["link_expired"]})


# ---------------------------------------------------------------- only one target configured: unchanged
async def test_only_deep_link_configured_always_opens_the_app(client, supabase):
    """Existing mobile setup (FRONTEND_URL unset): every link goes to the app, whatever the device."""
    get_settings().FRONTEND_URL = None
    verify_ok(supabase, "web")
    target, _ = result(await click(client, WINDOWS_CHROME))
    assert target == DEEP_LINK


async def test_only_web_configured_always_opens_the_web_app(client, supabase):
    get_settings().AUTH_EMAIL_REDIRECT_URL = None
    verify_ok(supabase, "mobile")
    target, _ = result(await click(client, ANDROID_CHROME))
    assert target == WEB


async def test_nothing_configured_is_503(client, supabase):
    s = get_settings()
    s.FRONTEND_URL = None
    s.AUTH_EMAIL_REDIRECT_URL = None
    r = await click(client, ANDROID_CHROME)
    assert r.status_code == 503 and r.json()["error"]["code"] == "email_verification_not_configured"
    assert not any(q.url.path.endswith("/verify") for q in supabase.requests)


# ---------------------------------------------------------------- no open redirect, no leaks
async def test_request_cannot_choose_the_target(client, supabase):
    verify_ok(supabase, "mobile")
    r = await client.get(CONFIRM, params={"token_hash": TOKEN_HASH, "redirect_to": "https://evil.example",
                                          "next": "evil://x", "platform": "web"},
                         headers={"User-Agent": ANDROID_CHROME, "Origin": "https://evil.example",
                                  "Referer": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"] == f"{DEEP_LINK}?email_verified=true"


@pytest.mark.parametrize("user_agent", [
    "Android\r\nLocation: https://evil.example", "iPhone https://evil.example", "x" * 4000, "",
])
async def test_spoofed_user_agent_only_picks_a_configured_target(client, supabase, user_agent):
    verify_ok(supabase, "mobile")
    try:
        r = await click(client, user_agent)
    except (httpx.LocalProtocolError, ValueError):
        return  # header rejected by the HTTP client itself: never reaches the app
    location = r.headers["location"]
    assert location in (f"{DEEP_LINK}?email_verified=true", f"{WEB}?email_verified=true")
    assert "evil" not in location


async def test_tokens_never_logged(client, supabase, caplog):
    verify_ok(supabase, "web")
    await click(client, ANDROID_CHROME)
    supabase.add("POST", "/verify", httpx.Response(403, json={"error_code": "otp_expired"}))
    await click(client, WINDOWS_CHROME)
    assert TOKEN_HASH not in caplog.text and "confirm-session-token" not in caplog.text


# ---------------------------------------------------------------- end-to-end flows
async def test_web_signup_confirm_on_windows_then_login(client, supabase, db):
    email = "web.flow@example.com"
    uid = await sign_up(client, supabase, email, {"Origin": WEB_APP})
    assert signup_data(supabase)["signup_platform"] == "web"
    verify_ok(supabase, "web", email, uid)
    assert result(await click(client, WINDOWS_CHROME)) == (WEB, {"email_verified": ["true"]})
    supabase.add("POST", "/token", httpx.Response(200, json=session_payload(email, uid, "web")))
    r = await client.post(LOGIN, json={"email": email, "password": STRONG})
    assert r.status_code == 200 and r.json()["data"]["user"]["email_verified"] is True


async def test_mobile_signup_confirm_on_android_opens_the_app(client, supabase):
    email = "app.flow@example.com"
    uid = await sign_up(client, supabase, email)  # Flutter app: no Origin, no client_platform
    assert signup_data(supabase)["signup_platform"] == "mobile"
    signup = next(q for q in supabase.requests if q.url.path.endswith("/signup"))
    assert signup.url.params["redirect_to"] == DEEP_LINK  # unchanged mobile redirect_to
    verify_ok(supabase, "mobile", email, uid)
    assert result(await click(client, ANDROID_GMAIL_WEBVIEW)) == (DEEP_LINK, {"email_verified": ["true"]})


async def test_mobile_signup_confirm_on_windows_lands_on_web(client, supabase):
    email = "app.desktop@example.com"
    uid = await sign_up(client, supabase, email, client_platform="ios")
    verify_ok(supabase, "mobile", email, uid)
    assert result(await click(client, WINDOWS_CHROME)) == (WEB, {"email_verified": ["true"]})


async def test_health_reports_both_targets(client):
    body = (await client.get("/api/v1/health/auth")).json()
    assert body["status"] == "ok" and body["email_confirm_landing"] == "configured (web and app deep link)"
    assert WEB_APP not in json.dumps(body) and "sharkhire://" not in json.dumps(body)
