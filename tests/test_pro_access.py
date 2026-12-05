"""SharkHire Pro: central Pro access check, temporary Pro test access, remote filter and
unlimited worldwide search for Pro accounts.

No payment is involved: Pro comes from Pro test access, an exempt staff role, or (existing,
not yet operational) a RevenueCat-verified entitlement. The Free-plan limits themselves are
covered by their own suites and are not re-tested here.
"""

from __future__ import annotations

from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.employer import AdminAuditLog
from app.models.job import JobSource
from app.models.pro_test_access import ProTestAccess
from app.models.user import UserRole
from app.services import pro_access
from app.services.billing import subscriptions as subs
from tests.jsearch_data import raw_job, search_payload
from tests.techmap_data import techmap_job, techmap_page
from tests.test_account import DELETE as DELETE_ACCOUNT
from tests.test_account import sign_in_ok
from tests.test_application_limit import make_jobs, make_pro
from tests.test_auth import STRONG
from tests.test_recommendations import add_job, setup_profile

TEST_KEY = "pro-test-key-for-automated-tests-only-0123456789"  # secret-scan: ignore
ACTIVATE = "/api/v1/pro-test-access/activate"
STATUS = "/api/v1/pro-test-access"
TM_PATH = "/api/v2/jobs/search"


@pytest.fixture(autouse=True)
def pro_settings():
    s = get_settings()
    s.PRO_TEST_ACCESS_ENABLED = True
    s.PRO_TEST_ACCESS_KEY = SecretStr(TEST_KEY)
    s.PRO_TEST_ACCESS_DURATION_DAYS = 30
    s.REMOTE_JOBS_PRO_ONLY = True
    return s


@pytest.fixture
def pro_clock(clock, monkeypatch):
    """The shared billing clock, also driving the Pro test access expiry."""
    monkeypatch.setattr(pro_access, "utcnow", clock.now)
    return clock


def params_of(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(str(request.url)).query).items()}


def calls(upstream, path_start: str) -> list[httpx.Request]:
    return [r for r in upstream.requests if r.url.path.startswith(path_start)]


async def activate(client, headers, key: str = TEST_KEY, **extra) -> httpx.Response:
    return await client.post(ACTIVATE, headers=headers, json={"test_key": key, **extra})


async def tester(client, user_factory, role: UserRole = UserRole.JOB_SEEKER):
    """A signed-in account with active Pro test access."""
    user, headers = await user_factory(role)
    r = await activate(client, headers)
    assert r.status_code == 200, r.text
    return user, headers


async def search(client, headers, **params) -> httpx.Response:
    return await client.get("/api/v1/jobs/search", headers=headers, params={"query": "Python Developer", **params})


def pro_required(r: httpx.Response) -> bool:
    return r.status_code == 403 and r.json()["error"]["code"] == "PRO_FEATURE_REQUIRED"


async def grant_count(db) -> int:
    return int(await db.scalar(select(func.count()).select_from(ProTestAccess)))


