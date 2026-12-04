"""Dependency compatibility guards.

Regression (PR #6 CI, 2026-12-04): FastAPI 0.163.0 depends on ``opentelemetry-api``
without an upper bound. opentelemetry-api 1.46.0 changed ``get_logger()`` so FastAPI's
telemetry call raised ``TypeError`` inside the ASGI app, turning 403 responses into
empty 500s on fresh installs (CI, Docker) while older local environments passed.
"""

from __future__ import annotations

import re
from importlib.metadata import version
from pathlib import Path

import fastapi
import pytest

REQUIREMENTS = Path(__file__).resolve().parents[1] / "requirements.txt"


def _pinned(package: str) -> str | None:
    pattern = re.compile(rf"^{re.escape(package)}==([^\s#]+)", re.IGNORECASE | re.MULTILINE)
    match = pattern.search(REQUIREMENTS.read_text(encoding="utf-8"))
    return match.group(1) if match else None


@pytest.mark.unit
def test_fastapi_telemetry_logger_call_is_compatible():
    """The exact call fastapi/telemetry/_asgi.py makes for every request."""
    from opentelemetry import _logs

    logger = _logs.get_logger(
        "fastapi", fastapi.__version__, None, schema_url="https://opentelemetry.io/schemas/1.37.0"
    )
    assert logger is not None


@pytest.mark.unit
@pytest.mark.parametrize("package", ["fastapi", "starlette", "opentelemetry-api"])
def test_installed_versions_match_requirements_pins(package):
    pinned = _pinned(package)
    assert pinned, f"{package} must be pinned in requirements.txt"
    assert version(package) == pinned, f"{package}: installed {version(package)} != pinned {pinned}"


async def test_forbidden_error_response_is_not_500(client, user_factory):
    """An AppError 403 must reach the client as a JSON 403 (it was an empty 500 on CI)."""
    from app.models.user import UserRole

    _, headers = await user_factory(UserRole.JOB_SEEKER)
    r = await client.get("/api/v1/admin/users", headers=headers)
    assert r.status_code == 403, r.text
    assert r.json()["success"] is False
