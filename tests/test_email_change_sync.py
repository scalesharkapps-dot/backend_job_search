"""M5: an e-mail change made in Supabase reaches the local user only through a verified token.

The backend has no e-mail-change endpoint: the app changes the address with Supabase Auth, and
Supabase confirms it by e-mail. Afterwards the user's access tokens carry the new ``email`` claim
and ``sync_user`` mirrors it into ``users.email`` on the next authenticated request.
"""

from __future__ import annotations

import uuid

import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from sqlalchemy import select

from app.models.user import User, UserRole
from tests.conftest import auth_header, make_token

ME = "/api/v1/auth/me"
OLD = "old.address@example.com"


async def stored_email(db, user_id: uuid.UUID) -> str:
    db.expire_all()
    return (await db.execute(select(User.email).where(User.id == user_id))).scalar_one()


@pytest.fixture
async def user(user_factory) -> User:
    account, _ = await user_factory(UserRole.JOB_SEEKER, email=OLD)
    return account


async def test_verified_token_with_new_email_updates_local_user(client, db, user):
    token = make_token(user.id, email="New.Address@Example.com")
    r = await client.get(ME, headers=auth_header(token))
    assert r.status_code == 200
    assert r.json()["data"]["email"] == "new.address@example.com"  # normalised to lower case
    assert await stored_email(db, user.id) == "new.address@example.com"
    # Nothing else about the account changes.
    data = r.json()["data"]
    assert (data["role"], data["is_active"], data["email_verified"]) == ("job_seeker", True, True)


async def test_request_fields_cannot_change_the_email(client, db, user):
    headers = auth_header(make_token(user.id, email=OLD))
    r = await client.patch("/api/v1/profile/me", headers=headers, json={"email": "attacker@example.com"})
    assert r.status_code == 422  # e-mail is not an editable profile field
    r = await client.get(ME, headers={**headers, "X-User-Email": "attacker@example.com"},
                         params={"email": "attacker@example.com"})
    assert r.status_code == 200 and r.json()["data"]["email"] == OLD
    assert await stored_email(db, user.id) == OLD


@pytest.mark.parametrize("token_kwargs", [
    {"key": ec.generate_private_key(ec.SECP256R1())},  # forged signature
    {"expires_in": -60},  # expired
    {"issuer": "https://evil.example/auth/v1"},  # another issuer
    {"audience": "anon"},  # wrong audience
    {"role": "service_role"},  # not an end-user session
], ids=["bad-signature", "expired", "wrong-issuer", "wrong-audience", "service-role"])
async def test_invalid_token_never_updates_email(client, db, user, token_kwargs):
    token = make_token(user.id, email="hijacked@example.com", **token_kwargs)
    assert (await client.get(ME, headers=auth_header(token))).status_code == 401
    assert await stored_email(db, user.id) == OLD


@pytest.mark.parametrize("claims", [{"drop": ("email",)}, {"extra": {"email": ""}}, {"extra": {"email": None}}],
                         ids=["missing", "empty", "null"])
async def test_missing_email_claim_keeps_local_email(client, db, user, claims):
    r = await client.get(ME, headers=auth_header(make_token(user.id, **claims)))
    assert r.status_code == 200 and r.json()["data"]["email"] == OLD
    assert await stored_email(db, user.id) == OLD


async def test_other_users_token_cannot_change_this_email(client, db, user, user_factory):
    other, _ = await user_factory(UserRole.JOB_SEEKER, email="other@example.com")
    user_id, other_id = user.id, other.id  # captured before the session is expired
    await client.get(ME, headers=auth_header(make_token(other_id, email="other.renamed@example.com")))
    assert await stored_email(db, user_id) == OLD
    assert await stored_email(db, other_id) == "other.renamed@example.com"


async def test_unchanged_email_and_case_only_difference(client, db, user):
    assert (await client.get(ME, headers=auth_header(make_token(user.id, email=OLD.upper())))).status_code == 200
    assert await stored_email(db, user.id) == OLD
