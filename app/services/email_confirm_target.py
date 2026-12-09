"""Where ``GET /api/v1/auth/confirm`` sends a user after their signup link was checked.

Two trusted destinations, both from configuration only (never from the request):

* web: ``FRONTEND_URL`` origin + ``AUTH_EMAIL_VERIFIED_PATH`` (e.g. https://sharkhire.vercel.app/login)
* app: the deep link ``AUTH_EMAIL_REDIRECT_URL`` (e.g. sharkhire://auth/callback)

When both are configured the choice combines two signals:

1. the platform recorded at signup (``user_metadata.signup_platform``: ``web`` or ``mobile``), set by
   ``POST /auth/signup`` and returned by Supabase when the link is verified;
2. the device that opened the link (``User-Agent``: Android / iPhone / iPad / iPod).

The app is chosen only when the account was created in the app (``mobile``) AND the link is opened on a
phone/tablet. Everything else -- web accounts, accounts with no recorded platform (e.g. created directly with
Supabase by the web app), failed links (no verified user) and desktops -- lands on the web page, which every
browser can open. Spoofed headers can only switch between the two configured destinations.
"""

from __future__ import annotations

import re
from typing import Literal
from urllib.parse import urlsplit

from app.core.config import Settings

SignupPlatform = Literal["web", "mobile"]
METADATA_KEY = "signup_platform"

_MOBILE_DEVICE = re.compile(r"\b(android|iphone|ipad|ipod)\b", re.IGNORECASE)


def _origin(url: str | None) -> str | None:
    parts = urlsplit(url or "")
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return f"{parts.scheme}://{parts.netloc}".lower()


def web_origin(settings: Settings) -> str | None:
    """Origin of the configured web app (``FRONTEND_URL``), if any."""
    return _origin(settings._unquote(settings.FRONTEND_URL))


def signup_platform(client_platform: str | None, origin_header: str | None, settings: Settings) -> SignupPlatform:
    """``web`` when the client says so or the request comes from the configured web app's origin;
    otherwise ``mobile`` (the Flutter app sends neither, so its signups stay on the app flow)."""
    if client_platform == "web":
        return "web"
    if client_platform in ("android", "ios"):
        return "mobile"
    expected = web_origin(settings)
    if expected and _origin(origin_header) == expected:
        return "web"
    return "mobile"


def platform_from_payload(payload: dict[str, object] | None) -> SignupPlatform | None:
    """The platform stored with the verified Supabase user (None when unknown or not recorded)."""
    user = payload.get("user") if isinstance(payload, dict) else None
    metadata = user.get("user_metadata") if isinstance(user, dict) else None
    value = metadata.get(METADATA_KEY) if isinstance(metadata, dict) else None
    return value if value in ("web", "mobile") else None


def is_mobile_device(user_agent: str | None) -> bool:
    return bool(user_agent and _MOBILE_DEVICE.search(user_agent))


def confirm_target(settings: Settings, platform: SignupPlatform | None, user_agent: str | None) -> str | None:
    """The redirect target, or None when neither destination is configured."""
    web = settings.email_verified_redirect_url
    app = settings.email_confirm_deep_link
    if not (web and app):
        return web or app  # only one destination configured: always use it (unchanged behaviour)
    if platform == "mobile" and is_mobile_device(user_agent):
        return app
    return web
