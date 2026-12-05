"""Temporary Pro testing access (request/response shapes)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class ProTestAccessActivate(BaseModel):
    # Unknown fields (e.g. "is_pro": true, "user_id": ...) are rejected with 422: the only input is the key,
    # and the account is always the authenticated caller.
    model_config = ConfigDict(extra="forbid")

    test_key: str = Field(min_length=1, max_length=256, description="The Pro testing key (never echoed back)")


class ProTestAccessOut(BaseModel):
    access_type: str = Field(default="pro_test", description="Always pro_test: temporary testing access, not a subscription")
    test_access_enabled: bool = Field(description="Server flag PRO_TEST_ACCESS_ENABLED")
    active: bool = Field(description="Test access currently grants Pro features")
    granted_at: datetime | None = None
    expires_at: datetime | None = Field(default=None, description="null = until revoked or disabled")
    revoked_at: datetime | None = None
    revoked_by: str | None = Field(default=None, description="self | admin | null")
    reactivation_blocked: bool = False


class ProTestAccessStatusOut(ProTestAccessOut):
    is_pro: bool = Field(description="Pro features unlocked from any source (subscription, staff or test access)")
    pro_source: str | None = Field(default=None, description="subscription | staff | test_access | null")
