"""Health-check endpoints (unwrapped JSON for load balancers and probes)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.core.config import get_settings
from app.core.database import check_database
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Health"])


class HealthResponse(BaseModel):
    status: str
    service: str
    version: str
    environment: str
    timestamp: datetime


class VersionedHealthResponse(HealthResponse):
    api_version: str


class DatabaseHealthResponse(BaseModel):
    status: str
    database: str
    timestamp: datetime


def _base() -> dict[str, object]:
    s = get_settings()
    return {
        "status": "ok",
        "service": s.APP_NAME,
        "version": s.APP_VERSION,
        "environment": s.APP_ENV,
        "timestamp": datetime.now(UTC),
    }


async def liveness() -> dict[str, object]:
    """Liveness: the process is up. Does NOT claim the database is reachable."""
    return _base()


@router.get("/health", response_model=VersionedHealthResponse, summary="API liveness")
async def versioned_health() -> dict[str, object]:
    """Versioned liveness check. Use `/api/v1/health/database` for readiness."""
    return {**_base(), "api_version": "v1"}


@router.get(
    "/health/database",
    response_model=DatabaseHealthResponse,
    summary="Database readiness",
    responses={503: {"model": DatabaseHealthResponse, "description": "Database unreachable"}},
)
async def database_health() -> JSONResponse:
    """Run `SELECT 1` against the configured database.

    Returns 200 when the query succeeds and 503 otherwise. Connection details
    and exception messages are never exposed.
    """
    now = datetime.now(UTC).isoformat()
    try:
        await check_database()
    except AppError as exc:  # not configured
        return JSONResponse(
            status_code=503, content={"status": "unavailable", "database": exc.code, "timestamp": now}
        )
    except Exception as exc:
        logger.warning("Database health check failed: %s", type(exc).__name__)
        return JSONResponse(
            status_code=503,
            content={"status": "unavailable", "database": "unreachable", "timestamp": now},
        )
    return JSONResponse(
        status_code=200, content={"status": "ok", "database": "connected", "timestamp": now}
    )


class StorageHealthResponse(BaseModel):
    status: str
    backend: str
    storage: str
    bucket: str
    timestamp: datetime


@router.get(
    "/health/storage",
    response_model=StorageHealthResponse,
    summary="File storage readiness (CV uploads)",
    responses={503: {"model": StorageHealthResponse, "description": "Storage misconfigured or unreachable"}},
)
async def storage_health() -> JSONResponse:
    """Check that the configured storage backend can be used for CV uploads.

    For Supabase this verifies the server key and that the CV bucket exists and is
    PRIVATE (read-only; nothing is written). `storage` is `connected` or an error
    code such as `storage_not_configured`, `storage_bucket_missing`,
    `storage_auth_failed`, `storage_bucket_public` or `storage_unavailable`.
    No configuration values are returned.
    """
    from app.services.storage import get_storage

    settings = get_settings()
    bucket = settings.SUPABASE_STORAGE_CV_BUCKET
    body: dict[str, object] = {
        "backend": settings.STORAGE_BACKEND,
        "bucket": bucket,
        "timestamp": datetime.now(UTC).isoformat(),
    }
    try:
        await get_storage().check(bucket)
    except AppError as exc:
        return JSONResponse(status_code=503, content={**body, "status": "unavailable", "storage": exc.code})
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("Storage health check failed: %s", type(exc).__name__)
        return JSONResponse(status_code=503, content={**body, "status": "unavailable", "storage": "unreachable"})
    return JSONResponse(status_code=200, content={**body, "status": "ok", "storage": "connected"})


@router.get("/health/auth", summary="Auth e-mail configuration status (no secrets)")
async def auth_config_health() -> JSONResponse:
    """Whether the variables the auth e-mail flows need are set. Never returns their values.

    503 when forgot-password cannot work (it would answer ``503 password_reset_not_configured``).
    Does not contact Supabase, so it cannot detect Dashboard settings (Redirect URLs, SMTP).
    """
    s = get_settings()
    if s.password_reset_redirect_url and s.password_reset_web_url:
        reset_status = "configured"
        reset_targets = "web and app deep link"
    elif s.password_reset_redirect_url or s.password_reset_web_url:
        reset_status = "configured"
        reset_targets = "app deep link only" if s.password_reset_redirect_url else "web only"
    else:
        reset_status = "missing AUTH_PASSWORD_RESET_REDIRECT_URL"
        reset_targets = "none"
    supabase_auth = (
        "configured" if s.supabase_url and s.SUPABASE_ANON_KEY else "missing SUPABASE_URL or SUPABASE_ANON_KEY"
    )
    email_redirect = "configured" if s.email_redirect_url else "missing AUTH_EMAIL_REDIRECT_URL"
    # Where GET /auth/confirm redirects after verifying a link: the web landing (FRONTEND_URL or an
    # http(s) AUTH_EMAIL_REDIRECT_URL), the app deep link AUTH_EMAIL_REDIRECT_URL, or both (chosen per
    # account and device). Only needed when the e-mail template links to /auth/confirm, so it never
    # affects "status".
    if s.email_verified_redirect_url and s.email_confirm_deep_link:
        confirm_landing = "configured (web and app deep link)"
    elif s.email_verified_redirect_url:
        confirm_landing = "configured"
    elif s.email_confirm_deep_link:
        confirm_landing = "configured (app deep link)"
    else:
        confirm_landing = "not configured (set AUTH_EMAIL_REDIRECT_URL to the app deep link)"
    healthy = reset_status == "configured" and supabase_auth == "configured"
    return JSONResponse(
        status_code=200 if healthy else 503,
        content={
            "status": "ok" if healthy else "misconfigured",
            "password_reset": reset_status,
            "password_reset_targets": reset_targets,
            "supabase_auth": supabase_auth,
            "email_verification_redirect": email_redirect,
            "email_confirm_landing": confirm_landing,
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )
