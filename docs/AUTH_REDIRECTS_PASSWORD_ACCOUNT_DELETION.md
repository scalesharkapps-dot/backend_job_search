# E-mail redirects, password management and account deletion (backend)

## 1. Why e-mail links open `localhost:3000`

The backend contains **no** `localhost:3000` URL. Supabase sends users to the project **Site URL**
(Supabase's default is `http://localhost:3000`) whenever the redirect it was given is missing or not allowed.

| Cause | Where it is fixed |
|---|---|
| `redirect_to` not sent: `AUTH_EMAIL_REDIRECT_URL` / `AUTH_PASSWORD_RESET_REDIRECT_URL` unset on Render | Render environment (backend now logs `Auth e-mail configuration: …` at startup) |
| `redirect_to` sent but **not in the allow-list** -> Supabase silently uses the Site URL | Supabase Dashboard -> Authentication -> URL Configuration -> Redirect URLs: add `sharkhire://auth/callback` and `sharkhire://auth/reset-password` (or `sharkhire://**`) |
| Site URL still `http://localhost:3000` | Dashboard -> URL Configuration -> Site URL: set a production URL (fallback for every link) |
| E-mail template uses `{{ .SiteURL }}` instead of `{{ .ConfirmationURL }}` | Dashboard -> Authentication -> Email Templates ("Confirm signup", "Reset password") |
| The app calls Supabase directly (`signUp`, `resend`, `resetPasswordForEmail`) without `emailRedirectTo` / `redirectTo` | Flutter app (outside this repository) |

The backend always sends `redirect_to` as a query parameter on `/signup`, `/resend` (fixed in issue 02) and
`/recover`. Backend changes alone cannot fix the Dashboard settings or direct client calls above, and
they have not been verified against the live project.

## 1a. Mobile app configuration (SharkHire Flutter app -- the default)

SharkHire is a Flutter Android/iOS app. Its e-mail flows end in the app deep links; `FRONTEND_URL` is **not**
used. The "Confirm signup" template can use either link below; both work without `FRONTEND_URL`.

| Where | Setting |
|---|---|
| Render | `AUTH_EMAIL_REDIRECT_URL=sharkhire://auth/callback` (no quotes) |
| Render | `AUTH_PASSWORD_RESET_REDIRECT_URL=sharkhire://auth/reset-password` (no quotes) |
| Render | `FRONTEND_URL` and `AUTH_EMAIL_VERIFIED_PATH`: leave unset (web flow only) |
| Supabase -> Email Templates -> Reset password | keep the default `{{ .ConfirmationURL }}` link |
| Supabase -> Email Templates -> Confirm signup | option A: default `{{ .ConfirmationURL }}`; option B: the backend link below |
| Supabase -> URL Configuration -> Redirect URLs | `sharkhire://auth/callback` and `sharkhire://auth/reset-password` (or `sharkhire://**`) |
| Supabase -> URL Configuration -> Site URL | not `http://localhost:3000` (fallback for every link) |
| Flutter app | registers both deep links (AndroidManifest intent filter, iOS URL types) and calls the backend, never Supabase directly, for signup/resend/recovery |

The backend sends `redirect_to` = the deep link on `/signup`, `/resend` and `/recover`.

**Option A -- Supabase link (`{{ .ConfirmationURL }}`).** The e-mail link opens Supabase `/auth/v1/verify`, which
redirects to the deep link with the result in the URL fragment (`#access_token=…&type=signup|recovery`, or
`#error=access_denied&error_code=otp_expired…`). The local `email_verified` flag is synced from Supabase on the next
`POST /auth/login`. Needs the deep link in Supabase's Redirect URLs.

**Option B -- backend link (verified server-side, 2026-12-09).** Confirm signup template link:
```
https://backend-job-search.onrender.com/api/v1/auth/confirm?token_hash={{ .TokenHash }}&type=signup
```
`GET /api/v1/auth/confirm` validates the token with Supabase (`POST /verify`), marks the account verified, revokes
the session Supabase created for the link, and redirects (303) to the configured deep link with the result in the
query string -- no token or session is ever put in the URL; the user signs in normally afterwards:

| Result | Redirect |
|---|---|
| verified | `sharkhire://auth/callback?email_verified=true` |
| expired, already used or unknown link | `sharkhire://auth/callback?email_verified=false&reason=link_expired` |
| missing/malformed link | `…?email_verified=false&reason=invalid_link` |
| Supabase rate limit / outage | `…?email_verified=false&reason=too_many_attempts` / `server_error` |

The target is only `AUTH_EMAIL_REDIRECT_URL` (custom scheme only; `javascript:`, `data:`, `file:`, `intent:` and
similar are refused; query/fragment dropped); request parameters such as `redirect_to` are ignored. If no usable
target is configured the route answers `503 email_verification_not_configured` before touching the token, and a
startup warning names the variable. The app must handle `sharkhire://auth/callback?email_verified=…&reason=…`
(show the result and the sign-in screen); there is no `code` or `access_token` in this link.

**Web and mobile together (2026-12-10).** Set `FRONTEND_URL=https://sharkhire.vercel.app` as well (keep
`AUTH_EMAIL_REDIRECT_URL=sharkhire://auth/callback`). `GET /api/v1/auth/confirm` then picks one of the two configured
targets per link -- never a URL from the request. The web page is the default, because every browser can open it
(a `sharkhire://` link shows a blank page where the app is not installed):

| Account created on (`user_metadata.signup_platform`) | Link opened on (`User-Agent`) | Redirect |
|---|---|---|
| mobile (created through the app) | Android, iPhone, iPad, iPod | `sharkhire://auth/callback?email_verified=true` |
| mobile | Windows, macOS, Linux, unknown | `https://sharkhire.vercel.app{AUTH_EMAIL_VERIFIED_PATH}?email_verified=true` |
| web, or not recorded | any device | `https://sharkhire.vercel.app{AUTH_EMAIL_VERIFIED_PATH}?email_verified=true` |
| failed link (expired, used, invalid) | any device | `https://sharkhire.vercel.app{AUTH_EMAIL_VERIFIED_PATH}?email_verified=false&reason=…` |

`POST /auth/signup` records `signup_platform`: `web` when the body has `"client_platform": "web"` or the request's
`Origin` is `FRONTEND_URL`'s origin; otherwise `mobile` (the Flutter app sends neither, so nothing changes for it;
it may send `"android"`/`"ios"`). Spoofed headers can only switch between the two configured targets. Accounts
created directly with Supabase (not through the backend) have no `signup_platform` and land on the web page.
Without `FRONTEND_URL` every link goes to the deep link, exactly as before.

Expected `GET /api/v1/health/auth` in this setup: `password_reset`, `supabase_auth` and
`email_verification_redirect` = `configured`; `email_confirm_landing` = `configured (app deep link)`, or
`configured (web and app deep link)` with `FRONTEND_URL` set. The health
check only confirms that the variables are set -- it cannot see their values, the Supabase Dashboard or the app. A
`sharkhire://` link opens only on a phone with the app installed.

## 1b. Signup verification link for the web app (optional, web flow only, 2026-12-04)

For the web frontend. With `FRONTEND_URL` set and `AUTH_EMAIL_REDIRECT_URL` a deep link, `GET /api/v1/auth/confirm`
chooses between the web app and the mobile app per account and device (section 1a, "Web and mobile together").
With only `FRONTEND_URL` (or an http(s) `AUTH_EMAIL_REDIRECT_URL`) every link goes to the web app.

**Problem.** The default "Confirm signup" template links to Supabase `/auth/v1/verify?token=…&redirect_to=https://sharkhire.vercel.app`.
Supabase verifies the token and redirects to the **site root** with the result only in the URL fragment
(`#access_token=…&type=signup`, or `#error=access_denied&error_code=otp_expired…`). Verified on the live project:
an invalid token redirects to `https://sharkhire.vercel.app#error=access_denied&error_code=otp_expired…`, so the
redirect URL *is* allow-listed. A fragment never reaches a server, and the web app's home page does not read it,
so the user lands on the homepage with no result.

**Fix (backend).** `GET /api/v1/auth/confirm?token_hash=…&type=signup` verifies the token server-side
(Supabase `POST /verify`), marks the local user verified, closes the resend cycle, revokes the session Supabase
created for the link (no token is handed to the browser), and redirects (303) to the web app:

| Result | Redirect |
|---|---|
| verified | `{FRONTEND_URL}{AUTH_EMAIL_VERIFIED_PATH}?email_verified=true` |
| expired, already used or unknown link | `…?email_verified=false&reason=link_expired` |
| missing/malformed link | `…?email_verified=false&reason=invalid_link` |
| Supabase rate limit | `…?email_verified=false&reason=too_many_attempts` |
| Supabase outage | `…?email_verified=false&reason=server_error` |

The target comes only from configuration (`FRONTEND_URL`, falling back to an http(s) `AUTH_EMAIL_REDIRECT_URL`;
origin only) — request parameters such as `redirect_to` are ignored, so there is no open redirect. When neither is
set, the route uses the app deep link (section 1a, option B), and with neither it returns
`503 email_verification_not_configured`. `GET /api/v1/health/auth` reports `email_confirm_landing`: `configured`
(web), `configured (app deep link)`, or `not configured (set AUTH_EMAIL_REDIRECT_URL to the app deep link)`.

**Supabase change for the web flow only (Dashboard -> Authentication -> Email Templates -> Confirm signup).**
Set `FRONTEND_URL` and confirm `email_confirm_landing` is `configured` first, then replace the link
`{{ .ConfirmationURL }}` with:
```
https://backend-job-search.onrender.com/api/v1/auth/confirm?token_hash={{ .TokenHash }}&type=signup
```
Keep the subject, sender and the rest of the branded HTML unchanged. This template is also used for resent signup
e-mails.

**Frontend contract.** On `AUTH_EMAIL_VERIFIED_PATH` (default `/login`) read `email_verified` / `reason` from the
query string: `true` -> "Your email is verified. Please sign in."; `link_expired` -> "This link has expired or was
already used. If you already verified, sign in; otherwise request a new email."; others -> a generic error with a
resend option. Remove the query string afterwards.

**Link scanners.** Like Supabase's own `/verify` link, the landing route acts on a GET. Mail security scanners that
pre-fetch links (e.g. Microsoft Safe Links) could use the one-time token before the user clicks; the user then sees
`link_expired` and can request a resend.

## 2. Endpoints (all under `/api/v1/auth`, standard envelope)

### `POST /verify-email` (no auth)
For confirmation templates that hand `{{ .TokenHash }}` to the app (e.g.
`sharkhire://auth/callback?token_hash={{ .TokenHash }}&type=signup`).
```json
{"token_hash": "pkce_…", "type": "signup"}
```
`200` = session (same shape as `/login`), local user marked `email_verified=true`.
`401 invalid_token` = expired, already used or unknown link (Supabase answers `otp_expired` for all three).

### Password recovery: supported flow

**Implicit flow** (plus an optional token-hash template). The backend calls Supabase `POST /auth/v1/recover`
with `{"email"}` only and no PKCE `code_challenge`, so Supabase does not use PKCE. Source: GoTrue `recover.go`
uses PKCE only when a `code_challenge` is sent.