# ============================================================================ activation
async def test_activation_grants_pro_and_never_echoes_the_key(client, db, user_factory, caplog):
    user, headers = await user_factory()
    r = await activate(client, headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["active"] is True and data["access_type"] == "pro_test" and data["test_access_enabled"] is True
    assert data["expires_at"] is not None and data["revoked_at"] is None
    assert TEST_KEY not in r.text and TEST_KEY not in caplog.text
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["active"] is True and status["is_pro"] is True and status["pro_source"] == "test_access"
    row = await db.scalar(select(ProTestAccess).where(ProTestAccess.user_id == user.id))
    assert row is not None and row.revoked_at is None
    assert TEST_KEY not in repr(row.__dict__)  # the key is never stored
    actions = (await db.scalars(select(AdminAuditLog.action))).all()
    assert "pro_test_access.activate" in actions


async def test_activation_is_idempotent_one_row_per_user(client, db, user_factory):
    _, headers = await user_factory()
    assert (await activate(client, headers)).status_code == 200
    assert (await activate(client, headers)).status_code == 200
    assert await grant_count(db) == 1


@pytest.mark.parametrize("key", ["wrong-key-wrong-key-wrong-key-wrong", TEST_KEY[:-1], TEST_KEY + "x", "x"])
async def test_incorrect_keys_are_rejected(client, db, user_factory, key):
    _, headers = await user_factory()
    r = await activate(client, headers, key)
    assert r.status_code == 403 and r.json()["error"]["code"] == "INVALID_PRO_TEST_KEY"
    assert key not in r.text
    assert await grant_count(db) == 0
    assert (await client.get(STATUS, headers=headers)).json()["data"]["is_pro"] is False


async def test_surrounding_whitespace_in_key_is_ignored(client, user_factory):
    _, headers = await user_factory()
    assert (await activate(client, headers, f"  {TEST_KEY}\n")).status_code == 200


async def test_rejected_when_test_access_disabled(client, db, user_factory, pro_settings):
    pro_settings.PRO_TEST_ACCESS_ENABLED = False
    _, headers = await user_factory()
    r = await activate(client, headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PRO_TEST_ACCESS_DISABLED"
    assert await grant_count(db) == 0


@pytest.mark.parametrize("key", [None, "", "too-short-key"])
async def test_not_configured_key_returns_503(client, db, user_factory, pro_settings, key):
    pro_settings.PRO_TEST_ACCESS_KEY = SecretStr(key) if key is not None else None
    _, headers = await user_factory()
    for submitted in (TEST_KEY, "too-short-key", "x"):
        r = await activate(client, headers, submitted)
        assert r.status_code == 503 and r.json()["error"]["code"] == "pro_test_access_not_configured"
    assert await grant_count(db) == 0


async def test_disabling_the_flag_switches_off_existing_grants(client, db, jsearch, user_factory, pro_settings):
    _, headers = await tester(client, user_factory)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("r", job_is_remote=True)])))
    assert (await search(client, headers, remote_jobs_only="true")).status_code == 200
    pro_settings.PRO_TEST_ACCESS_ENABLED = False
    assert pro_required(await search(client, headers, remote_jobs_only="true"))
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["active"] is False and status["is_pro"] is False and status["test_access_enabled"] is False
    assert await grant_count(db) == 1  # kept, just not used; turning the flag back on restores it
    pro_settings.PRO_TEST_ACCESS_ENABLED = True
    assert (await search(client, headers, remote_jobs_only="true")).status_code == 200


async def test_requires_authentication(client):
    assert (await client.post(ACTIVATE, json={"test_key": TEST_KEY})).status_code == 401
    assert (await client.get(STATUS)).status_code == 401
    assert (await client.delete(STATUS)).status_code == 401


@pytest.mark.parametrize("extra", [{"is_pro": True}, {"pro": True}, {"user_id": "00000000-0000-0000-0000-000000000000"},
                                   {"access_type": "subscription"}])
async def test_client_controlled_fields_are_refused(client, db, user_factory, extra):
    _, headers = await user_factory()
    r = await activate(client, headers, **extra)
    assert r.status_code == 422
    assert await grant_count(db) == 0
    # ... and without a key no field can grant Pro.
    r = await client.post(ACTIVATE, headers=headers, json=extra)
    assert r.status_code == 422 and await grant_count(db) == 0


async def test_activation_is_rate_limited_per_account(client, db, user_factory, pro_settings):
    pro_settings.RATE_LIMIT_AUTH_PER_MINUTE = 1000  # isolate the per-account limit from the per-IP one
    _, headers = await user_factory()
    for _ in range(pro_access.ACTIVATION_ATTEMPTS_PER_WINDOW):
        assert (await activate(client, headers, "wrong-key-wrong-key-wrong-key")).status_code == 403
    r = await activate(client, headers)  # even the right key is throttled now
    assert r.status_code == 429 and await grant_count(db) == 0


