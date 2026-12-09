"""Permanent account deletion: partial failures, orphaned files, Auth verification, maintenance.

Builds on ``tests/test_account.py`` (happy path, password, confirmation, duplicates, concurrency).
Supabase Auth and Storage are mocked (MockTransport / local storage): these tests prove what the
backend does and in which order; they do not touch a real Supabase project.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, update

from app.core.config import get_settings
from app.models.account_deletion import DeletedAccount
from app.models.application import Application, SavedJob
from app.models.base import utcnow
from app.models.profile import CVExtractedData, UserCV, UserProfile
from app.models.recommendation import UserRecommendationPreferences
from app.models.user import User, UserRole
from app.services import account_deletion
from app.services.storage.base import StorageError
from app.services.storage.local import LocalStorage
from app.services.supabase_auth import SupabaseAuthClient
from tests.documents import make_image, make_pdf
from tests.test_account import DELETE, count, requests_to, seed_account, sign_in_ok, storage_files
from tests.test_auth import STRONG

BODY = {"password": STRONG, "confirmation": "DELETE", "acknowledged": True}


@pytest.fixture(autouse=True)
def service_role_key() -> None:
    get_settings().SUPABASE_SERVICE_ROLE_KEY = SecretStr("test-service-role-key")


def plant(bucket: str, path: str) -> Path:
    """An object no database row points to (e.g. left by an upload whose database write failed)."""
    target = Path(get_settings().LOCAL_STORAGE_DIR) / bucket / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"orphan")
    return target


async def other_user_with_data(client, user_factory) -> tuple[User, dict[str, str]]:
    other, headers = await user_factory()
    r = await client.post("/api/v1/cv/upload", headers=headers, files={"file": ("cv.pdf", make_pdf(), "application/pdf")})
    assert r.status_code == 201, r.text
    r = await client.post("/api/v1/profile/me/photo", headers=headers, files={"file": ("me.png", make_image(), "image/png")})
    assert r.status_code == 200, r.text
    return other, headers


async def reload(db, user_id: uuid.UUID) -> User | None:
    return await db.get(User, user_id, populate_existing=True)


# ---------------------------------------------------------------- complete deletion
async def test_complete_deletion_storage_database_and_auth(client, supabase, db, user_factory):
    seed = await seed_account(client, db, user_factory, supabase)
    user, headers = seed["user"], seed["headers"]
    s = get_settings()
    db.add(UserRecommendationPreferences(user_id=user.id))
    await db.commit()
    orphan_cv = plant(s.SUPABASE_STORAGE_CV_BUCKET, f"cvs/{user.id}/{uuid.uuid4().hex}.pdf")
    orphan_photo = plant(s.SUPABASE_STORAGE_MEDIA_BUCKET, f"avatars/{user.id}/{uuid.uuid4().hex}.png")
    other, other_headers = await other_user_with_data(client, user_factory)
    other_files = storage_files(other.id)
    assert len(other_files) == 2 and len(storage_files(user.id)) == 4
    cv_ids = list((await db.execute(select(UserCV.id).where(UserCV.user_id == user.id))).scalars())
    assert cv_ids

    sign_in_ok(supabase, user)
    supabase.add("DELETE", f"/admin/users/{user.id}", httpx.Response(200, json={}))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 200, r.text
    assert r.json()["data"]["deleted"] is True and r.json()["data"]["storage_objects_deleted"] == 4

    # Storage: referenced and orphaned files gone; the other user's files untouched.
    assert storage_files(user.id) == [] and not orphan_cv.exists() and not orphan_photo.exists()
    assert all(p.exists() for p in other_files)
    # Supabase Auth: deleted with the service-role key, then verified gone.
    [deleted] = requests_to(supabase, "DELETE", "/admin/users/")
    [verified] = requests_to(supabase, "GET", "/admin/users/")
    assert verified.url.path == f"/auth/v1/admin/users/{user.id}"
    for request in (deleted, verified):
        assert request.headers["Authorization"] == "Bearer test-service-role-key"
    # Database: user-owned rows gone, tombstone written.
    assert await reload(db, user.id) is None
    assert await db.get(DeletedAccount, user.id, populate_existing=True) is not None
    for model, col in ((UserProfile, UserProfile.user_id), (UserCV, UserCV.user_id), (SavedJob, SavedJob.user_id),
                       (Application, Application.user_id),
                       (UserRecommendationPreferences, UserRecommendationPreferences.user_id)):
        assert await count(db, model, col == user.id) == 0, model.__tablename__
    assert await count(db, CVExtractedData, CVExtractedData.cv_id.in_(cv_ids)) == 0
    # The other user's account and data are intact and usable.
    assert (await reload(db, other.id)).is_active
    assert await count(db, UserCV, UserCV.user_id == other.id) == 1
    assert await count(db, UserProfile, UserProfile.user_id == other.id) == 1
    assert (await client.get("/api/v1/cv", headers=other_headers)).status_code == 200

    # Signing in again fails: Supabase no longer knows the user (mocked like the real response).
    supabase.add("POST", "grant_type=password", httpx.Response(400, json={"error_code": "invalid_credentials",
                                                                          "msg": "Invalid login credentials"}))
    r = await client.post("/api/v1/auth/login", json={"email": user.email, "password": STRONG})
    assert r.status_code == 401 and "access_token" not in r.text
    # An access token issued before the deletion cannot use or re-create the account.
    r = await client.get("/api/v1/auth/me", headers=headers)
    assert r.status_code == 401 and r.json()["error"]["code"] == "account_deleted"
    assert await reload(db, user.id) is None
    # Repeating the request is harmless.
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 401 and r.json()["error"]["code"] == "account_deleted"
    assert len(requests_to(supabase, "DELETE", "/admin/users/")) == 1


@pytest.mark.parametrize(("body", "code"), [
    ({**BODY, "acknowledged": False}, "acknowledgement_required"),
    ({**BODY, "confirmation": "delete"}, "confirmation_required"),
    ({**BODY, "confirmation": "DELETE "}, "confirmation_required"),
    ({**BODY, "confirmation": ""}, "confirmation_required"),
])
async def test_checkbox_and_typed_confirmation_are_enforced_server_side(client, supabase, db, user_factory, body, code):
    user, headers = await user_factory()
    r = await client.post(DELETE, headers=headers, json=body)
    assert r.status_code == 422 and r.json()["error"]["code"] == code
    assert not supabase.requests  # password not even checked
    assert (await reload(db, user.id)).is_active


async def test_missing_password_is_rejected(client, supabase, user_factory):
    _, headers = await user_factory()
    r = await client.post(DELETE, headers=headers, json={"confirmation": "DELETE", "acknowledged": True})
    assert r.status_code == 422 and not supabase.requests


async def test_wrong_password_never_logged(client, supabase, db, user_factory, caplog):
    user, headers = await user_factory()
    supabase.add("POST", "grant_type=password", httpx.Response(400, json={"error_code": "invalid_credentials"}))
    r = await client.post(DELETE, headers=headers, json={**BODY, "password": "Wr0ngSecret!x"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "invalid_password"
    assert "Wr0ngSecret!x" not in caplog.text and "Wr0ngSecret!x" not in r.text
    assert not requests_to(supabase, "DELETE", "/admin/users/")
    assert (await reload(db, user.id)).is_active


async def test_user_can_only_delete_their_own_account(client, supabase, db, user_factory):
    """The account comes from the access token; nothing in the request can name another user."""
    user, headers = await user_factory()
    victim, _ = await user_factory()
    sign_in_ok(supabase, user)
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))
    r = await client.post(DELETE, headers=headers, json={**BODY, "user_id": str(victim.id), "email": victim.email})
    assert r.status_code == 200
    [deleted] = requests_to(supabase, "DELETE", "/admin/users/")
    assert deleted.url.path.endswith(str(user.id))
    assert (await reload(db, victim.id)).is_active


# ---------------------------------------------------------------- partial failures
async def test_storage_failure_midway_keeps_account_locked_then_retry_completes(
    client, supabase, db, user_factory, monkeypatch
):
    seed = await seed_account(client, db, user_factory, supabase)
    user, headers = seed["user"], seed["headers"]
    sign_in_ok(supabase, user)
    real_delete = LocalStorage.delete
    calls = {"n": 0}

    async def second_fails(self: LocalStorage, bucket: str, path: str) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise StorageError()
        await real_delete(self, bucket, path)

    monkeypatch.setattr(LocalStorage, "delete", second_fails)
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 500 and r.json()["error"]["code"] == "account_deletion_incomplete"
    assert not requests_to(supabase, "DELETE", "/admin/users/")  # Auth untouched
    locked = await reload(db, user.id)
    assert locked.is_active is False and locked.suspended_reason == account_deletion.PENDING_MARKER
    assert (await client.get("/api/v1/cv", headers=headers)).status_code == 403  # not usable half-deleted

    monkeypatch.setattr(LocalStorage, "delete", real_delete)
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))
    password_checks = len(requests_to(supabase, "POST", "grant_type=password"))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 200, r.text
    assert len(requests_to(supabase, "POST", "grant_type=password")) == password_checks  # resumed, no re-check
    assert storage_files(user.id) == [] and await reload(db, user.id) is None


async def test_first_storage_failure_leaves_account_unchanged(client, supabase, db, user_factory, monkeypatch):
    seed = await seed_account(client, db, user_factory, supabase)
    user, headers = seed["user"], seed["headers"]
    sign_in_ok(supabase, user)

    async def broken(*_a: Any, **_k: Any) -> None:
        raise StorageError()

    monkeypatch.setattr(LocalStorage, "delete", broken)
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 503 and r.json()["error"]["code"] == "storage_unavailable"
    fresh = await reload(db, user.id)
    assert fresh.is_active and fresh.suspended_reason is None
    assert len(storage_files(user.id)) == 2


async def test_listing_failure_leaves_account_unchanged(client, supabase, db, user_factory, monkeypatch):
    seed = await seed_account(client, db, user_factory, supabase)
    user, headers = seed["user"], seed["headers"]
    sign_in_ok(supabase, user)

    async def broken(*_a: Any, **_k: Any) -> list[str]:
        raise StorageError()

    monkeypatch.setattr(LocalStorage, "list_folder", broken)
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 503
    assert (await reload(db, user.id)).is_active and len(storage_files(user.id)) == 2


async def test_auth_failure_after_files_deleted_keeps_account_locked(client, supabase, db, user_factory):
    seed = await seed_account(client, db, user_factory, supabase)
    user, headers = seed["user"], seed["headers"]
    sign_in_ok(supabase, user)
    supabase.add("DELETE", "/admin/users/", httpx.Response(500, json={"msg": "db error"}))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 500 and r.json()["error"]["code"] == "account_deletion_incomplete"
    assert "test-service-role-key" not in r.text
    assert storage_files(user.id) == []
    locked = await reload(db, user.id)
    assert locked.is_active is False and locked.suspended_reason == account_deletion.PENDING_MARKER

    supabase.routes.clear()
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 200 and await reload(db, user.id) is None


async def test_auth_user_still_present_is_not_reported_as_deleted(client, supabase, db, user_factory):
    user, headers = await user_factory()
    sign_in_ok(supabase, user)
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))
    supabase.add("GET", f"/admin/users/{user.id}", httpx.Response(200, json={"id": str(user.id)}))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 500 and r.json()["error"]["code"] == "account_deletion_incomplete"
    locked = await reload(db, user.id)
    assert locked is not None and locked.suspended_reason == account_deletion.PENDING_MARKER
    assert await db.get(DeletedAccount, user.id) is None  # no tombstone before Auth deletion is confirmed

    supabase.routes.clear()
    supabase.add("DELETE", "/admin/users/", httpx.Response(404, json={"error_code": "user_not_found"}))
    r = await client.post(DELETE, headers=headers, json=BODY)
    assert r.status_code == 200 and await reload(db, user.id) is None


# ---------------------------------------------------------------- maintenance completes abandoned deletions
async def make_pending(db, user: User, stale: bool) -> None:
    at = utcnow() - (account_deletion.STALE_LOCK + timedelta(minutes=1) if stale else timedelta(seconds=5))
    await db.execute(update(User).where(User.id == user.id)
                     .values(is_active=False, suspended_reason=account_deletion.PENDING_MARKER, updated_at=at))
    await db.commit()


async def test_maintenance_completes_only_abandoned_deletions(client, supabase, db, user_factory):
    abandoned, _ = await other_user_with_data(client, user_factory)
    recent, _ = await user_factory()
    active, _ = await other_user_with_data(client, user_factory)
    admin, _ = await user_factory(UserRole.ADMIN)
    suspended, _ = await user_factory()
    await make_pending(db, abandoned, stale=True)
    await make_pending(db, recent, stale=False)
    await make_pending(db, admin, stale=True)
    await db.execute(update(User).where(User.id == suspended.id).values(is_active=False, suspended_reason="abuse"))
    await db.commit()
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))

    result = await account_deletion.complete_pending_deletions(db, SupabaseAuthClient(), LocalStorage())
    assert result == {"completed": 1, "failed": 0}
    [deleted] = requests_to(supabase, "DELETE", "/admin/users/")
    assert deleted.url.path.endswith(str(abandoned.id))
    assert await reload(db, abandoned.id) is None and storage_files(abandoned.id) == []
    for kept in (recent, active, admin, suspended):
        assert await reload(db, kept.id) is not None
    assert len(storage_files(active.id)) == 2


async def test_maintenance_failure_keeps_account_locked_for_next_run(client, supabase, db, user_factory):
    user, _ = await user_factory()
    user_id = user.id  # the rollback after the failure expires loaded objects
    await make_pending(db, user, stale=True)
    supabase.add("DELETE", "/admin/users/", httpx.Response(500, json={"msg": "down"}))
    result = await account_deletion.complete_pending_deletions(db, SupabaseAuthClient(), LocalStorage())
    assert result == {"completed": 0, "failed": 1}
    locked = await reload(db, user_id)
    assert locked.suspended_reason == account_deletion.PENDING_MARKER and not locked.is_active

    supabase.routes.clear()
    supabase.add("DELETE", "/admin/users/", httpx.Response(200, json={}))
    assert await account_deletion.complete_pending_deletions(db, SupabaseAuthClient(), LocalStorage()) == {
        "completed": 1, "failed": 0}


# ---------------------------------------------------------------- Supabase Storage folder listing
async def test_supabase_storage_lists_folder_with_paging():
    from app.services.http import set_http_client
    from app.services.storage.supabase import SupabaseStorage

    s = get_settings()
    s.SUPABASE_URL = "https://project.supabase.co"
    owner = uuid.uuid4()
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert request.url.path == "/storage/v1/object/list/cvs"
        assert request.headers["Authorization"] == "Bearer test-service-role-key"
        if body["offset"] == 0:
            items = [{"name": f"{i:032x}.pdf", "id": str(uuid.uuid4())} for i in range(1000)]
            return httpx.Response(200, json=items)
        return httpx.Response(200, json=[{"name": "last.pdf", "id": "x"}, {"name": "subfolder", "id": None}])

    set_http_client("supabase_storage", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    paths = await SupabaseStorage().list_folder("cvs", f"cvs/{owner}/")
    assert len(paths) == 1001 and paths[-1] == f"cvs/{owner}/last.pdf"
    assert all(p.startswith(f"cvs/{owner}/") for p in paths)
    assert [b["offset"] for b in seen] == [0, 1000] and seen[0]["prefix"] == f"cvs/{owner}"


async def test_supabase_storage_list_failure_is_a_storage_error():
    from app.services.http import set_http_client
    from app.services.storage.supabase import SupabaseStorage

    get_settings().SUPABASE_URL = "https://project.supabase.co"
    set_http_client("supabase_storage", httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(500, json={"message": "boom"}))))
    with pytest.raises(StorageError):
        await SupabaseStorage().list_folder("cvs", "cvs/x")
