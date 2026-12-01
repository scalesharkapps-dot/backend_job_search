"""M1: the interactive API documentation is not public in production unless explicitly enabled."""

from __future__ import annotations

import logging

import httpx
import pytest

from app.core.config import Settings
from app.main import create_app

DOC_PATHS = ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"]
PRODUCTION = {  # the minimum that passes validate_production(); nothing is contacted
    "APP_ENV": "production",
    "DATABASE_URL": "postgresql://u:p@db.example.test:5432/app",
    "APP_SECRET_KEY": "x" * 40,
    "SUPABASE_URL": "https://example.supabase.co",
    "SUPABASE_ANON_KEY": "anon",
    "SUPABASE_SERVICE_ROLE_KEY": "service",
    "STORAGE_BACKEND": "supabase",
}


def settings(**overrides: object) -> Settings:
    return Settings(_env_file=None, **overrides)


async def statuses(s: Settings) -> dict[str, int]:
    app = create_app(s)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return {p: (await c.get(p)).status_code for p in [*DOC_PATHS, "/health"]}


async def test_production_hides_docs_by_default():
    s = settings(**PRODUCTION)
    assert s.ENABLE_DOCS is None and s.docs_enabled is False
    assert await statuses(s) == {**dict.fromkeys(DOC_PATHS, 404), "/health": 200}


async def test_production_docs_404_uses_standard_envelope():
    app = create_app(settings(**PRODUCTION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        body = (await c.get("/openapi.json")).json()
    assert body["success"] is False and body["error"]["code"] == "not_found"


@pytest.mark.parametrize("raw", ["", "  "])
async def test_blank_value_means_default(monkeypatch, raw):
    monkeypatch.setenv("ENABLE_DOCS", raw)
    s = settings(**PRODUCTION)
    assert s.ENABLE_DOCS is None and s.docs_enabled is False


async def test_production_explicit_true_enables_and_warns(caplog):
    with caplog.at_level(logging.WARNING, logger="app.main"):
        result = await statuses(settings(**PRODUCTION, ENABLE_DOCS=True))
    assert result == {**dict.fromkeys(DOC_PATHS, 200), "/health": 200}
    assert any("ENABLE_DOCS=true in production" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("env", ["development", "testing", "staging"])
async def test_non_production_default_keeps_docs(env):
    assert await statuses(settings(APP_ENV=env)) == {**dict.fromkeys(DOC_PATHS, 200), "/health": 200}


@pytest.mark.parametrize("env", ["development", "production"])
async def test_explicit_false_hides_docs_everywhere(env):
    extra = PRODUCTION if env == "production" else {"APP_ENV": env}
    assert await statuses(settings(**{**extra, "ENABLE_DOCS": False})) == {**dict.fromkeys(DOC_PATHS, 404), "/health": 200}


@pytest.mark.unit
def test_dockerfile_does_not_enable_docs():
    from pathlib import Path

    dockerfile = (Path(__file__).resolve().parent.parent / "Dockerfile").read_text(encoding="utf-8")
    assert "APP_ENV=production" in dockerfile and "ENABLE_DOCS" not in dockerfile