async def test_activation_is_rate_limited_per_ip(client, db, user_factory, pro_settings):
    pro_settings.RATE_LIMIT_AUTH_PER_MINUTE = 3
    statuses = []
    for _ in range(4):  # different accounts, same client IP
        _, headers = await user_factory()
        statuses.append((await activate(client, headers, "wrong-key-wrong-key-wrong-key")).status_code)
    assert statuses == [403, 403, 403, 429]


async def test_test_access_expires(client, db, jsearch, user_factory, pro_clock, pro_settings):
    pro_settings.PRO_TEST_ACCESS_DURATION_DAYS = 2
    _, headers = await tester(client, user_factory)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("r", job_is_remote=True)])))
    assert (await search(client, headers, remote_jobs_only="true")).status_code == 200
    pro_clock.advance(days=2, seconds=1)
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["active"] is False and status["is_pro"] is False
    assert (await activate(client, headers)).status_code == 200  # renewable with the key while enabled
    assert (await client.get(STATUS, headers=headers)).json()["data"]["active"] is True


async def test_zero_duration_means_no_expiry(client, user_factory, pro_clock, pro_settings):
    pro_settings.PRO_TEST_ACCESS_DURATION_DAYS = 0
    _, headers = await tester(client, user_factory)
    pro_clock.advance(days=400)
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["expires_at"] is None and status["active"] is True


# ============================================================================ revocation
async def test_user_can_turn_off_own_test_access(client, db, jsearch, user_factory):
    _, headers = await tester(client, user_factory)
    r = await client.delete(STATUS, headers=headers)
    assert r.status_code == 200 and r.json()["data"]["active"] is False and r.json()["data"]["revoked_by"] == "self"
    assert pro_required(await search(client, headers, remote_jobs_only="true"))
    assert (await activate(client, headers)).status_code == 200  # self-revocation never blocks


async def test_admin_revokes_and_blocks_reactivation(client, db, jsearch, user_factory):
    user, headers = await tester(client, user_factory)
    _, admin = await user_factory(UserRole.ADMIN)
    path = f"/api/v1/admin/users/{user.id}/pro-test-access"
    assert (await client.get(path, headers=admin)).json()["data"]["active"] is True
    r = await client.delete(path, headers=admin)
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["active"] is False and data["revoked_by"] == "admin" and data["reactivation_blocked"] is True
    assert pro_required(await search(client, headers, remote_jobs_only="true"))  # effective on the next request
    r = await activate(client, headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PRO_TEST_ACCESS_REVOKED"
    row = await db.scalar(select(ProTestAccess).where(ProTestAccess.user_id == user.id))
    await db.refresh(row)
    assert row.revoked_at is not None and row.reactivation_blocked is True  # the refused attempt changed nothing
    actions = (await db.scalars(select(AdminAuditLog.action))).all()
    assert "pro_test_access.revoke" in actions
    # Lifting the block lets the user re-activate with the key.
    assert (await client.delete(path, headers=admin, params={"block_reactivation": "false"})).status_code == 200
    assert (await activate(client, headers)).status_code == 200


async def test_admin_revoke_without_block(client, user_factory):
    user, headers = await tester(client, user_factory)
    _, admin = await user_factory(UserRole.ADMIN)
    path = f"/api/v1/admin/users/{user.id}/pro-test-access"
    r = await client.delete(path, headers=admin, params={"block_reactivation": "false"})
    assert r.json()["data"]["reactivation_blocked"] is False
    assert (await activate(client, headers)).status_code == 200


async def test_admin_endpoints_404_for_unknown_user_or_no_grant(client, user_factory):
    _, admin = await user_factory(UserRole.ADMIN)
    other, _ = await user_factory()
    unknown = "00000000-0000-0000-0000-000000000001"
    assert (await client.get(f"/api/v1/admin/users/{unknown}/pro-test-access", headers=admin)).status_code == 404
    r = await client.delete(f"/api/v1/admin/users/{other.id}/pro-test-access", headers=admin)
    assert r.status_code == 404 and r.json()["error"]["code"] == "pro_test_access_not_found"


async def test_one_user_cannot_activate_or_revoke_for_another(client, db, user_factory):
    a, headers_a = await tester(client, user_factory)
    b, headers_b = await user_factory()
    # Non-admins cannot use the admin endpoints at all.
    for method in ("get", "delete"):
        r = await getattr(client, method)(f"/api/v1/admin/users/{a.id}/pro-test-access", headers=headers_b)
        assert r.status_code == 403
    # Self-service endpoints only ever act on the caller: B has nothing to revoke, A keeps access.
    assert (await client.delete(STATUS, headers=headers_b)).status_code == 404
    assert (await client.get(STATUS, headers=headers_a)).json()["data"]["active"] is True
    # B activating (even naming A) only creates B's own grant.
    assert (await activate(client, headers_b, user_id=str(a.id))).status_code == 422
    assert (await activate(client, headers_b)).status_code == 200
    rows = (await db.scalars(select(ProTestAccess.user_id))).all()
    assert sorted(map(str, rows)) == sorted([str(a.id), str(b.id)])
    # A turning theirs off leaves B untouched.
    await client.delete(STATUS, headers=headers_a)
    assert (await client.get(STATUS, headers=headers_b)).json()["data"]["active"] is True



async def test_self_revoke_after_admin_revoke_keeps_admin_revocation(client, db, user_factory):
    """Regression: the user's own "turn off" after an admin revocation is a no-op."""
    user, headers = await tester(client, user_factory)
    admin_user, admin = await user_factory(UserRole.ADMIN)
    path = f"/api/v1/admin/users/{user.id}/pro-test-access"
    assert (await client.delete(path, headers=admin)).status_code == 200  # block_reactivation defaults to true
    row = await db.scalar(select(ProTestAccess).where(ProTestAccess.user_id == user.id))
    await db.refresh(row)
    admin_revoked_at = row.revoked_at
    audit_before = int(await db.scalar(select(func.count()).select_from(AdminAuditLog).where(
        AdminAuditLog.action == "pro_test_access.revoke")))

    r = await client.delete(STATUS, headers=headers)
    assert r.status_code == 200, r.text
    data = r.json()["data"]
    assert data["active"] is False and data["revoked_by"] == "admin" and data["reactivation_blocked"] is True

    await db.refresh(row)
    assert row.revoked_by == "admin" and row.revoked_by_user_id == admin_user.id
    assert row.revoked_at == admin_revoked_at and row.reactivation_blocked is True
    # No new (misleading) self-revocation entry in the audit log.
    revokes = (await db.scalars(select(AdminAuditLog).where(AdminAuditLog.action == "pro_test_access.revoke"))).all()
    assert len(revokes) == audit_before == 1
    assert revokes[0].actor_user_id == admin_user.id
    # The block still holds.
    r = await activate(client, headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "PRO_TEST_ACCESS_REVOKED"


async def test_revoke_audit_records_stored_state(client, db, user_factory):
    """Admin and self revocations write the real before/after state to the audit log."""
    user, headers = await tester(client, user_factory)
    assert (await client.delete(STATUS, headers=headers)).status_code == 200
    assert (await client.delete(STATUS, headers=headers)).status_code == 200  # already off: no second entry
    _, admin = await user_factory(UserRole.ADMIN)
    assert (await client.delete(f"/api/v1/admin/users/{user.id}/pro-test-access", headers=admin)).status_code == 200
    revokes = (await db.scalars(select(AdminAuditLog).where(AdminAuditLog.action == "pro_test_access.revoke"))).all()
    assert len(revokes) == 2
    by_self = next(e for e in revokes if e.new_value["revoked_by"] == "self")
    by_admin = next(e for e in revokes if e.new_value["revoked_by"] == "admin")
    assert by_self.new_value == {"revoked_by": "self", "reactivation_blocked": False}
    assert by_self.previous_value["revoked_at"] is None
    assert by_admin.previous_value["revoked_by"] == "self"
    assert by_admin.new_value == {"revoked_by": "admin", "reactivation_blocked": True}


async def test_suspended_user_cannot_activate(client, db, user_factory):
    user, headers = await user_factory(is_active=False)
    r = await activate(client, headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "account_suspended"
    assert await grant_count(db) == 0


async def test_account_deletion_removes_test_access_row(client, supabase, db, user_factory, pro_settings):
    pro_settings.SUPABASE_SERVICE_ROLE_KEY = SecretStr("test-service-role-key")  # as test_account.service_role
    user, headers = await tester(client, user_factory)
    assert await grant_count(db) == 1
    sign_in_ok(supabase, user)
    supabase.add("DELETE", f"/admin/users/{user.id}", httpx.Response(200, json={}))
    r = await client.post(DELETE_ACCOUNT, headers=headers, json={"password": STRONG, "confirmation": "DELETE"})
    assert r.status_code == 200, r.text
    # Removed by the database (ON DELETE CASCADE on pro_test_access.user_id), not by application code.
    assert await grant_count(db) == 0


def test_startup_warns_when_test_access_enabled(pro_settings, caplog):
    import logging

    from app.main import create_app

    with caplog.at_level(logging.WARNING, logger="app.main"):
        create_app(pro_settings)
    messages = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert any("Pro test access: PRO_TEST_ACCESS_ENABLED is true" in m for m in messages)
    assert not any(TEST_KEY in m for m in caplog.messages)  # names only, never the key

    caplog.clear()
    pro_settings.PRO_TEST_ACCESS_ENABLED = False
    with caplog.at_level(logging.WARNING, logger="app.main"):
        create_app(pro_settings)
    assert not any("Pro test access" in r.getMessage() for r in caplog.records)


# ============================================================================ central Pro check
def _decision(**kw) -> subs.AccessDecision:
    base = {"user_id": None, "allowed": True, "access_status": "trial_active", "trial": None,
            "subscription": None, "entitlement_active": False}
    return subs.AccessDecision(**{**base, **kw})


def test_access_decision_pro_sources():
    assert _decision().is_pro is False and _decision().pro_source is None
    assert _decision(access_status="exempt").pro_source == "staff"
    assert _decision(entitlement_active=True, access_status="subscription_active").pro_source == "subscription"
    assert _decision(pro_test_access=True, access_status="pro_test_access").pro_source == "test_access"
    # A paid entitlement is reported as such even when test access is also on.
    both = _decision(entitlement_active=True, pro_test_access=True, access_status="subscription_active")
    assert both.pro_source == "subscription" and both.is_pro


async def test_every_pro_feature_follows_the_central_check(client, db, jsearch, user_factory, monkeypatch):
    """Flip only the central decision and observe every Pro-only feature follow it."""
    _, headers = await user_factory()
    await setup_profile(client, headers)  # recommendations need a profile
    [remote] = await make_jobs(db, 1, is_remote=True)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("r", job_is_remote=True)])))
    probes = {
        "search_filter": lambda: search(client, headers, remote_jobs_only="true"),
        "sharkhire_filter": lambda: client.get("/api/v1/jobs/sharkhire?remote=true", headers=headers),
        "job_details": lambda: client.get(f"/api/v1/jobs/{remote.id}", headers=headers, params={"refresh": "false"}),
        "recommendations": lambda: client.get("/api/v1/recommendations/for-me?remote_only=true", headers=headers),
        "saved_jobs_filter": lambda: client.get("/api/v1/saved-jobs?remote=true", headers=headers),
    }
    for name, probe in probes.items():
        assert pro_required(await probe()), name

    monkeypatch.setattr(subs.AccessDecision, "is_pro", property(lambda self: True))
    for name, probe in probes.items():
        assert (await probe()).status_code == 200, name