1. `POST /auth/forgot-password` -> Supabase e-mails a link. The request's `redirect_to` is a configured value only:
   * web requests (`"client_platform": "web"`, or `Origin` = `FRONTEND_URL`'s origin):
     `FRONTEND_URL` + `AUTH_PASSWORD_RESET_WEB_PATH` (`https://sharkhire.vercel.app/reset-password`);
   * app requests (no `Origin`, or `"client_platform": "android"|"ios"`): `AUTH_PASSWORD_RESET_REDIRECT_URL`
     (`sharkhire://auth/reset-password`).
   Each falls back to the other when unset. With neither, the backend returns `503` and sends nothing, so it never
   lets Supabase fall back to its Site URL. URLs in the request (`redirect_to`, query string) are ignored.
2. The link opens Supabase `/auth/v1/verify`, which redirects to that target with the recovery session in the
   URL **fragment**: `…/reset-password#access_token=…&refresh_token=…&expires_in=3600&type=recovery`.
   An expired or used link redirects with `#error=access_denied&error_code=otp_expired&error_description=…`.
   Supabase only does this when the target is in its Redirect URLs list; otherwise it uses the Site URL.
3. The web reset page (or the app) reads `access_token` from the fragment and calls `POST /auth/reset-password`
   with it as `Authorization: Bearer …` (or uses it with supabase-js / supabase_flutter).

PKCE (`?code=` links) is **not** supported. The code verifier would have to come from the client that started
the request, and the backend starts it. If the e-mail template is changed to
`sharkhire://auth/reset-password?token_hash={{ .TokenHash }}&type=recovery`, send `token_hash` instead.
A custom-scheme link only opens on a phone with the app installed. On a desktop mail client it cannot open.

### `POST /forgot-password` (no auth)
```bash
curl -X POST "$API/api/v1/auth/forgot-password" -H "Content-Type: application/json" \
     -d '{"email":"user@example.com", "client_platform": "web"}'
```
`client_platform` (`web` | `android` | `ios`) is optional; see the flow above.
`200` is the same for registered and unregistered addresses (Supabase also answers `200 {}` for unknown ones):
```json
{"success": true, "message": "If an account exists for this email, a reset link has been sent.", "data": null, "error": null}
```
| Status | `error.code` | When |
|---|---|---|
| 422 | `validation_error` | not a valid e-mail (`EmailStr`) |
| 429 | `RATE_LIMITED` | per-IP (`RATE_LIMIT_EMAIL_PER_HOUR`) or per-address (`RATE_LIMIT_PASSWORD_RESET_PER_EMAIL_PER_HOUR`) limit, or Supabase `429` / `over_email_send_rate_limit`. Message "Please wait a minute before trying again.", with a `Retry-After` header |
| 503 | `auth_unavailable` | Supabase down or erroring: reported as an error, never as success |
| 503 | `password_reset_not_configured` | neither `AUTH_PASSWORD_RESET_REDIRECT_URL` nor an http(s) `FRONTEND_URL` is set (the backend refuses rather than letting Supabase use its Site URL). Check `GET /api/v1/health/auth` (`password_reset_targets`) |
| 503 | `email_delivery_unavailable` | Supabase refused to send (`email_address_not_authorized`: the built-in mailer only mails project team members, so configure custom SMTP) |
| 422 | `validation_error` | Supabase rejected the address (`email_address_invalid`) |

Per-address keys are SHA-256 hashes. Limits are per process (in memory), so with N workers the effective limit is
N times higher. E-mail addresses, passwords and tokens are never logged.

### `POST /reset-password` (recovery token from the deep link)
Existing Flutter contract (unchanged request shape):
```bash
curl -X POST "$API/api/v1/auth/reset-password" -H "Content-Type: application/json" \
     -H "Authorization: Bearer <access_token from the deep-link fragment>" \
     -d '{"new_password":"NewSecurePassword123"}'
```
Also accepted: the token in the body, `{"access_token": "…", "new_password": "…"}`, or
`{"token_hash": "…", "new_password": "…"}` for a token-hash template.
```json
{"success": true, "message": "Password updated successfully. Please sign in again.",
 "data": {"status": "SUCCESS", "sessions_revoked": true}, "error": null}
```
How the token is checked:
1. Signature, issuer, audience and expiry are verified locally (Supabase JWKS).
2. It must be a **recovery session**. Its `amr` claim must contain `otp`, `magiclink` or `recovery` (GoTrue's own
   `Session.IsRecovery()` rule), dated within the last hour. An ordinary sign-in token (`amr: password`) is rejected.
3. The password is updated with Supabase `PUT /auth/v1/user` using that recovery session.
4. All sessions are revoked (`POST /logout?scope=global`). Supabase only revokes *other* sessions on a password
   change, so without this step the same link could be used again. Afterwards Supabase rejects the token with
   `403 session_not_found`.

| Status | `error.code` | When |
|---|---|---|
| 400 | `RECOVERY_TOKEN_REQUIRED` | neither `access_token` nor `token_hash` |
| 401 | `RECOVERY_LINK_INVALID_OR_EXPIRED` | invalid, expired, already used, not a recovery session, or older than 1 hour |
| 422 | `PASSWORD_POLICY_VIOLATION` | 8–72 characters, upper and lower case, a digit, not a common password, not the account e-mail. `error.details` = `[{"field": "new_password", "message": …, "type": "password_policy"}]` |
| 422 | `PASSWORD_UNCHANGED` | same as the current password (Supabase `same_password`) |
| 429 | `RATE_LIMITED` | per-IP limit (`RATE_LIMIT_AUTH_PER_MINUTE`) or Supabase rate limit, with `Retry-After` |

**App contract:** the app handles `sharkhire://auth/reset-password`. When the fragment contains `error_code`,
show "link expired" and offer forgot-password again. Otherwise take `access_token` from the fragment and send it as
the Bearer token, or as `access_token`, with the new password. On `200`, clear any stored session (all sessions were
revoked) and go to sign-in. On `401 RECOVERY_LINK_INVALID_OR_EXPIRED`, show "link expired". This is not a
"session expired, log out" case.

### Required settings (outside this repository)
* **Render:** `AUTH_PASSWORD_RESET_REDIRECT_URL=sharkhire://auth/reset-password` (already set according to the
  team; not verified here). Startup logs `Auth e-mail configuration: …` when it's missing or not an absolute
  URL/deep link.
* **Render:** `FRONTEND_URL=https://sharkhire.vercel.app` for the web reset page
  (`AUTH_PASSWORD_RESET_WEB_PATH` defaults to `/reset-password`).
* **Supabase -> Authentication -> URL Configuration -> Redirect URLs:** must contain
  `https://sharkhire.vercel.app/reset-password` and `sharkhire://auth/reset-password` (or `sharkhire://**`).
  Otherwise Supabase silently uses the **Site URL** (the web app's home/login page). Set the Site URL itself to
  `https://sharkhire.vercel.app`, never `http://localhost:3000`.
* **Supabase -> Email Templates -> Reset password:** keep `{{ .ConfirmationURL }}` (not `{{ .SiteURL }}`).
* **App:** `sharkhire` scheme registered (AndroidManifest intent filter, iOS URL Types). If the app calls
  Supabase directly for recovery, it must pass the same redirect.

### `POST /change-password` (Bearer token)
```json
{"current_password": "Old…1", "new_password": "N3wPassw0rdX"}
```
* The current password is checked against Supabase for the **token owner's** e-mail only. A wrong password
  returns `403 invalid_password` and nothing is changed.
* The new password follows the signup policy (`422`). Reusing the old one returns `422 same_password`.
* The change is made with the caller's own session. If Supabase "Secure password change" requires a recent
  sign-in, the change is made with a fresh session, returned in `data.session` (client must store it).
* Missing, expired or invalid token -> `401`. Suspended account -> `403 account_suspended`.
```json
{"success": true, "message": "Password changed successfully", "data": {"password_changed": true, "session": null}, "error": null}
```

### `POST /delete-account` (Bearer token)
```json
{"password": "current password", "confirmation": "DELETE", "acknowledged": true}
```
`acknowledged` is the "I understand this is permanent" checkbox: optional (older app versions do not send it),
`false` is rejected. The account is always the token's owner; nothing in the body can name another user.
```json
{"success": true, "message": "Your account has been permanently deleted.",
 "data": {"deleted": true, "user_id": "8f0c…", "storage_objects_deleted": 3, "active_store_subscription": false},
 "error": null}
```
| Status / code | Meaning |
|---|---|
| `401` | missing, invalid or expired token; `account_deleted` after deletion (old tokens) |
| `403 invalid_password` | re-authentication failed |
| `403 admin_account_deletion_not_allowed` | administrators are removed by another admin |
| `409 account_deletion_in_progress` | duplicate concurrent request |
| `422 confirmation_required` | `confirmation` is not exactly `DELETE` |
| `422 acknowledgement_required` | `acknowledged` is `false` |
| `503 storage_unavailable` / `auth_unavailable` | nothing was deleted; the account is unchanged; retry |
| `503 account_deletion_not_configured` | `SUPABASE_SERVICE_ROLE_KEY` missing |
| `500 account_deletion_incomplete` | deletion started (files and/or sign-in removed) but did not finish. The account stays locked (never active with half its data); retrying with the same token completes it without the password, otherwise the daily maintenance job does |

**Order:** re-authenticate -> lock the account -> delete files (CVs, profile photo, company logo, plus anything
else in the account's own folders `cvs/<user>/`, `avatars/<user>/`, `logos/<employer>/`) -> delete the Supabase
Auth user (service-role key, server-side only; removes sessions and refresh tokens) and confirm it is gone
(`GET /admin/users/<id>` -> 404) -> one database transaction:
* the employer's unapplied drafts are deleted and other postings archived, so applicants keep their records;
* the e-mail verification tracker is removed;
* a `deleted_accounts` tombstone (user id + time only) is written;
* the `users` row is deleted. Profile, CVs, saved jobs, applications, recommendations, preferences, employer
  profile, trial, subscriptions and payment history cascade. Reports, audit log, jobs and status history keep
  the record with a `NULL` user reference.

The tombstone stops a deleted user's still-valid access token (valid until its expiry) from re-creating the
account.

**Failures.** Before anything irreversible (password check, listing files, the first file deletion, or the Auth
deletion failing outright) the lock is released and the account is unchanged. After a file or the Auth user was
deleted the account stays locked; a retry or `python -m app.scripts.maintenance` (which finishes deletions locked
for over 5 minutes, admins excluded) completes it.

**Kept after deletion (no direct personal data):** the `deleted_accounts` tombstone; RevenueCat webhook events
(`subscription_events`: RevenueCat ids, subscriber attributes are never stored) for billing audit; reports, the
admin audit log, jobs and application status history with a `NULL` user reference. Copies of applications already
sent to employers are held by those employers. Store subscriptions are billed by Apple / Google and are not
cancelled by the deletion (`active_store_subscription` tells the app to point the user to the store).

## 3. Configuration

New: `RATE_LIMIT_PASSWORD_RESET_PER_EMAIL_PER_HOUR` (default 3). `AUTH_PASSWORD_RESET_REDIRECT_URL` is now required for
forgot-password. Also uses existing `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (already required for
Supabase Storage), `AUTH_EMAIL_REDIRECT_URL`, `AUTH_PASSWORD_RESET_REDIRECT_URL`, storage buckets.
Migration: `alembic upgrade head` (0011 adds `deleted_accounts`).

### CORS for the Vercel web frontend (Render)

```
CORS_ORIGINS=https://sharkhire.vercel.app
```

* **Required when the Vercel frontend calls this FastAPI backend directly from the browser** (for example
  `POST /api/v1/auth/signup`, `/forgot-password`, `/reset-password` with `Authorization: Bearer …`). Without it the
  browser's preflight request is refused (`405`, no `Access-Control-Allow-Origin`) and the call never reaches the
  endpoint. With it, the origin is allowed for `GET/POST/PUT/PATCH/DELETE` with the `Authorization`,
  `Content-Type` and `X-Request-ID` headers; other origins are still refused.
* **May not be needed for a given request path** when the frontend calls Supabase directly (e.g. supabase-js
  `signUp` / `resetPasswordForEmail`) or goes through a server-side proxy (e.g. a Next.js route handler calling the
  backend from Vercel's servers): CORS only applies to requests made by the browser itself. Native Android/iOS apps
  never need it. The e-mail links (`GET /auth/confirm`, Supabase `/verify`) are top-level navigations and do not
  need it either.
* **Only add trusted frontend origins** that you control: exact scheme + host (+ port), comma-separated, no path, no
  trailing slash, e.g. `https://sharkhire.vercel.app`. Never `*` (refused in production at startup), never
  `http://localhost` origins in production. Entries are matched exactly (no wildcards): list a preview deployment
  only by its exact origin, and never try to allow all of `*.vercel.app`, which hosts other people's sites. Each
  listed origin can call the API from a user's browser with that user's token.
* The `Origin` that matches `FRONTEND_URL` is also what marks a signup / forgot-password request as `web`
  (sections 1a and 2); listing an origin in `CORS_ORIGINS` does not change that.
* After changing it, check from the browser's developer tools that the preflight (`OPTIONS`) returns `200` with
  `Access-Control-Allow-Origin: https://sharkhire.vercel.app`.

## 4. Known limits

* Only files referenced in the database are deleted. Objects orphaned by earlier failures are not listed or removed.
* Store subscriptions keep billing until cancelled in Google Play or the App Store (`active_store_subscription`).
  RevenueCat keeps its customer record. Use the RevenueCat dashboard or API for full erasure.
* Deleting an account and re-registering the same e-mail creates a new account, and with it a new 3-day trial.
