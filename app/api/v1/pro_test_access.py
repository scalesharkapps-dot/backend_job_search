"""Temporary Pro testing access (no payment). Remove this router once store billing is live.

Always reachable by any signed-in account (also after the free trial ended), because it is how
testers unlock Pro. The account is always the authenticated caller: there is no user id input.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import CurrentUser, DBSession
from app.core.rate_limit import enforce_user_limit, rate_limit
from app.core.responses import ERROR_RESPONSES, ApiResponse, ok
from app.schemas.pro_access import ProTestAccessActivate, ProTestAccessOut, ProTestAccessStatusOut
from app.services import pro_access
from app.services.billing import subscriptions as subs

router = APIRouter(prefix="/pro-test-access", tags=["Pro test access"], responses=ERROR_RESPONSES)


@router.get("", response_model=ApiResponse[ProTestAccessStatusOut], summary="My Pro test access status")
async def get_status(user: CurrentUser, db: DBSession) -> dict[str, Any]:
    """Whether this account currently has Pro test access, plus the overall Pro answer
    (`is_pro`, `pro_source`) from the same central check every Pro feature uses."""
    decision = await subs.evaluate_access(db, user, None, allow_sync=False)
    state = await pro_access.get_state(db, user.id)
    return ok({**state.as_dict(), "is_pro": decision.is_pro, "pro_source": decision.pro_source})


@router.post(
    "/activate",
    response_model=ApiResponse[ProTestAccessOut],
    dependencies=[Depends(rate_limit("pro_test_access_ip", "RATE_LIMIT_AUTH_PER_MINUTE"))],
    responses={429: {"model": ApiResponse[None], "description": "Too many attempts"}},
    summary="Activate Pro test access with the testing key",
)
async def activate(body: ProTestAccessActivate, user: CurrentUser, db: DBSession) -> dict[str, Any]:
    """Grants Pro features to the signed-in account without payment while the server flag
    `PRO_TEST_ACCESS_ENABLED` is on and `test_key` matches `PRO_TEST_ACCESS_KEY`.

    Errors: `403 PRO_TEST_ACCESS_DISABLED` (flag off), `403 INVALID_PRO_TEST_KEY`,
    `403 PRO_TEST_ACCESS_REVOKED` (an admin blocked this account), `503 pro_test_access_not_configured`,
    `429` (at most 5 attempts per account per 15 minutes, plus the per-IP auth limit),
    `422` for any extra field such as `is_pro`.
    """
    enforce_user_limit(
        "pro_test_access", user.id, pro_access.ACTIVATION_ATTEMPTS_PER_WINDOW, pro_access.ACTIVATION_WINDOW_SECONDS
    )
    state = await pro_access.activate(db, user.id, body.test_key)
    return ok(state.as_dict(), "Pro test access activated")


@router.delete(
    "",
    response_model=ApiResponse[ProTestAccessOut],
    dependencies=[Depends(rate_limit("pro_test_access_write", "RATE_LIMIT_WRITE_PER_MINUTE"))],
    summary="Turn off my Pro test access",
)
async def deactivate(user: CurrentUser, db: DBSession) -> dict[str, Any]:
    """Ends the caller's own test access (it can be activated again with the key)."""
    state = await pro_access.revoke(db, user.id, actor_id=user.id, by_admin=False)
    return ok(state.as_dict(), "Pro test access turned off")
