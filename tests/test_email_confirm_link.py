"""E-mail verification link landing route: GET /api/v1/auth/confirm.

Supabase Auth is mocked (MockTransport): these tests prove what the backend sends to
Supabase and where it redirects the browser. They do NOT prove that a real e-mail is
delivered or that the web frontend renders the result.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models.email_verification import EmailVerificationTracker
from app.models.user import User

CONFIRM = "/api/v1/auth/confirm"
SIGNUP = "/api/v1/auth/signup"
RESEND = "/api/v1/auth/resend-verification"
LOGIN = "/api/v1/auth/login"
FRONTEND = "https://sharkhire.vercel.app"
TOKEN_HASH = "pkce_" + "a1b2c3d4" * 6
STRONG = "Str0ngPassw0rd"
LANDING_UNUSED = "not configured (web-only; not needed for the mobile deep-link flow)"


@pytest.fixture(autouse=True)
def _frontend() -> None:
    s = get_settings()
    s.FRONTEND_URL = FRONTEND
    s.AUTH_EMAIL_VERIFIED_PATH = "/login"
    s.EMAIL_VERIFICATION_RESEND_COOLDOWN_SECONDS = 0
    s.RATE_LIMIT_EMAIL_PER_HOUR = 50


def verified_session(email: str, user_id: str) -> dict[str, Any]:
    return {
        "access_token": "confirm-session-token",
        "refresh_token": "confirm-refresh",
        "token_type": "bearer",
        "expires_in": 3600,
        "user": {"id": user_id, "email": email, "email_confirmed_at": "2026-12-04T10:00:00Z",
                 "user_metadata": {"full_name": "Test User"}},
    }


def result(response: httpx.Response) -> tuple[str, dict[str, list[str]]]:
    assert response.status_code == 303, response.text
    location = urlsplit(response.headers["location"])
    return f"{location.scheme}://{location.netloc}{location.path}", parse_qs(location.query)


async def confirm(client: httpx.AsyncClient, **params: str) -> httpx.Response:
    return await client.get(CONFIRM, params=params, follow_redirects=False)


# ---------------------------------------------------------------- valid link
async def test_valid_link_verifies_and_redirects_to_frontend(client, supabase, db):
    user_id, email = str(uuid.uuid4()), "new.user@example.com"
    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session(email, user_id)))
    supabase.add("POST", "/logout", httpx.Response(204))

    r = await confirm(client, token_hash=TOKEN_HASH, type="signup")
    target, query = result(r)
    assert target == f"{FRONTEND}/login"
    assert query == {"email_verified": ["true"]}
    # No token or session leaks into the browser URL; response is not cacheable.
    assert "token" not in r.headers["location"] and "access" not in r.headers["location"]
    assert r.headers["cache-control"] == "no-store" and r.headers["referrer-policy"] == "no-referrer"

    verify = next(q for q in supabase.requests if q.url.path.endswith("/verify"))
    assert json.loads(verify.content) == {"type": "signup", "token_hash": TOKEN_HASH}
    # The session Supabase created for the link is revoked, not handed out.
    assert any(q.url.path.endswith("/logout") for q in supabase.requests)

    user = await db.scalar(select(User).where(User.id == uuid.UUID(user_id)).execution_options(populate_existing=True))
    assert user is not None and user.email_verified is True


async def test_valid_link_closes_resend_cycle(client, supabase, db):
    email, user_id = "closing@example.com", str(uuid.uuid4())
    supabase.add("POST", "/signup", httpx.Response(200, json={
        "id": user_id, "email": email, "identities": [{"provider": "email"}]}))
    assert (await client.post(SIGNUP, json={"email": email, "password": STRONG})).status_code == 201
    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session(email, user_id)))
    supabase.add("POST", "/logout", httpx.Response(204))
    assert result(await confirm(client, token_hash=TOKEN_HASH, type="signup"))[1]["email_verified"] == ["true"]

    tracker = await db.scalar(select(EmailVerificationTracker).where(EmailVerificationTracker.email == email)
                              .execution_options(populate_existing=True))
    assert tracker.verified_at is not None
    before = len(supabase.requests)
    r = await client.post(RESEND, json={"email": email})
    assert r.status_code == 409 and r.json()["error"]["code"] == "email_already_verified"
    assert not any(q.url.path.endswith("/resend") for q in supabase.requests[before:])


async def test_type_email_is_passed_through(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session("t@example.com", str(uuid.uuid4()))))
    supabase.add("POST", "/logout", httpx.Response(204))
    result(await confirm(client, token_hash=TOKEN_HASH, type="email"))
    verify = next(q for q in supabase.requests if q.url.path.endswith("/verify"))
    assert json.loads(verify.content)["type"] == "email"


async def test_session_revoke_failure_still_succeeds(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session("r@example.com", str(uuid.uuid4()))))
    supabase.add("POST", "/logout", httpx.Response(500, json={"msg": "boom"}))
    assert result(await confirm(client, token_hash=TOKEN_HASH))[1] == {"email_verified": ["true"]}


# ---------------------------------------------------------------- bad links
@pytest.mark.parametrize("error_code", ["otp_expired", "bad_jwt", "flow_state_expired"])
async def test_expired_used_or_invalid_token(client, supabase, db, error_code):
    # Supabase answers 403 otp_expired for expired, already-used and unknown token hashes alike.
    supabase.add("POST", "/verify", httpx.Response(403, json={"code": 403, "error_code": error_code,
                                                              "msg": "Email link is invalid or has expired"}))
    target, query = result(await confirm(client, token_hash=TOKEN_HASH, type="signup"))
    assert target == f"{FRONTEND}/login"
    assert query == {"email_verified": ["false"], "reason": ["link_expired"]}
    assert (await db.scalar(select(User))) is None


async def test_used_link_second_click(client, supabase):
    email, uid = "twice@example.com", str(uuid.uuid4())
    calls = {"n": 0}

    def verify(_r: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json=verified_session(email, uid))
        return httpx.Response(403, json={"error_code": "otp_expired", "msg": "Email link is invalid or has expired"})

    supabase.add("POST", "/verify", verify)
    supabase.add("POST", "/logout", httpx.Response(204))
    assert result(await confirm(client, token_hash=TOKEN_HASH))[1] == {"email_verified": ["true"]}
    assert result(await confirm(client, token_hash=TOKEN_HASH))[1] == {"email_verified": ["false"], "reason": ["link_expired"]}


@pytest.mark.parametrize(
    "params",
    [{}, {"token_hash": "short"}, {"token_hash": TOKEN_HASH, "type": "recovery"},
     {"token_hash": TOKEN_HASH, "type": "magiclink"}],
)
async def test_malformed_links_never_reach_supabase(client, supabase, params):
    _, query = result(await confirm(client, **params))
    assert query == {"email_verified": ["false"], "reason": ["invalid_link"]}
    assert not any(q.url.path.endswith("/verify") for q in supabase.requests)


async def test_supabase_outage_reports_server_error(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(503, json={"msg": "down"}))
    _, query = result(await confirm(client, token_hash=TOKEN_HASH))
    assert query == {"email_verified": ["false"], "reason": ["server_error"]}


async def test_supabase_rate_limit(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(429, json={"error_code": "over_request_rate_limit"}))
    _, query = result(await confirm(client, token_hash=TOKEN_HASH))
    assert query == {"email_verified": ["false"], "reason": ["too_many_attempts"]}


# ---------------------------------------------------------------- redirect target
async def test_redirect_target_is_config_only_no_open_redirect(client, supabase):
    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session("o@example.com", str(uuid.uuid4()))))
    supabase.add("POST", "/logout", httpx.Response(204))
    r = await client.get(CONFIRM, params={"token_hash": TOKEN_HASH, "redirect_to": "https://evil.example",
                                          "next": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"{FRONTEND}/login?")


async def test_falls_back_to_http_email_redirect_url(client, supabase):
    s = get_settings()
    s.FRONTEND_URL = None
    s.AUTH_EMAIL_REDIRECT_URL = '"https://sharkhire.vercel.app"'  # quotes as pasted in a dashboard
    s.AUTH_EMAIL_VERIFIED_PATH = "auth/verified"
    supabase.add("POST", "/verify", httpx.Response(403, json={"error_code": "otp_expired"}))
    target, _ = result(await confirm(client, token_hash=TOKEN_HASH))
    assert target == "https://sharkhire.vercel.app/auth/verified"


async def test_frontend_url_path_and_query_are_ignored(client, supabase):
    get_settings().FRONTEND_URL = "https://sharkhire.vercel.app/some/page?x=1"
    supabase.add("POST", "/verify", httpx.Response(403, json={"error_code": "otp_expired"}))
    target, query = result(await confirm(client, token_hash=TOKEN_HASH))
    assert target == f"{FRONTEND}/login" and "x" not in query


async def test_not_configured_returns_503_without_calling_supabase(client, supabase):
    s = get_settings()
    s.FRONTEND_URL = None
    s.AUTH_EMAIL_REDIRECT_URL = "sharkhire://auth/callback"  # deep link: not a web target
    r = await confirm(client, token_hash=TOKEN_HASH)
    assert r.status_code == 503 and r.json()["error"]["code"] == "email_verification_not_configured"
    assert not any(q.url.path.endswith("/verify") for q in supabase.requests)


async def test_auth_health_reports_landing(client):
    body = (await client.get("/api/v1/health/auth")).json()
    assert body["email_confirm_landing"] == "configured"
    get_settings().FRONTEND_URL = None
    get_settings().AUTH_EMAIL_REDIRECT_URL = None
    body = (await client.get("/api/v1/health/auth")).json()
    assert body["email_confirm_landing"] == LANDING_UNUSED
    assert FRONTEND not in json.dumps(body)


async def test_auth_health_mobile_deep_link_setup(client):
    """Mobile setup (deep link, no FRONTEND_URL): the web landing is reported as not configured
    and intentionally unused -- never as configured -- and the overall status stays ok."""
    s = get_settings()
    s.FRONTEND_URL = None
    s.AUTH_EMAIL_REDIRECT_URL = "sharkhire://auth/callback"
    r = await client.get("/api/v1/health/auth")
    body = r.json()
    assert r.status_code == 200 and body["status"] == "ok"
    assert body["email_verification_redirect"] == "configured"
    assert body["email_confirm_landing"] == LANDING_UNUSED
    assert body["email_confirm_landing"].startswith("not configured")
    assert "sharkhire://" not in json.dumps(body)  # values are never reported
    # The web route itself is still unavailable in this setup (unchanged behaviour).
    assert (await confirm(client, token_hash=TOKEN_HASH)).status_code == 503


# ---------------------------------------------------------------- full flow
async def test_signup_confirm_then_login(client, supabase, db):
    email, uid = "flow@example.com", str(uuid.uuid4())
    get_settings().AUTH_EMAIL_REDIRECT_URL = FRONTEND
    supabase.add("POST", "/signup", httpx.Response(200, json={"id": uid, "email": email,
                                                              "identities": [{"provider": "email"}]}))
    r = await client.post(SIGNUP, json={"email": email, "password": STRONG})
    assert r.status_code == 201 and r.json()["data"]["email_confirmation_required"] is True
    signup = next(q for q in supabase.requests if q.url.path.endswith("/signup"))
    assert signup.url.params["redirect_to"] == FRONTEND

    # Login before verifying is refused by Supabase.
    supabase.add("POST", "/token", httpx.Response(400, json={"error_code": "email_not_confirmed"}))
    r = await client.post(LOGIN, json={"email": email, "password": STRONG})
    assert r.status_code == 401 and r.json()["error"]["code"] == "email_not_confirmed"

    supabase.add("POST", "/verify", httpx.Response(200, json=verified_session(email, uid)))
    supabase.add("POST", "/logout", httpx.Response(204))
    assert result(await confirm(client, token_hash=TOKEN_HASH, type="signup"))[1] == {"email_verified": ["true"]}

    supabase.add("POST", "/token", httpx.Response(200, json=verified_session(email, uid)))
    r = await client.post(LOGIN, json={"email": email, "password": STRONG})
    assert r.status_code == 200 and r.json()["data"]["user"]["email_verified"] is True
