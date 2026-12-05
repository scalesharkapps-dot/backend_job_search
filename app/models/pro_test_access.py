"""Temporary Pro *testing* access (no payment involved).

Granted only by the backend after an authenticated user submits the server-side
``PRO_TEST_ACCESS_KEY`` while ``PRO_TEST_ACCESS_ENABLED`` is true. It is deliberately separate
from the paid ``subscriptions`` table: turning the flag off (or deleting these rows) removes
every test grant without touching real subscription or entitlement data.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, ForeignKey, String, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UTCDateTime, UUIDPrimaryKeyMixin


class ProTestAccess(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "pro_test_access"

    # One row per user; re-activation updates it (atomic upsert), so a user never has two grants.
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    granted_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    # None = no expiry (PRO_TEST_ACCESS_DURATION_DAYS=0); the global flag still switches it off.
    expires_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    revoked_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # "self" (the user turned it off) or "admin". Admin revocation can block re-activation.
    revoked_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reactivation_blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