async def test_status_endpoints_agree(client, user_factory):
    _, headers = await tester(client, user_factory)
    sub = (await client.get("/api/v1/subscriptions/status", headers=headers)).json()["data"]
    mine = (await client.get(STATUS, headers=headers)).json()["data"]
    assert sub["is_pro"] is mine["is_pro"] is True
    assert sub["pro_source"] == mine["pro_source"] == "test_access"
    assert sub["access_status"] == "pro_test_access"
    assert sub["entitlement_active"] is False  # test access is never presented as a paid subscription


async def test_staff_access(client, jsearch, user_factory):
    _, headers = await user_factory(UserRole.ADMIN)
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["is_pro"] is True and status["pro_source"] == "staff" and status["active"] is False
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("r", job_is_remote=True)])))
    assert (await search(client, headers, remote_jobs_only="true")).status_code == 200


async def test_free_user_still_free(client, jsearch, user_factory):
    _, headers = await user_factory()
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["is_pro"] is False and status["pro_source"] is None and status["active"] is False
    assert pro_required(await search(client, headers, remote_jobs_only="true"))


async def test_existing_subscription_path_unchanged(client, db, user_factory):
    user, headers = await user_factory()
    await make_pro(db, user)
    sub = (await client.get("/api/v1/subscriptions/status", headers=headers)).json()["data"]
    assert sub["pro_source"] == "subscription" and sub["entitlement_active"] is True


