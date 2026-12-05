"""Central Pro access decision and the temporary Pro *testing* access mechanism.

Pro access (one answer for every Pro-only feature) comes from server-side state only:

* ``subscription``  -- a RevenueCat-verified ``app_access`` entitlement (existing billing code;
  not operational until store billing is integrated);
* ``staff``         -- a role in ``SUBSCRIPTION_EXEMPT_ROLES`` (admin by default);
* ``test_access``   -- an active row in ``pro_test_access`` while ``PRO_TEST_ACCESS_ENABLED`` is true.

``app.services.billing.subscriptions.evaluate_access`` combines them into ``AccessDecision.is_pro``;
``app.api.deps.require_app_access`` publishes it per request (``plan_access.set_pro_for_request``),
and every Pro-only feature reads that value -- never a client-supplied field.

Test access is a separate table, never a fake subscription: switching ``PRO_TEST_ACCESS_ENABLED``
off ignores every grant at once, and the paid-entitlement logic does not depend on it.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import AppError, NotConfiguredError, NotFoundError
from app.models import base as model_base
from app.models.pro_test_access import ProTestAccess
from app.services import audit

logger = logging.getLogger(__name__)

PRO_TEST_ACCESS_KEY_MIN_LENGTH = 24
# Per-user activation attempts (in addition to the per-IP RATE_LIMIT_AUTH_PER_MINUTE limit).
ACTIVATION_ATTEMPTS_PER_WINDOW = 5
ACTIVATION_WINDOW_SECONDS = 15 * 60

ACCESS_TYPE = "pro_test"


def utcnow() -> datetime:
    return model_base.utcnow()


class ProTestAccessDisabled(AppError):
    status_code = 403
    code = "PRO_TEST_ACCESS_DISABLED"
    message = "Pro test access is not available."


class InvalidProTestKey(AppError):
    status_code = 403
    code = "INVALID_PRO_TEST_KEY"
    message = "The Pro test access key is not valid."


class ProTestAccessRevoked(AppError):
    status_code = 403
    code = "PRO_TEST_ACCESS_REVOKED"
    message = "Pro test access was revoked for this account. Contact support."


# ----------------------------------------------------------------------------- configuration
def test_access_enabled() -> bool:
    return bool(get_settings().PRO_TEST_ACCESS_ENABLED)


def _configured_key() -> str | None:
    secret = get_settings().PRO_TEST_ACCESS_KEY
    value = secret.get_secret_value().strip() if secret else ""
    return value if len(value) >= PRO_TEST_ACCESS_KEY_MIN_LENGTH else None


def _key_matches(submitted: str, expected: str) -> bool:
    # Compare fixed-length digests in constant time (no length or prefix timing leak).
    a = hashlib.sha256(submitted.strip().encode("utf-8")).digest()
    b = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(a, b)


# ----------------------------------------------------------------------------- state
@dataclass(frozen=True)
class TestAccessState:
    enabled: bool
    active: bool
    granted_at: datetime | None
    expires_at: datetime | None
    revoked_at: datetime | None
    revoked_by: str | None
    reactivation_blocked: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "access_type": ACCESS_TYPE,
            "test_access_enabled": self.enabled,
            "active": self.active,
            "granted_at": self.granted_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
            "revoked_by": self.revoked_by,
            "reactivation_blocked": self.reactivation_blocked,
        }


def row_active(row: ProTestAccess | None, now: datetime) -> bool:
    """A grant counts only while the feature flag is on, it is not revoked and not expired."""
    if row is None or not test_access_enabled() or row.revoked_at is not None:
        return False
    return row.expires_at is None or row.expires_at > now


async def get_row(db: AsyncSession, user_id: uuid.UUID) -> ProTestAccess | None:
    return await db.scalar(select(ProTestAccess).where(ProTestAccess.user_id == user_id))


async def has_active_test_access(db: AsyncSession, user_id: uuid.UUID) -> bool:
    if not test_access_enabled():
        return False  # no query at all while the mechanism is off
    return row_active(await get_row(db, user_id), utcnow())


async def get_state(db: AsyncSession, user_id: uuid.UUID) -> TestAccessState:
    row = await get_row(db, user_id)
    now = utcnow()
    return TestAccessState(
        enabled=test_access_enabled(),
        active=row_active(row, now),
        granted_at=row.granted_at if row else None,
        expires_at=row.expires_at if row else None,
        revoked_at=row.revoked_at if row else None,
        revoked_by=row.revoked_by if row else None,
        reactivation_blocked=bool(row and row.reactivation_blocked),
    )


# ----------------------------------------------------------------------------- activation
def _insert(db: AsyncSession):  # type: ignore[no-untyped-def]
    return pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert


async def activate(db: AsyncSession, user_id: uuid.UUID, submitted_key: str) -> TestAccessState:
    """Grant Pro test access to ``user_id`` (the authenticated caller) if the key is right.

    One atomic upsert: a new row, or a refresh of the caller's own row unless an admin blocked
    re-activation. The key is never stored, logged or returned.
    """
    if not test_access_enabled():
        raise ProTestAccessDisabled()
    expected = _configured_key()
    if expected is None:
        logger.error("Pro test access is enabled but PRO_TEST_ACCESS_KEY is not configured")
        raise NotConfiguredError("Pro test access is temporarily unavailable.", code="pro_test_access_not_configured")
    if not _key_matches(submitted_key, expected):
        logger.warning("Rejected a Pro test access activation (invalid key)")
        raise InvalidProTestKey()

    now = utcnow()
    days = get_settings().PRO_TEST_ACCESS_DURATION_DAYS
    expires_at = now + timedelta(days=days) if days else None
    insert = _insert(db)
    stmt = insert(ProTestAccess).values(
        id=uuid.uuid4(), user_id=user_id, granted_at=now, expires_at=expires_at,
        revoked_at=None, revoked_by=None, revoked_by_user_id=None, reactivation_blocked=False,
        created_at=now, updated_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[ProTestAccess.user_id],
        set_={"granted_at": now, "expires_at": expires_at, "revoked_at": None, "revoked_by": None,
              "revoked_by_user_id": None, "updated_at": now},
        where=ProTestAccess.reactivation_blocked.is_(False),
    )
    await db.execute(stmt)
    row = await get_row(db, user_id)
    if row is None or row.reactivation_blocked:
        await db.rollback()
        raise ProTestAccessRevoked()
    audit.record(db, actor_id=user_id, action="pro_test_access.activate", target_type="user", target_id=user_id,
                 new={"granted_at": now.isoformat(), "expires_at": expires_at.isoformat() if expires_at else None})
    await db.commit()
    logger.info("Pro test access activated")
    return await get_state(db, user_id)


async def revoke(
    db: AsyncSession, user_id: uuid.UUID, *, actor_id: uuid.UUID, by_admin: bool, block_reactivation: bool = False
) -> TestAccessState:
    """Revoke ``user_id``'s test grant.

    Self-service (``by_admin=False``) only ends a grant that is not revoked yet and never blocks
    re-activation. On an already revoked grant it is a no-op: an administrator's revocation
    (``revoked_by``, ``revoked_at``, ``revoked_by_user_id``) and its re-activation block are kept,
    and no audit entry is written. Admin revocation always applies and sets the block as requested.
    """
    previous = await get_row(db, user_id)
    if previous is None:
        raise NotFoundError("This account has no Pro test access.", code="pro_test_access_not_found")
    before = {"revoked_at": previous.revoked_at.isoformat() if previous.revoked_at else None,
              "revoked_by": previous.revoked_by, "reactivation_blocked": previous.reactivation_blocked}
    now = utcnow()
    values: dict[str, object] = {
        "revoked_at": now, "revoked_by": "admin" if by_admin else "self",
        "revoked_by_user_id": actor_id, "updated_at": now,
    }
    stmt = update(ProTestAccess).where(ProTestAccess.user_id == user_id)
    if by_admin:
        values["reactivation_blocked"] = block_reactivation
    else:
        # Atomic guard: also covers an admin revocation that lands between the read above and this write.
        stmt = stmt.where(ProTestAccess.revoked_at.is_(None))
    result = await db.execute(stmt.values(**values))
    if not result.rowcount:  # type: ignore[attr-defined]
        await db.rollback()
        if await get_row(db, user_id) is None:
            raise NotFoundError("This account has no Pro test access.", code="pro_test_access_not_found")
        return await get_state(db, user_id)  # self-revocation of an already revoked grant: nothing changes
    row = await get_row(db, user_id)
    await db.refresh(row)
    audit.record(db, actor_id=actor_id, action="pro_test_access.revoke", target_type="user", target_id=user_id,
                 previous=before,
                 new={"revoked_by": row.revoked_by, "reactivation_blocked": row.reactivation_blocked})
    await db.commit()
    logger.info("Pro test access revoked (%s)", values["revoked_by"])
    return await get_state(db, user_id)
