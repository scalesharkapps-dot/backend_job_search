"""Permanent, self-service account deletion.

Order of operations (designed for safe retries and no orphaned personal data):

1. **Re-authenticate** with the current password (skipped only when an earlier
   attempt by the same account already passed it and stopped half-way).
2. **Lock** the local user with an atomic conditional UPDATE (``is_active=false``,
   ``suspended_reason=account_deletion_pending``). Concurrent duplicate requests get
   ``409``; the account cannot be used meanwhile.
3. **Storage**: delete every private file of the account -- the files the database
   references (CVs, profile photo, company logo) and anything else in the account's
   own folders (``cvs/<user>/``, ``avatars/<user>/``, ``logos/<employer>/``).
4. **Supabase Auth**: delete the user with the service-role key (removes sessions and
   refresh tokens), then confirm it is gone. "Already deleted" counts as success.
5. **Database**, one transaction: archive the employer's posted jobs (other users'
   applications stay intact, as in ``delete_job``), delete the e-mail verification
   tracker, write a ``deleted_accounts`` tombstone, delete the ``users`` row (every
   user-owned table cascades; references in shared records are set to NULL).

Failures:

* before anything irreversible happened (re-authentication, listing files, the first
  file deletion, or the Auth deletion itself failing) -> the lock is released and the
  account is unchanged; the user can simply try again;
* after a file or the Auth user was deleted -> the account stays locked (never an
  active account with half its data) and the lock is marked stale so that a retry
  completes the deletion without the password. If the user does not retry,
  ``complete_pending_deletions`` (run by ``python -m app.scripts.maintenance``)
  finishes it: the user already confirmed with their password and "DELETE".
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import timedelta

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, AuthenticationError, PermissionDeniedError, ValidationAppError
from app.models.account_deletion import DeletedAccount
from app.models.application import Application
from app.models.base import utcnow
from app.models.email_verification import EmailVerificationTracker
from app.models.employer import EmployerProfile
from app.models.job import Job, PostingStatus
from app.models.profile import UserCV, UserProfile
from app.models.subscription import Subscription
from app.models.user import User, UserRole
from app.services.storage.base import StorageBackend, StorageError
from app.services.supabase_auth import SupabaseAuthClient

logger = logging.getLogger(__name__)

CONFIRMATION_PHRASE = "DELETE"
PENDING_MARKER = "account_deletion_pending"
STALE_LOCK = timedelta(minutes=5)


@dataclass(frozen=True)
class DeletionResult:
    user_id: uuid.UUID
    storage_objects_deleted: int
    active_store_subscription: bool


async def _reauthenticate(auth: SupabaseAuthClient, user: User, password: str) -> None:
    try:
        payload = await auth.sign_in_with_password(user.email, password)
    except AuthenticationError as exc:
        if exc.code in {"invalid_credentials", "email_not_confirmed"}:
            raise PermissionDeniedError("The password is incorrect.", code="invalid_password") from None
        raise
    session_user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    if str(session_user.get("id")) != str(user.id):
        # The e-mail now belongs to a different Auth user: never act on it.
        raise PermissionDeniedError("Re-authentication failed.", code="invalid_password")
    token = payload.get("access_token")
    if token:
        try:  # the extra session was only needed to prove the password
            await auth.sign_out(token)
        except AppError:
            logger.info("Could not revoke the re-authentication session")


async def _lock(db: AsyncSession, user_id: uuid.UUID) -> bool:
    now = utcnow()
    result = await db.execute(
        update(User)
        .where(
            User.id == user_id,
            or_(
                User.suspended_reason.is_(None),
                User.suspended_reason != PENDING_MARKER,
                User.updated_at < now - STALE_LOCK,
            ),
        )
        .values(is_active=False, suspended_reason=PENDING_MARKER, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return result.rowcount == 1


async def _unlock(db: AsyncSession, user_id: uuid.UUID, was_active: bool, reason: str | None) -> None:
    await db.rollback()
    await db.execute(
        update(User)
        .where(User.id == user_id, User.suspended_reason == PENDING_MARKER)
        .values(is_active=was_active, suspended_reason=reason, updated_at=utcnow())
        .execution_options(synchronize_session=False)
    )
    await db.commit()


async def _stored_files(db: AsyncSession, user_id: uuid.UUID, storage: StorageBackend) -> list[tuple[str, str]]:
    """Every private file of the account: referenced by the database, or in its own folders."""
    settings = get_settings()
    cv_bucket, media_bucket = settings.SUPABASE_STORAGE_CV_BUCKET, settings.SUPABASE_STORAGE_MEDIA_BUCKET
    files: list[tuple[str, str]] = []
    cvs = await db.execute(select(UserCV.storage_path).where(UserCV.user_id == user_id))
    files += [(cv_bucket, p) for p in cvs.scalars() if p]
    photo = await db.scalar(select(UserProfile.profile_photo_path).where(UserProfile.user_id == user_id))
    if photo:
        files.append((media_bucket, photo))
    employer = (
        await db.execute(
            select(EmployerProfile.id, EmployerProfile.logo_path).where(EmployerProfile.owner_user_id == user_id)
        )
    ).first()
    if employer is not None and employer.logo_path:
        files.append((media_bucket, employer.logo_path))
    # Files no row points to any more (e.g. an upload whose database write failed). Folder names
    # are server-generated from the owner's id, so everything in them belongs to this account.
    folders = [(cv_bucket, f"cvs/{user_id}"), (media_bucket, f"avatars/{user_id}")]
    if employer is not None:
        folders.append((media_bucket, f"logos/{employer.id}"))
    for bucket, folder in folders:
        files += [(bucket, path) for path in await storage.list_folder(bucket, folder)]
    return list(dict.fromkeys(files))


@dataclass
class _Progress:
    """Whether an irreversible step has happened (then the account must stay locked)."""

    files_deleted: int = 0
    auth_deleted: bool = False

    @property
    def irreversible(self) -> bool:
        return self.files_deleted > 0 or self.auth_deleted


async def _delete_files(storage: StorageBackend, files: list[tuple[str, str]], progress: _Progress) -> None:
    for bucket, path in files:
        try:
            await storage.delete(bucket, path)  # idempotent: a missing object is not an error
        except StorageError as exc:
            if exc.code == "invalid_storage_path":
                logger.warning("Skipped a malformed storage path during account deletion")
                continue
            raise
        progress.files_deleted += 1


async def _delete_auth_user(auth: SupabaseAuthClient, user_id: uuid.UUID, progress: _Progress) -> None:
    await auth.admin_delete_user(str(user_id))
    progress.auth_deleted = True
    if await auth.admin_user_exists(str(user_id)):
        logger.error("Account deletion: Supabase Auth still reports the user after deleting it")
        raise AppError(
            "Account deletion could not be verified.", code="auth_deletion_unverified", status_code=503
        )


async def _has_renewing_subscription(db: AsyncSession, user_id: uuid.UUID) -> bool:
    count = await db.scalar(
        select(func.count())
        .select_from(Subscription)
        .where(Subscription.user_id == user_id, Subscription.entitlement_active.is_(True),
               Subscription.will_renew.is_(True))
    )
    return bool(count)


async def _delete_database_records(db: AsyncSession, user_id: uuid.UUID, email: str) -> None:
    employer_id = await db.scalar(select(EmployerProfile.id).where(EmployerProfile.owner_user_id == user_id))
    if employer_id is not None:
        has_apps = select(Application.id).where(Application.job_id == Job.id).exists()
        # Unapplied drafts disappear; every other posting is archived so applicants keep their records.
        await db.execute(
            delete(Job)
            .where(Job.employer_id == employer_id, Job.posting_status == PostingStatus.DRAFT, ~has_apps)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(Job)
            .where(and_(Job.employer_id == employer_id, Job.posting_status != PostingStatus.ARCHIVED))
            .values(posting_status=PostingStatus.ARCHIVED)
            .execution_options(synchronize_session=False)
        )
    await db.execute(delete(EmailVerificationTracker).where(EmailVerificationTracker.email == email.lower()))
    if await db.get(DeletedAccount, user_id) is None:
        db.add(DeletedAccount(user_id=user_id, deleted_at=utcnow()))
    # Cascades: profile, CVs + extracted data, saved jobs, applications (+ history, interviews, link
    # actions), recommendations + preferences, employer profile (+ verification requests), trial,
    # subscriptions, payment history, Pro test access. Shared records (reports, audit log, jobs,
    # RevenueCat webhook events) keep a NULL reference.
    await db.execute(delete(User).where(User.id == user_id).execution_options(synchronize_session=False))
    await db.commit()


async def _mark_resumable(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Keep the account locked but let a retry (or maintenance) take over immediately."""
    await db.rollback()
    try:
        await db.execute(
            update(User)
            .where(User.id == user_id, User.suspended_reason == PENDING_MARKER)
            .values(updated_at=utcnow() - STALE_LOCK - timedelta(seconds=1))
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    except Exception:
        await db.rollback()


async def _finish(
    db: AsyncSession, user_id: uuid.UUID, email: str, auth: SupabaseAuthClient, storage: StorageBackend,
    progress: _Progress,
) -> None:
    """Steps 3-5 for a locked account. Raises on failure (see ``progress`` for what was done)."""
    files = await _stored_files(db, user_id, storage)
    await _delete_files(storage, files, progress)
    await _delete_auth_user(auth, user_id, progress)
    await _delete_database_records(db, user_id, email)


async def delete_account(
    db: AsyncSession,
    user: User,
    password: str,
    confirmation: str,
    auth: SupabaseAuthClient,
    storage: StorageBackend,
    acknowledged: bool | None = None,
) -> DeletionResult:
    if acknowledged is False:
        raise ValidationAppError(
            "Confirm that you understand account deletion is permanent.", code="acknowledgement_required"
        )
    if confirmation != CONFIRMATION_PHRASE:
        raise ValidationAppError(
            f'Type "{CONFIRMATION_PHRASE}" to confirm account deletion.', code="confirmation_required"
        )
    if user.role == UserRole.ADMIN:
        raise PermissionDeniedError(
            "Administrator accounts cannot be deleted from the app.", code="admin_account_deletion_not_allowed"
        )
    user_id, email = user.id, user.email
    was_active, previous_reason = user.is_active, user.suspended_reason
    resuming = previous_reason == PENDING_MARKER  # an earlier attempt already re-authenticated
    if resuming:
        was_active, previous_reason = True, None
    else:
        await _reauthenticate(auth, user, password)

    if not await _lock(db, user_id):
        raise AppError(
            "Account deletion is already in progress.", code="account_deletion_in_progress", status_code=409
        )
    logger.info("Account deletion started")

    progress = _Progress()
    try:
        renewing = await _has_renewing_subscription(db, user_id)
        await _finish(db, user_id, email, auth, storage, progress)
    except Exception as exc:
        if not progress.irreversible:
            await _unlock(db, user_id, was_active, previous_reason)
            logger.warning("Account deletion aborted before any irreversible step; account unchanged")
            raise
        await _mark_resumable(db, user_id)
        logger.exception("Account deletion stopped after an irreversible step; the account stays locked")
        raise AppError(
            "Your account is being deleted, but the deletion could not be completed yet. "
            "Please try again; it will be completed.",
            code="account_deletion_incomplete",
            status_code=500,
        ) from (None if isinstance(exc, AppError) else exc)
    logger.info("Account deletion completed")
    return DeletionResult(user_id, progress.files_deleted, renewing)


async def complete_pending_deletions(
    db: AsyncSession, auth: SupabaseAuthClient, storage: StorageBackend
) -> dict[str, int]:
    """Finish deletions that stopped half-way and were not retried (maintenance job).

    Only accounts locked by ``delete_account`` (after the password and "DELETE" were
    confirmed) whose lock is stale are touched.
    """
    stale = utcnow() - STALE_LOCK
    ids = list(
        (
            await db.execute(
                select(User.id).where(
                    User.suspended_reason == PENDING_MARKER, User.updated_at < stale, User.role != UserRole.ADMIN
                )
            )
        ).scalars()
    )
    completed = failed = 0
    for user_id in ids:
        email = await db.scalar(select(User.email).where(User.id == user_id))
        if email is None or not await _lock(db, user_id):
            continue
        try:
            await _finish(db, user_id, email, auth, storage, _Progress())
        except Exception:
            await _mark_resumable(db, user_id)
            logger.exception("Pending account deletion could not be completed; will retry")
            failed += 1
        else:
            completed += 1
    if completed or failed:
        logger.info("Pending account deletions: completed=%d failed=%d", completed, failed)
    return {"completed": completed, "failed": failed}