# ============================================================================ remote filter (Pro)
async def test_pro_tester_remote_filter_both_providers(client, jsearch, techmap, user_factory):
    _, headers = await tester(client, user_factory)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("j-remote", job_is_remote=True)])))
    techmap.add("GET", TM_PATH, httpx.Response(200, json=techmap_page([techmap_job(7, title="Remote Dev", workPlace=["Remote"])])))
    r = await search(client, headers, remote_jobs_only="true")
    assert r.status_code == 200, r.text
    items = r.json()["data"]["items"]
    assert {i["source"] for i in items} == {"jsearch", "techmap"} and all(i["job_is_remote"] for i in items)
    assert params_of(calls(jsearch, "/search")[0])["work_from_home"] == "true"
    assert params_of(calls(techmap, TM_PATH)[0])["workPlace"] == "remote"


async def test_pro_tester_remote_everywhere(client, db, user_factory):
    _, headers = await tester(client, user_factory)
    await setup_profile(client, headers)
    await add_job(db, title="Remote Python Developer", is_remote=True)
    [remote] = await make_jobs(db, 1, source=JobSource.TECHMAP, is_remote=True)
    assert (await client.get(f"/api/v1/jobs/{remote.id}", headers=headers, params={"refresh": "false"})).status_code == 200
    assert (await client.post(f"/api/v1/saved-jobs/{remote.id}", headers=headers, json={})).status_code == 201
    assert (await client.get("/api/v1/saved-jobs?remote=true", headers=headers)).status_code == 200
    assert (await client.get("/api/v1/jobs/sharkhire?remote=true", headers=headers)).status_code == 200
    r = await client.get("/api/v1/recommendations/for-me?remote_only=true", headers=headers)
    assert r.status_code == 200 and all(i["job"]["job_is_remote"] for i in r.json()["data"]["items"])


async def test_free_user_cannot_bypass_remote_restriction(client, jsearch, techmap, user_factory):
    _, headers = await user_factory()
    for params in ({"remote_jobs_only": "true"}, {"remote_jobs_only": "1", "is_pro": "true", "pro_source": "test_access"}):
        r = await client.get("/api/v1/jobs/search", headers={**headers, "X-Pro-Test-Key": TEST_KEY},
                             params={"query": "Python Developer", **params})
        assert pro_required(r)
    assert not calls(jsearch, "/search") and not calls(techmap, TM_PATH)  # refused before any provider call


# ============================================================================ unlimited worldwide search (Pro)
async def test_pro_tester_unlimited_searches_beyond_trial(client, jsearch, techmap, user_factory, pro_clock, pro_settings):
    """Many successful searches over many days, also after the 3-day trial ended: no daily,
    monthly or search-count cap applies to Pro. (The per-minute anti-abuse limits apply to every
    account and are raised here only so the burst does not trip them.)"""
    pro_settings.RATE_LIMIT_SEARCH_PER_MINUTE = 10_000
    pro_settings.JSEARCH_GLOBAL_CALLS_PER_MINUTE = 10_000
    pro_settings.TECHMAP_CALLS_PER_MINUTE = 10_000
    pro_settings.PRO_TEST_ACCESS_DURATION_DAYS = 0
    _, headers = await tester(client, user_factory)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("j1")])))
    techmap.add("GET", TM_PATH, httpx.Response(200, json=techmap_page([techmap_job(1)])))
    total = 0
    for day in range(5):  # past the trial (3 days) and beyond any daily window
        for i in range(12):
            r = await search(client, headers, query=f"Developer day{day} n{i}")
            assert r.status_code == 200, (day, i, r.text)
            total += 1
        pro_clock.advance(days=1)
    assert total == 60
    assert len(calls(jsearch, "/search")) == 60 and len(calls(techmap, TM_PATH)) == 60  # live searches, not cache


@pytest.mark.parametrize(("country", "city"), [
    ("us", "New York"), ("gb", "London"), ("de", "Berlin"), ("ae", "Dubai"), ("ca", "Toronto"),
    ("au", "Sydney"), ("sg", None), ("in", None), ("pk", "Karachi"),
])
async def test_pro_tester_searches_worldwide(client, jsearch, techmap, user_factory, country, city):
    _, headers = await tester(client, user_factory)
    job = raw_job("w1", job_country=country.upper(), job_city=city, job_location=city)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([job])))
    techmap.add("GET", TM_PATH, httpx.Response(200, json=techmap_page([])))
    params = {"country": country, **({"city": city} if city else {})}
    r = await search(client, headers, **params)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["pagination"]["country"] == country
    assert params_of(calls(jsearch, "/search")[0])["country"] == country  # sent as asked, never forced to pk
    assert params_of(calls(techmap, TM_PATH)[0])["countryCode"] == country
    assert r.json()["data"]["items"]


async def test_pro_search_country_not_forced_from_user_location(client, jsearch, user_factory, pro_settings):
    pro_settings.JSEARCH_DEFAULT_COUNTRY = ""
    _, headers = await tester(client, user_factory)
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("x")])))
    r = await search(client, headers, location="London")  # a Pakistan-based tester searching the UK
    assert r.status_code == 200
    assert params_of(calls(jsearch, "/search")[0])["country"] == "gb"


async def test_failed_or_invalid_searches_do_not_affect_pro(client, jsearch, user_factory):
    _, headers = await tester(client, user_factory)
    assert (await search(client, headers, query="x")).status_code == 422  # invalid input
    assert (await search(client, headers, country="zzz")).status_code == 422
    jsearch.add("GET", "/search-v2", httpx.Response(500, json={"message": "provider down"}))
    failed = await search(client, headers, query="Provider Failure Search")
    assert failed.status_code in (200, 502, 503)  # provider failure is reported, not a Pro problem
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("ok", job_is_remote=True)])))
    r = await search(client, headers, query="After Failure Search", remote_jobs_only="true")
    assert r.status_code == 200 and r.json()["data"]["items"]
    status = (await client.get(STATUS, headers=headers)).json()["data"]
    assert status["active"] is True and status["is_pro"] is True


async def test_pro_tester_not_blocked_by_paywall_after_trial(client, jsearch, user_factory, pro_clock):
    _, headers = await tester(client, user_factory)
    pro_clock.advance(days=10)  # the 3-day trial is long over
    jsearch.add("GET", "/search-v2", httpx.Response(200, json=search_payload([raw_job("t")])))
    assert (await search(client, headers)).status_code == 200
    assert (await client.get("/api/v1/profile/me", headers=headers)).status_code != 403
